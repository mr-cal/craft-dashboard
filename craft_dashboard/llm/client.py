"""HTTP clients for LLM API calls."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from craft_dashboard.http_retry import (
    is_retriable_http_error,
    make_before_sleep_log,
    make_wait_honoring_retry_after,
)
from craft_dashboard.llm.exceptions import LLMQuotaError, LLMUnavailableError

if TYPE_CHECKING:
    from collections.abc import Callable


logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_FORBIDDEN = 403
HTTP_SERVER_ERROR = 500
#: Retry budget for a single provider request. Kept small: completions are
#: slow and billable, so a long retry chain costs real money and stalls the
#: evaluation queue behind one bad request.
_MAX_HTTP_ATTEMPTS = 3


def _make_before_attempt(max_attempts: int) -> Callable[[RetryCallState], None]:
    """Build a tenacity ``before`` hook that reports attempt progress.

    Reads ``retry_callback`` off the instance the retried method is bound to
    (``retry_state.args[0]`` is ``self``) so callers such as the eval CLI can
    surface "(N/M attempts)" in a progress display without the client needing
    to know anything about the UI.
    """

    def _before(retry_state: RetryCallState) -> None:
        instance = retry_state.args[0] if retry_state.args else None
        callback = getattr(instance, "retry_callback", None)
        if callback is not None:
            callback(retry_state.attempt_number, max_attempts)

    return _before


def _parse_single_tool_call_body(body: str, index: int = 0) -> list[dict[str, Any]]:
    """Parse one or more tool calls from a text snippet (JSON or XML-like format)."""
    body = body.strip()
    if not body:
        return []

    # 1. Try parsing as JSON first
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            if "function" in data and isinstance(data["function"], dict):
                fn = data["function"]
                fn_name = fn.get("name")
                args = fn.get("arguments", {})
            else:
                fn_name = data.get("name")
                args = data.get("arguments", {})
            if fn_name:
                args_str = args if isinstance(args, str) else json.dumps(args)
                return [
                    {
                        "id": f"call_{index}",
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": args_str,
                        },
                    }
                ]
        elif isinstance(data, list):
            results = []
            for item in data:
                if isinstance(item, dict):
                    fn_name = item.get("name") or (
                        item.get("function", {}).get("name")
                        if isinstance(item.get("function"), dict)
                        else None
                    )
                    args = item.get("arguments") or (
                        item.get("function", {}).get("arguments", {})
                        if isinstance(item.get("function"), dict)
                        else {}
                    )
                    if fn_name:
                        args_str = args if isinstance(args, str) else json.dumps(args)
                        results.append(
                            {
                                "id": f"call_{index + len(results)}",
                                "type": "function",
                                "function": {
                                    "name": fn_name,
                                    "arguments": args_str,
                                },
                            }
                        )
            if results:
                return results
    except json.JSONDecodeError:
        pass

    # 2. Try parsing XML-like <function=...> or <function name="...">
    fn_matches = list(
        re.finditer(
            r"<function[=\s](?:name=)?[\"']?([a-zA-Z0-9_\-]+)[\"']?\s*>(.*?)(?:</function>|$)",
            body,
            re.DOTALL,
        )
    )
    if fn_matches:
        results = []
        for fn_idx, fn_match in enumerate(fn_matches):
            fn_name = fn_match.group(1)
            fn_body = fn_match.group(2)
            args_dict: dict[str, Any] = {}
            param_matches = re.finditer(
                r"<parameter[=\s](?:name=)?[\"']?([a-zA-Z0-9_\-]+)[\"']?\s*>(.*?)(?:</parameter>|$)",
                fn_body,
                re.DOTALL,
            )
            for p_match in param_matches:
                p_name = p_match.group(1)
                p_val_raw = p_match.group(2).strip()
                try:
                    p_val = json.loads(p_val_raw)
                except json.JSONDecodeError:
                    p_val = p_val_raw
                args_dict[p_name] = p_val
            results.append(
                {
                    "id": f"call_{index + fn_idx}",
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": json.dumps(args_dict),
                    },
                }
            )
        return results

    # 3. Check for self-closing XML <function=... />
    self_closing_match = re.search(
        r"<function[=\s](?:name=)?[\"']?([a-zA-Z0-9_\-]+)[\"']?\s*/>",
        body,
    )
    if self_closing_match:
        fn_name = self_closing_match.group(1)
        return [
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {
                    "name": fn_name,
                    "arguments": "{}",
                },
            }
        ]

    return []


def _parse_tool_calls_from_content(
    content: str,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Extract tool calls embedded in content as <tool_call> tags or XML function calls."""
    if not content:
        return None, content

    tool_call_blocks = list(
        re.finditer(r"<tool_call>(.*?)(?:</tool_call>|$)", content, re.DOTALL)
    )
    if tool_call_blocks:
        all_calls: list[dict[str, Any]] = []
        for block in tool_call_blocks:
            calls = _parse_single_tool_call_body(block.group(1), index=len(all_calls))
            all_calls.extend(calls)

        if all_calls:
            cleaned = re.sub(
                r"<tool_call>.*?(?:</tool_call>|$)", "", content, flags=re.DOTALL
            ).strip()
            return all_calls, cleaned

    if "<function" in content:
        calls = _parse_single_tool_call_body(content)
        if calls:
            cleaned = re.sub(
                r"<function[=\s].*?(?:</function>|$)", "", content, flags=re.DOTALL
            ).strip()
            return calls, cleaned

    return None, content


