"""Tests for the OpenRouter client."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from craft_dashboard.llm.client import (
    LLMResponse,
    LocalLLMClient,
    OpenRouterClient,
)
from craft_dashboard.llm.exceptions import LLMQuotaError, LLMUnavailableError


class TestOpenRouterClient:
    """Tests for OpenRouterClient."""

    def test_init(self) -> None:
        """Client initializes with API key."""
        client = OpenRouterClient(api_key="sk-or-test123")

        assert client.api_key == "sk-or-test123"

    def test_init_with_custom_base_url(self) -> None:
        """Client accepts custom base URL."""
        client = OpenRouterClient(
            api_key="sk-or-test",
            base_url="https://custom.api/v1",
        )

        assert client.base_url == "https://custom.api/v1"

    @pytest.mark.asyncio
    async def test_complete_requests_reasoning_tokens(self) -> None:
        """Every request opts into OpenRouter's unified reasoning field so
        supporting models surface their thinking trace instead of it being
        silently discarded.
        """
        mock_response = httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hi"}}]},
            request=httpx.Request("POST", "http://x"),
        )

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            await client.complete(
                model="test/model", messages=[{"role": "user", "content": "hi"}]
            )

        _args, kwargs = mock_post.call_args
        assert kwargs["json"]["reasoning"] == {"enabled": True}

    @pytest.mark.asyncio
    async def test_complete_retries_on_5xx_and_raises_unavailable(self) -> None:
        """HTTP 5xx responses are retried and raise LLMUnavailableError."""
        mock_response = httpx.Response(500, request=httpx.Request("POST", "http://x"))

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post,
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_post.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(LLMUnavailableError, match="OpenRouter returned 500"):
                await client.complete(
                    model="test/model", messages=[{"role": "user", "content": "hi"}]
                )
            assert mock_post.call_count == 3

    @pytest.mark.asyncio
    async def test_complete_retries_on_error_payload(self) -> None:
        """OpenRouter returning 200 with error payload is retried and raises LLMUnavailableError."""
        error_response = httpx.Response(
            200,
            json={"error": {"message": "Upstream provider timeout"}},
            request=httpx.Request("POST", "http://x"),
        )

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post,
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            mock_post.return_value = error_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(LLMUnavailableError, match="Upstream provider timeout"):
                await client.complete(
                    model="test/model", messages=[{"role": "user", "content": "hi"}]
                )
            assert mock_post.call_count == 3


class TestQuotaError:
    """Tests for quota error detection."""

    @pytest.mark.asyncio
    async def test_raises_quota_error_on_402(self) -> None:
        """HTTP 402 response raises LLMQuotaError, not HTTPStatusError."""
        mock_response = httpx.Response(402, request=httpx.Request("POST", "http://x"))

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(LLMQuotaError):
                await client.complete(
                    model="test/model", messages=[{"role": "user", "content": "hi"}]
                )

    @pytest.mark.asyncio
    async def test_raises_quota_error_on_403(self) -> None:
        """HTTP 403 budget/limit response raises LLMQuotaError."""
        mock_response = httpx.Response(
            403,
            json={
                "error": {
                    "message": "Org member budget limit exceeded (monthly limit)."
                }
            },
            request=httpx.Request("POST", "http://x"),
        )

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(
                LLMQuotaError, match="budget or permission limit reached"
            ):
                await client.complete(
                    model="test/model", messages=[{"role": "user", "content": "hi"}]
                )

    @pytest.mark.asyncio
    async def test_check_quota_exhausted_raises(self) -> None:
        """check_quota raises LLMQuotaError when limit_remaining <= 0."""
        mock_response = httpx.Response(
            200,
            json={"data": {"limit": 50, "limit_remaining": 0, "usage_monthly": 50}},
            request=httpx.Request("GET", "http://x"),
        )

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(LLMQuotaError, match="budget limit reached"):
                await client.check_quota()

    @pytest.mark.asyncio
    async def test_check_quota_401_or_403_raises(self) -> None:
        """check_quota raises LLMQuotaError when key is invalid or rejected."""
        mock_response = httpx.Response(401, request=httpx.Request("GET", "http://x"))

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            with pytest.raises(LLMQuotaError, match="invalid or unauthorized"):
                await client.check_quota()

    @pytest.mark.asyncio
    async def test_check_quota_ok_does_not_raise(self) -> None:
        """check_quota passes when budget remains."""
        mock_response = httpx.Response(
            200,
            json={"data": {"limit": 50, "limit_remaining": 10}},
            request=httpx.Request("GET", "http://x"),
        )

        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            client = OpenRouterClient(api_key="test")

            await client.check_quota()

    @pytest.mark.asyncio
    async def test_local_llm_check_quota_is_noop(self) -> None:
        """LocalLLMClient check_quota runs without errors."""
        client = LocalLLMClient()
        await client.check_quota()


class TestPersistentHttpClient:
    def test_http_property_creates_client(self) -> None:
        """The http property creates a client on first access."""
        client = OpenRouterClient(api_key="test")
        assert client._http is None
        http = client.http
        assert http is not None
        assert not http.is_closed

    async def test_close_closes_client(self) -> None:
        """close() closes the underlying HTTP client."""
        client = OpenRouterClient(api_key="test")
        _ = client.http
        await client.close()
        assert client._http.is_closed


class TestLocalLLMClient:
    """Tests for LocalLLMClient."""

    def test_init_default_url(self) -> None:
        """LocalLLMClient uses the configured base URL."""
        client = LocalLLMClient()

        assert "localhost:11434" in client.base_url

    def test_init_custom_url(self) -> None:
        """LocalLLMClient accepts a custom base URL."""
        client = LocalLLMClient(base_url="http://192.168.1.5:11434/v1")

        assert client.base_url == "http://192.168.1.5:11434/v1"

    def test_init_with_api_key(self) -> None:
        """LocalLLMClient stores an optional API key."""
        client = LocalLLMClient(api_key="my-bearer-token")

        assert client.api_key == "my-bearer-token"

    def test_init_default_no_api_key(self) -> None:
        """LocalLLMClient defaults to no API key."""
        client = LocalLLMClient()

        assert client.api_key == ""

    def test_init_with_ca_cert(self, tmp_path) -> None:
        """LocalLLMClient stores a CA cert path for self-signed TLS."""
        cert_file = tmp_path / "cert.pem"
        cert_file.write_text("dummy-cert")
        client = LocalLLMClient(ca_cert=str(cert_file))

        assert client.ca_cert == str(cert_file)

    def test_init_with_missing_ca_cert_raises(self, tmp_path) -> None:
        """LocalLLMClient raises FileNotFoundError with helpful message when CA cert does not exist."""
        nonexistent = tmp_path / "nonexistent_cert.pem"
        with pytest.raises(
            FileNotFoundError, match="LLM CA certificate file not found"
        ):
            LocalLLMClient(ca_cert=str(nonexistent))

    def test_init_default_no_ca_cert(self) -> None:
        """LocalLLMClient defaults to no CA cert (uses system CA bundle)."""
        client = LocalLLMClient()

        assert client.ca_cert == ""

    def test_init_default_timeout(self) -> None:
        """LocalLLMClient defaults to 600.0s timeout."""
        client = LocalLLMClient()

        assert client.timeout == 600.0

    def test_init_custom_timeout(self) -> None:
        """LocalLLMClient accepts custom timeout."""
        client = LocalLLMClient(timeout=300.0)

        assert client.timeout == 300.0

    def test_init_env_timeout(self, monkeypatch) -> None:
        """LocalLLMClient reads LOCAL_LLM_TIMEOUT env var."""
        monkeypatch.setenv("LOCAL_LLM_TIMEOUT", "450.0")
        client = LocalLLMClient()

        assert client.timeout == 450.0

    def test_http_uses_configured_timeout(self) -> None:
        """LocalLLMClient.http uses client.timeout."""
        client = LocalLLMClient(timeout=180.0)

        assert client.http.timeout.read == 180.0


class TestLLMResponse:
    """Tests for LLMResponse."""

    def test_from_api_response(self) -> None:
        """Parse a typical OpenRouter API response."""
        api_data = {
            "choices": [
                {
                    "message": {
                        "content": '{"summary": "Test summary"}',
                    }
                }
            ],
            "usage": {
                "total_tokens": 150,
                "prompt_tokens": 100,
                "completion_tokens": 50,
            },
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.content == '{"summary": "Test summary"}'
        assert response.total_tokens == 150
        assert response.prompt_tokens == 100
        assert response.completion_tokens == 50
        assert response.model == ""
        assert response.cost_usd is None

    def test_from_api_response_captures_cost(self) -> None:
        """OpenRouter's own usage.cost is the authoritative billed amount --
        capture it so callers can prefer it over the static pricing table.
        """
        api_data = {
            "choices": [{"message": {"content": "hello"}}],
            "usage": {
                "total_tokens": 154,
                "prompt_tokens": 17,
                "completion_tokens": 137,
                "cost": 0.00013921,
            },
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.cost_usd == 0.00013921

    def test_from_api_response_missing_usage(self) -> None:
        """Handle response with missing usage data."""
        api_data = {
            "choices": [{"message": {"content": "hello"}}],
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.content == "hello"
        assert response.total_tokens == 0
        assert response.model == ""

    def test_from_api_response_null_content(self) -> None:
        """Coerce a null message content (e.g. content filter, max_tokens
        cutoff with no text) to an empty string instead of leaving it None.
        """
        api_data = {
            "choices": [{"message": {"content": None}}],
            "usage": {"total_tokens": 10, "prompt_tokens": 10, "completion_tokens": 0},
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.content == ""
        assert response.total_tokens == 10

    def test_from_api_response_captures_reasoning(self) -> None:
        """OpenRouter surfaces a model's thinking trace in
        ``message.reasoning`` by default when the model supports it -- this
        must be captured, not silently dropped, or bake-off/debug transcripts
        have no visibility into why a model reached a given answer.
        """
        api_data = {
            "choices": [
                {
                    "message": {
                        "content": '{"summary": "done"}',
                        "reasoning": "Step 1: read the issue. Step 2: ...",
                    }
                }
            ],
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.reasoning == "Step 1: read the issue. Step 2: ..."

    def test_from_api_response_defaults_reasoning_to_none(self) -> None:
        """Models/providers that don't return reasoning leave it unset."""
        api_data = {"choices": [{"message": {"content": "hello"}}]}

        response = LLMResponse.from_api_response(api_data)

        assert response.reasoning is None

    def test_from_api_response_captures_finish_reason_and_reasoning_tokens(
        self,
    ) -> None:
        """finish_reason and reasoning-token usage must be captured so
        callers can tell a deliberate final answer apart from one the model
        was cut off mid-thought while producing (e.g. finish_reason ==
        "length"), which otherwise looks identical to a normal completion.
        """
        api_data = {
            "choices": [
                {
                    "finish_reason": "length",
                    "message": {"content": "{}", "reasoning": "still thinking..."},
                }
            ],
            "usage": {
                "completion_tokens_details": {"reasoning_tokens": 4096},
            },
        }

        response = LLMResponse.from_api_response(api_data)

        assert response.finish_reason == "length"
        assert response.reasoning_tokens == 4096

    def test_from_api_response_defaults_finish_reason_and_reasoning_tokens_to_none(
        self,
    ) -> None:
        """Providers that omit these fields leave them unset rather than
        crashing.
        """
        api_data = {"choices": [{"message": {"content": "hello"}}]}

        response = LLMResponse.from_api_response(api_data)

        assert response.finish_reason is None
        assert response.reasoning_tokens is None

    def test_from_api_response_missing_choices_raises_unavailable(self) -> None:
        """Responses without 'choices' raise LLMUnavailableError instead of KeyError."""
        with pytest.raises(LLMUnavailableError, match="missing 'choices'"):
            LLMResponse.from_api_response({})

    def test_from_api_response_empty_choices_raises_unavailable(self) -> None:
        """Responses with empty 'choices' raise LLMUnavailableError instead of IndexError."""
        with pytest.raises(LLMUnavailableError, match="missing 'choices'"):
            LLMResponse.from_api_response({"choices": []})

    def test_from_api_response_error_payload_raises_unavailable(self) -> None:
        """Error payloads from provider raise LLMUnavailableError with the error message."""
        api_data = {"error": {"message": "Provider rate limit exceeded", "code": 429}}
        with pytest.raises(LLMUnavailableError, match="Provider rate limit exceeded"):
            LLMResponse.from_api_response(api_data)

    def test_from_api_response_non_dict_raises_unavailable(self) -> None:
        """Non-dict responses raise LLMUnavailableError."""
        with pytest.raises(LLMUnavailableError, match="API response is not a dict"):
            LLMResponse.from_api_response("invalid")  # type: ignore[arg-type]