@dataclass
class LLMResponse:
    """Parsed response from an LLM API."""

    content: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    # Actual billed USD cost for this call, as reported by OpenRouter itself
    # (``usage.cost``). None for backends that don't report it (e.g. the
    # local LLM server), in which case callers fall back to the static
    # per-token pricing table.
    cost_usd: float | None = None
    # Native tool_calls from the response, if the model invoked any.
    # None when the model
    # returned plain content instead. Each entry is the raw OpenAI-format
    # dict: {"id": ..., "type": "function", "function": {"name": ..., "arguments": "<json str>"}}.
    tool_calls: list[dict[str, Any]] | None = None
    # The model's reasoning/thinking trace, if the provider returned one.
    # OpenRouter normalizes this across providers into ``message.reasoning``
    # and includes it by default whenever a supporting model decides to
    # output it -- previously this was silently dropped, which is why
    # bake-off transcripts had no visibility into *why* a model reached a
    # given score even for models that were actually reasoning internally.
    reasoning: str | None = None
    # Why the model stopped generating this turn ("stop", "length",
    # "tool_calls", "content_filter", etc; provider-normalized by
    # OpenRouter). Critical for diagnosing degenerate/placeholder final
    # answers: a "length" finish means the model was cut off mid-thought by
    # max_tokens (or its internal reasoning budget) rather than choosing to
    # answer, which looks identical to a deliberate answer if this field is
    # discarded.
    finish_reason: str | None = None
    # Reasoning tokens actually consumed this turn, when the provider
    # reports usage.completion_tokens_details.reasoning_tokens. Lets callers
    # tell whether a truncated/placeholder answer coincided with the model
    # exhausting its reasoning budget.
    reasoning_tokens: int | None = None

    @classmethod
    def from_api_response(cls, data: dict) -> LLMResponse:
        """Parse an LLM API response dict."""
        if not isinstance(data, dict):
            raise LLMUnavailableError(
                f"API response is not a dict: {type(data).__name__}"
            )
        if "error" in data:
            err = data["error"]
            err_msg = (
                err.get("message", str(err)) if isinstance(err, dict) else str(err)
            )
            raise LLMUnavailableError(f"LLM API returned error: {err_msg}")
        choices = data.get("choices")
        if not choices:
            raise LLMUnavailableError(f"LLM API response missing 'choices': {data}")

        # Some providers (and thinking models under certain conditions, e.g.
        # hitting max_tokens or triggering content filters) return a null
        # message content instead of an empty string. Coerce to "" so
        # downstream parsing can treat it as an unparsable response instead
        # of crashing on None.
        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        usage = data.get("usage", {})
        completion_details = usage.get("completion_tokens_details") or {}
        tool_calls = message.get("tool_calls")
        if not tool_calls and content:
            parsed_tools, remaining_content = _parse_tool_calls_from_content(content)
            if parsed_tools:
                tool_calls = parsed_tools
                content = remaining_content
        reasoning = message.get("reasoning") or None
        if not reasoning and "<think>" in content:
            think_match = re.search(r"<think>(.*?)</think>", content, re.DOTALL)
            if think_match:
                reasoning = think_match.group(1).strip()
        return cls(
            content=content,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            model=data.get("model", ""),
            cost_usd=usage.get("cost"),
            tool_calls=tool_calls,
            reasoning=reasoning,
            finish_reason=choice.get("finish_reason"),
            reasoning_tokens=completion_details.get("reasoning_tokens"),
        )