class TestOpenRouterClientRetryLogging:
    """Tests for the client-level retry (429/transport errors)."""

    @pytest.mark.asyncio
    async def test_retry_after_429_is_logged(self, monkeypatch, caplog) -> None:
        """This retry layer previously logged nothing at all, silently
        discarding the tokens/cost of the failed attempt. Confirm it now
        surfaces a warning so retries are visible in run output.
        """
        monkeypatch.setattr("asyncio.sleep", AsyncMock())
        request = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
        responses = iter(
            [
                httpx.Response(429, request=request),
                httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": "ok"}}],
                        "usage": {
                            "prompt_tokens": 1,
                            "completion_tokens": 1,
                            "total_tokens": 2,
                        },
                    },
                    request=request,
                ),
            ]
        )

        async def _fake_post(*_args: object, **_kwargs: object) -> httpx.Response:
            return next(responses)

        client = OpenRouterClient(api_key="test")
        caplog.set_level("WARNING")
        with (
            patch.object(client, "_http", None),
            patch("httpx.AsyncClient.post", new=_fake_post),
        ):
            result = await client.complete(
                model="test/model", messages=[{"role": "user", "content": "hi"}]
            )

        assert result.content == "ok"
        assert "HTTP retry" in caplog.text


def _sse_lines(chunks: list[dict]) -> list[str]:
    lines = [f"data: {json.dumps(chunk)}" for chunk in chunks]
    lines.append("data: [DONE]")
    return lines