@runtime_checkable
class LLMClient(Protocol):
    """Shared protocol for LLM completion clients."""

    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.3,
        max_tokens: int = 1024,
        response_format: dict | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Return a completion response for the supplied messages."""

    async def check_quota(self) -> None:
        """Verify remaining quota/budget for this client, raising LLMQuotaError if exhausted."""


class OpenRouterClient:
    """HTTP client for the OpenRouter API."""

    def __init__(
        self,
        api_key: str,
        base_url: str = OPENROUTER_BASE_URL,
        timeout: float = 600.0,
        ca_cert: str = "",
    ) -> None:
        """Initialize the OpenRouter client.

        Args:
            api_key: OpenRouter API key.
            base_url: Base URL for the API.
            timeout: Request timeout in seconds.
            ca_cert: Optional custom CA certificate path.

        """
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self.ca_cert = ca_cert
        self._http: httpx.AsyncClient | None = None
        # Optional hook invoked as (attempt_number, max_attempts) before each
        # retry attempt of complete(); lets callers surface retry progress.
        self.retry_callback: Callable[[int, int], None] | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        """Return a persistent HTTP client, creating one if needed."""
        if self._http is None or self._http.is_closed:
            verify: bool | str = self.ca_cert if self.ca_cert else True
            self._http = httpx.AsyncClient(timeout=self.timeout, verify=verify)
        return self._http

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    async def check_quota(self) -> None:
        """Check if OpenRouter key has remaining quota/budget.

        Queries the ``/auth/key`` endpoint. Raises ``LLMQuotaError`` if the key
        has zero budget remaining, is invalid, or has reached spending limits.
        """
        if not self.api_key:
            return
        try:
            response = await self.http.get(
                f"{self.base_url}/auth/key",
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("OpenRouter check_quota network error: %s", exc)
            return

        if response.status_code == HTTP_UNAUTHORIZED:
            raise LLMQuotaError("OpenRouter API key is invalid or unauthorized.")
        if response.status_code in (HTTP_PAYMENT_REQUIRED, HTTP_FORBIDDEN):
            raise LLMQuotaError(
                f"OpenRouter key budget or limit error ({response.status_code}): {response.text}"
            )
        if response.status_code == HTTP_OK:
            data = response.json().get("data", {})
            limit_remaining = data.get("limit_remaining")
            if limit_remaining is not None and limit_remaining <= 0:
                limit = data.get("limit")
                usage = data.get("usage_monthly") or data.get("usage")
                raise LLMQuotaError(
                    f"OpenRouter budget limit reached (limit: {limit}, usage: {usage}, remaining: {limit_remaining})."
                )

    @retry(
        retry=retry_if_exception(
            lambda exc: (
                is_retriable_http_error(exc) or isinstance(exc, LLMUnavailableError)
            )
        ),
        # Honor Retry-After: OpenRouter sends it on 429, and backing off for
        # less simply gets the next request rejected too.
        wait=make_wait_honoring_retry_after(
            wait_exponential(multiplier=1, min=4, max=60)
        ),
        stop=stop_after_attempt(_MAX_HTTP_ATTEMPTS),
        before=_make_before_attempt(_MAX_HTTP_ATTEMPTS),
        before_sleep=make_before_sleep_log(logger, _MAX_HTTP_ATTEMPTS),
        reraise=True,
    )
    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.3,
        max_tokens: int = 1024,
        response_format: dict | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Send a completion request to OpenRouter."""
        payload: dict = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            # Explicitly request reasoning tokens (OpenRouter's unified
            # ``reasoning`` field across providers) so that models which
            # support a visible thinking trace surface it in
            # ``message.reasoning`` instead of silently reasoning
            # internally with nothing for us to inspect. Harmless no-op for
            # models that don't support reasoning.
            "reasoning": {"enabled": True},
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

        response = await self.http.post(
            f"{self.base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/mr-cal/craft-dashboard",
                "X-Title": "craft-dashboard",
            },
            json=payload,
        )

        if response.status_code == HTTP_PAYMENT_REQUIRED:
            raise LLMQuotaError(
                "OpenRouter daily quota exhausted. "
                "Evaluation will resume tomorrow after reset."
            )
        if response.status_code == HTTP_FORBIDDEN:
            err_msg = ""
            try:
                err_data = response.json().get("error", {})
                err_msg = err_data.get("message", "")
            except Exception:  # noqa: BLE001
                err_msg = response.text
            raise LLMQuotaError(
                f"OpenRouter budget or permission limit reached: {err_msg or response.text}"
            )
        if response.status_code >= HTTP_SERVER_ERROR:
            raise LLMUnavailableError(
                f"OpenRouter returned {response.status_code} — "
                "the service or upstream provider may be down or overloaded"
            )

        response.raise_for_status()

        data = response.json()
        result = LLMResponse.from_api_response(data)
        logger.debug(
            "LLM call: requested_model=%s, actual_model=%s, tokens=%d (prompt=%d, completion=%d), finish_reason=%s",
            model,
            result.model or model,
            result.total_tokens,
            result.prompt_tokens,
            result.completion_tokens,
            result.finish_reason,
        )
        if result.reasoning:
            logger.debug("Thinking trace: %s", result.reasoning)
        return result


LOCAL_LLM_BASE_URL = "http://localhost:11434/v1"

#: Rough chars-per-token divisor for prefill-size estimation. Used only to
#: scale timeouts, never for billing or budget accounting.
_ESTIMATE_CHARS_PER_TOKEN = 4
#: Conservative prefill throughput floor (tokens/s) used to scale the
#: time-to-first-token deadline. The deployment benchmarks ~37 tok/s at 29k
#: prompts on the Radeon 890M; 30 leaves headroom for context-size variance.
_LOCAL_PREFILL_TPS_FLOOR = 30.0
#: Base seconds added to the adaptive TTFT deadline for connection and
#: server-side queueing slack.
_TTFT_BASE_SECONDS = 20.0
#: Small prompts still get at least this much TTFT slack.
_MIN_TTFT_TIMEOUT = 60.0
#: Default maximum silence between streamed chunks before the generation is
#: declared stalled. llama-server continuous-batches, so mid-generation
#: silence means the backend is wedged, not merely slow.
_DEFAULT_IDLE_TIMEOUT = 90.0


def _env_flag(name: str, *, default: bool) -> bool:
    """Read a boolean env var, falling back to ``default`` when unset/blank."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float) -> float:
    """Read a float env var, falling back to ``default`` when unset/invalid."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _estimate_prompt_tokens(payload: dict[str, Any]) -> int:
    """Estimate the prompt token count of a chat payload (timeout scaling only).

    Deliberately rough: message content, tool-call arguments, and the tool
    schemas are all rendered into the prompt by the server's chat template,
    so they all contribute to prefill time.
    """
    total = 0
    for message in payload.get("messages") or []:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        for tool_call in message.get("tool_calls") or []:
            function = tool_call.get("function") or {}
            total += len(str(function.get("arguments") or ""))
    if payload.get("tools"):
        total += len(json.dumps(payload["tools"]))
    return total // _ESTIMATE_CHARS_PER_TOKEN