class _FakeStreamingResponse:
    """Minimal stand-in for an httpx streaming response."""

    def __init__(
        self,
        lines: list[str] | None = None,
        *,
        status_code: int = 200,
        hang_after_lines: bool = False,
    ) -> None:
        self.status_code = status_code
        self._lines = lines or []
        self._hang = hang_after_lines

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError(
                f"{self.status_code}",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )

    async def aiter_lines(self):
        for line in self._lines:
            yield line
        if self._hang:
            # Simulates a wedged backend: the stream never advances again.
            await asyncio.Event().wait()
            yield ""  # pragma: no cover


@asynccontextmanager
async def _fake_stream(response: _FakeStreamingResponse):
    yield response


def _patch_stream(response: _FakeStreamingResponse):
    """Patch httpx.AsyncClient.stream, yielding a fresh context manager per
    request (the tenacity retry layer calls it once per attempt)."""

    def _factory(*_args: object, **_kwargs: object):
        return _fake_stream(response)

    return patch("httpx.AsyncClient.stream", side_effect=_factory)


class TestLocalLLMClientStreaming:
    """LocalLLMClient streams by default, with per-phase watchdogs."""

    @pytest.mark.asyncio
    async def test_complete_streams_by_default_and_parses_usage(self) -> None:
        lines = [": keep-alive", ""]
        lines += _sse_lines(
            [
                {
                    "model": "inkling-2-mini-q8",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "Hello "},
                        }
                    ],
                },
                {"choices": [{"index": 0, "delta": {"content": "world"}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                },
            ]
        )
        with _patch_stream(_FakeStreamingResponse(lines=lines)) as stream_call:
            client = LocalLLMClient()
            result = await client.complete(
                model="inkling-2-mini-q8",
                messages=[{"role": "user", "content": "hi"}],
            )

        assert result.content == "Hello world"
        assert result.finish_reason == "stop"
        assert result.prompt_tokens == 10
        assert result.completion_tokens == 5
        assert result.total_tokens == 15
        assert result.model == "inkling-2-mini-q8"
        payload = stream_call.call_args.kwargs["json"]
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}

    @pytest.mark.asyncio
    async def test_complete_assembles_streamed_tool_calls(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        lines = _sse_lines(
            [
                {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "grep_repo",
                                            "arguments": "",
                                        },
                                    }
                                ]
                            },
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"arguments": '{"pattern": "foo"}'},
                                    }
                                ]
                            },
                        }
                    ]
                },
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                },
            ]
        )
        with (
            _patch_stream(_FakeStreamingResponse(lines=lines)),
            caplog.at_level("DEBUG", logger="craft_dashboard.llm.client"),
        ):
            client = LocalLLMClient()
            result = await client.complete(
                model="inkling-2-mini-q8",
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "grep_repo"}}],
            )

        assert result.finish_reason == "tool_calls"
        assert result.tool_calls == [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "grep_repo", "arguments": '{"pattern": "foo"}'},
            }
        ]
        # Tool-call rounds carry their answer in the tool-call deltas, not
        # the message content: the generation-rate telemetry must count those
        # arguments instead of reading 0 tok/s.
        stream_lines = [
            record.getMessage()
            for record in caplog.records
            if "Local LLM stream" in record.getMessage()
        ]
        assert stream_lines, "expected stream telemetry in debug log"
        rate = float(stream_lines[0].split("generation=")[1].split(" ")[0])
        assert rate > 0

    @pytest.mark.asyncio
    async def test_missing_usage_falls_back_to_non_streaming(self) -> None:
        """Token counts feed the tool-loop budget, so a usage-less stream is re-requested."""
        lines = _sse_lines(
            [
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "hi"},
                            "finish_reason": "stop",
                        }
                    ]
                }
            ]
        )
        post_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hi"}}],
                "usage": {
                    "prompt_tokens": 77,
                    "completion_tokens": 6,
                    "total_tokens": 83,
                },
            },
            request=httpx.Request("POST", "http://x"),
        )
        with (
            _patch_stream(_FakeStreamingResponse(lines=lines)) as stream_call,
            patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post,
        ):
            mock_post.return_value = post_response
            client = LocalLLMClient()
            result = await client.complete(
                model="m", messages=[{"role": "user", "content": "hi"}]
            )

        assert stream_call.call_count == 1
        assert result.prompt_tokens == 77
        assert result.completion_tokens == 6
        assert result.total_tokens == 83

    @pytest.mark.asyncio
    async def test_ttft_stall_raises_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Silence before the first token fails fast with a descriptive error."""
        monkeypatch.setattr("asyncio.sleep", AsyncMock())
        monkeypatch.setattr("craft_dashboard.llm.client._TTFT_BASE_SECONDS", 0.05)
        monkeypatch.setattr("craft_dashboard.llm.client._MIN_TTFT_TIMEOUT", 0.01)
        with _patch_stream(
            _FakeStreamingResponse(lines=[], hang_after_lines=True)
        ) as stream_call:
            client = LocalLLMClient()
            with pytest.raises(LLMUnavailableError, match="no first token"):
                await client.complete(
                    model="m", messages=[{"role": "user", "content": "hi"}]
                )
        # Retried up to the attempt cap before giving up.
        assert stream_call.call_count == 3

    @pytest.mark.asyncio
    async def test_idle_stall_raises_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Silence after the first token is a wedged generation, not slowness."""
        monkeypatch.setattr("asyncio.sleep", AsyncMock())
        monkeypatch.setenv("LOCAL_LLM_IDLE_TIMEOUT", "0.05")
        # An unterminated stream: one chunk, then the backend wedges. (A
        # well-formed "data: [DONE]" would end consumption cleanly instead of
        # hanging, so this fixture must omit the terminator.)
        lines = ['data: {"choices": [{"index": 0, "delta": {"content": "partial"}}]}']
        with _patch_stream(_FakeStreamingResponse(lines=lines, hang_after_lines=True)):
            client = LocalLLMClient()
            with pytest.raises(LLMUnavailableError, match="generation stalled"):
                await client.complete(
                    model="m", messages=[{"role": "user", "content": "hi"}]
                )

    @pytest.mark.asyncio
    async def test_stream_disabled_uses_plain_post(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LOCAL_LLM_STREAM=0 restores the legacy single-shot request."""
        monkeypatch.setenv("LOCAL_LLM_STREAM", "0")
        post_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
            request=httpx.Request("POST", "http://x"),
        )
        with (
            _patch_stream(_FakeStreamingResponse()) as stream_call,
            patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post,
        ):
            mock_post.return_value = post_response
            client = LocalLLMClient()
            assert client.stream is False
            result = await client.complete(
                model="m", messages=[{"role": "user", "content": "hi"}]
            )

        assert stream_call.call_count == 0
        assert result.content == "ok"

    def test_ttft_timeout_scales_with_prompt_size(self) -> None:
        """Small prompts fail fast; large prefills scale up to the cap."""
        client = LocalLLMClient(timeout=600.0)

        assert client._ttft_timeout(100) == 60.0
        assert client._ttft_timeout(4_000) == pytest.approx(20 + 4_000 / 30)
        assert client._ttft_timeout(30_000) == 600.0