class LocalLLMClient:
    """HTTP client for a locally-hosted LLM (any OpenAI-compatible server).

    Retries on timeout/network errors only.
    """

    def __init__(
        self,
        base_url: str = LOCAL_LLM_BASE_URL,
        api_key: str = "",
        ca_cert: str = "",
        timeout: float | None = None,
    ) -> None:
        """Initialize the local LLM client.

        Args:
            base_url: Base URL for the OpenAI-compatible API endpoint.
                      Default: http://localhost:11434/v1
            api_key: Optional bearer token for servers that require authentication.
            ca_cert: Path to a PEM CA certificate for verifying the server's TLS
                     certificate. Required when base_url uses https:// with a
                     self-signed cert. Leave empty to use the system CA bundle.
            timeout: HTTP request timeout in seconds. Defaults to LOCAL_LLM_TIMEOUT
                     env var or 600.0s. Also caps the adaptive time-to-first-token
                     deadline so a legitimate large prefill is never killed
                     sooner than the legacy flat timeout would have allowed.

        """
        self.base_url = base_url
        self.api_key = api_key
        if ca_cert:
            expanded = pathlib.Path(ca_cert).expanduser()
            if not expanded.is_file():
                raise FileNotFoundError(
                    f"LLM CA certificate file not found: '{ca_cert}' (resolved to '{expanded}'). "
                    "Please check your LOCAL_LLM_CA_CERT configuration."
                )
            self.ca_cert = str(expanded)
        else:
            self.ca_cert = ""
        if timeout is None:
            env_timeout = os.getenv("LOCAL_LLM_TIMEOUT")
            if env_timeout:
                try:
                    timeout = float(env_timeout)
                except ValueError:
                    timeout = 600.0
            else:
                timeout = 600.0
        self.timeout = timeout
        # Stream completions by default: it separates a request queued behind
        # another client (no bytes at all) from a stalled generation (bytes
        # stop mid-flight), and lets each failure mode get its own deadline.
        # Set LOCAL_LLM_STREAM=0 to force the legacy single-shot request.
        self.stream = _env_flag("LOCAL_LLM_STREAM", default=True)
        self.idle_timeout = _env_float("LOCAL_LLM_IDLE_TIMEOUT", _DEFAULT_IDLE_TIMEOUT)
        self._http: httpx.AsyncClient | None = None
        # Optional hook invoked as (attempt_number, max_attempts) before each
        # retry attempt of complete(); lets callers surface retry progress.
        self.retry_callback: Callable[[int, int], None] | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        """Return a persistent HTTP client, creating one if needed."""
        if self._http is None or self._http.is_closed:
            verify: bool | str = self.ca_cert if self.ca_cert else True
            try:
                # 600s allows local hardware ample time for large prompt
                # prefills (>14k tokens) and generation up to MAX_EVAL_TOKENS
                # (16,384 tokens) without premature timeouts.
                self._http = httpx.AsyncClient(timeout=self.timeout, verify=verify)
            except FileNotFoundError as exc:
                raise FileNotFoundError(
                    f"LLM CA certificate file not found: '{verify}'. "
                    "Please check your LOCAL_LLM_CA_CERT configuration."
                ) from exc
        return self._http

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    async def check_quota(self) -> None:
        """No-op for local LLMs which do not have API budget limits."""

    @retry(
        retry=retry_if_exception(
            lambda exc: (
                is_retriable_http_error(exc) or isinstance(exc, LLMUnavailableError)
            )
        ),
        wait=make_wait_honoring_retry_after(
            wait_exponential(multiplier=1, min=2, max=30)
        ),
        stop=stop_after_attempt(_MAX_HTTP_ATTEMPTS),
        before=_make_before_attempt(_MAX_HTTP_ATTEMPTS),
        before_sleep=make_before_sleep_log(logger, _MAX_HTTP_ATTEMPTS),
        reraise=True,
    )
    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.3,
        max_tokens: int = 1024,
        response_format: dict | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Send a completion request to the local LLM server."""
        payload: dict = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

        if self.stream:
            result = await self._complete_streaming(payload)
        else:
            result = await self._complete_once(payload)

        logger.debug(
            "Local LLM call: requested_model=%s, actual_model=%s, tokens=%d (prompt=%d, completion=%d), finish_reason=%s",
            model,
            result.model or model,
            result.total_tokens,
            result.prompt_tokens,
            result.completion_tokens,
            result.finish_reason,
        )
        if result.reasoning:
            logger.debug("Thinking trace: %s", result.reasoning)
        return result

    async def _complete_once(self, payload: dict) -> LLMResponse:
        """Send one non-streaming chat completion request."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        response = await self.http.post(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json=payload,
        )
        if response.status_code >= 500:  # noqa: PLR2004
            raise LLMUnavailableError(
                f"LLM server returned {response.status_code} — "
                "the backend may be down or overloaded"
            )
        response.raise_for_status()

        data = response.json()
        return LLMResponse.from_api_response(data)

    def _ttft_timeout(self, est_prompt_tokens: int) -> float:
        """Adaptive time-to-first-token deadline for one request.

        Scales with the estimated prompt size (prefill is the dominant cost
        before the first token) using a conservative throughput floor, so a
        4k-token request is declared stalled after ~2.5 minutes instead of
        hanging for the full legacy timeout, while a large prefill gets
        proportionally more slack. The configured timeout caps the deadline,
        matching the old flat behaviour as the upper bound.
        """
        adaptive = _TTFT_BASE_SECONDS + est_prompt_tokens / _LOCAL_PREFILL_TPS_FLOOR
        return min(max(adaptive, _MIN_TTFT_TIMEOUT), self.timeout)

    async def _complete_streaming(self, payload: dict) -> LLMResponse:
        """Stream one chat completion with prefill/generation watchdogs."""
        est_prompt_tokens = _estimate_prompt_tokens(payload)
        ttft_timeout = self._ttft_timeout(est_prompt_tokens)
        started = time.monotonic()
        stream_payload = {
            **payload,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        # httpx read timeout is a backstop only: every streamed read is
        # already bounded by the per-phase asyncio deadlines below.
        request_timeout = httpx.Timeout(
            connect=15.0,
            read=max(self.idle_timeout, ttft_timeout),
            write=60.0,
            pool=15.0,
        )
        async with self.http.stream(
            "POST",
            f"{self.base_url}/chat/completions",
            headers=headers,
            json=stream_payload,
            timeout=request_timeout,
        ) as response:
            if response.status_code >= 500:  # noqa: PLR2004
                raise LLMUnavailableError(
                    f"LLM server returned {response.status_code} — "
                    "the backend may be down or overloaded"
                )
            response.raise_for_status()
            result = await self._consume_stream(
                response,
                ttft_timeout=ttft_timeout,
                est_prompt_tokens=est_prompt_tokens,
                started=started,
            )

        if result.prompt_tokens == 0 and result.completion_tokens == 0:
            # The server ignored stream_options.include_usage. Token counts
            # feed the tool-loop budget and the stored eval record, so
            # re-request non-streaming rather than report zeros. One
            # bounded attempt; still no usage and the caller sees it.
            logger.warning(
                "Streaming response carried no usage; "
                "re-requesting non-streaming for accurate token counts"
            )
            return await self._complete_once(payload)
        return result

    async def _consume_stream(
        self,
        response: httpx.Response,
        *,
        ttft_timeout: float,
        est_prompt_tokens: int,
        started: float,
    ) -> LLMResponse:
        """Consume an OpenAI-style SSE stream into an LLMResponse.

        Two watchdogs, both raising retriable ``LLMUnavailableError``:

        - time-to-first-token: silence before the first chunk is prefill (or
          queueing behind another client on a ``--parallel 1`` server), and
          gets an adaptive deadline;
        - idle generation: silence after the first chunk means the decode
          loop is wedged, and gets a flat deadline.
        """
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_by_index: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None
        actual_model = ""
        first_chunk_at: float | None = None
        # Only *data* lines count as activity: SSE keep-alive comments must
        # not stop the time-to-first-token clock during a long prefill.
        seen_data = False
        lines = response.aiter_lines()

        while True:
            chunk_deadline = ttft_timeout if not seen_data else self.idle_timeout
            try:
                async with asyncio.timeout(chunk_deadline):
                    line = await lines.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError:
                if not seen_data:
                    raise LLMUnavailableError(
                        f"LLM server sent no first token within {ttft_timeout:.0f}s "
                        f"(prompt ~{est_prompt_tokens} tokens, waited "
                        f"{time.monotonic() - started:.0f}s) — the request may be "
                        "queued behind another client or the backend is stalled"
                    ) from None
                raise LLMUnavailableError(
                    f"LLM generation stalled: no tokens for {self.idle_timeout:.0f}s"
                ) from None

            if not line.startswith("data:"):
                continue  # SSE comment/keep-alive line
            if not seen_data:
                seen_data = True
                first_chunk_at = time.monotonic()
            data_str = line[len("data:") :].strip()
            if data_str == "[DONE]":
                break
            if not data_str:
                continue
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                logger.debug("Skipping unparseable SSE chunk: %s", data_str[:120])
                continue
            if chunk.get("error"):
                error = chunk["error"]
                error_msg = (
                    error.get("message", str(error))
                    if isinstance(error, dict)
                    else str(error)
                )
                raise LLMUnavailableError(f"LLM API returned error: {error_msg}")
            if chunk.get("model"):
                actual_model = chunk["model"]
            if chunk.get("usage"):
                usage = chunk["usage"]

            choices = chunk.get("choices") or []
            if not choices:
                continue  # usage-only final chunk
            choice = choices[0]
            delta = choice.get("delta") or {}
            delta_content = delta.get("content")
            if delta_content:
                content_parts.append(delta_content)
            delta_reasoning = delta.get("reasoning")
            if delta_reasoning:
                reasoning_parts.append(delta_reasoning)
            for delta_tool in delta.get("tool_calls") or []:
                index = delta_tool.get("index", 0)
                entry = tool_calls_by_index.setdefault(
                    index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if delta_tool.get("id"):
                    entry["id"] = delta_tool["id"]
                function = delta_tool.get("function") or {}
                if function.get("name"):
                    entry["function"]["name"] += function["name"]
                if function.get("arguments"):
                    entry["function"]["arguments"] += function["arguments"]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

        if first_chunk_at is not None:
            ttft = first_chunk_at - started
            # Content alone reads 0 tok/s for tool-call rounds (the answer is
            # in the tool-call deltas, not the message body), so count
            # reasoning and tool-call name/argument characters too.
            generated_chars = len("".join(content_parts)) + len(
                "".join(reasoning_parts)
            )
            for entry in tool_calls_by_index.values():
                function = entry["function"]
                generated_chars += len(function.get("name") or "")
                generated_chars += len(function.get("arguments") or "")
            generation_span = max(time.monotonic() - first_chunk_at, 0.001)
            logger.debug(
                "Local LLM stream: ttft=%.1fs, generation=%.1f tok/s (approx), idle_timeout=%.0fs",
                ttft,
                generated_chars / _ESTIMATE_CHARS_PER_TOKEN / generation_span,
                self.idle_timeout,
            )

        tool_calls = [
            tool_calls_by_index[index] for index in sorted(tool_calls_by_index)
        ] or None
        prompt_tokens = (usage or {}).get("prompt_tokens", 0)
        completion_tokens = (usage or {}).get("completion_tokens", 0)
        total_tokens = (usage or {}).get("total_tokens")
        if total_tokens is None:
            total_tokens = prompt_tokens + completion_tokens
        completion_details = (usage or {}).get("completion_tokens_details") or {}
        reasoning = "".join(reasoning_parts).strip() or None
        return LLMResponse(
            content="".join(content_parts),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=actual_model,
            tool_calls=tool_calls,
            reasoning=reasoning,
            finish_reason=finish_reason,
            reasoning_tokens=completion_details.get("reasoning_tokens"),
        )
