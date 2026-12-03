"""Tests for scripts.llm.eval_http."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from scripts.llm.eval_http import (
    format_error_body,
    log_queue_status,
    post_submission,
    release_claim,
)
from scripts.llm.worker_runtime import Runtime


class TestFormatErrorBody:
    """Tests for format_error_body."""

    def test_json_error_message(self) -> None:
        response = httpx.Response(
            400,
            json={"error": {"message": "Invalid field"}},
            request=httpx.Request("POST", "http://x"),
        )
        assert format_error_body(response) == "Invalid field"

    def test_json_detail_message(self) -> None:
        response = httpx.Response(
            422,
            json={"detail": "Validation error"},
            request=httpx.Request("POST", "http://x"),
        )
        assert format_error_body(response) == "Validation error"

    def test_html_server_error(self) -> None:
        response = httpx.Response(
            500,
            headers={"content-type": "text/html"},
            text="<html>500 Internal Server Error</html>",
            request=httpx.Request("POST", "http://x"),
        )
        assert "server error; check the craft-dashboard logs" in format_error_body(
            response
        )

    def test_empty_body_falls_back_to_reason_phrase(self) -> None:
        response = httpx.Response(
            502,
            text="",
            request=httpx.Request("POST", "http://x"),
        )
        assert format_error_body(response) == "Bad Gateway"

    def test_whitespace_body_falls_back_to_reason_phrase(self) -> None:
        response = httpx.Response(
            503,
            text="   \n  ",
            request=httpx.Request("POST", "http://x"),
        )
        assert format_error_body(response) == "Service Unavailable"


class TestPostSubmission:
    """Tests for post_submission retries."""

    @pytest.mark.asyncio
    async def test_retries_on_500_and_succeeds(self) -> None:
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            side_effect=[
                httpx.Response(500, request=httpx.Request("POST", "http://x")),
                httpx.Response(200, request=httpx.Request("POST", "http://x")),
            ]
        )
        runtime = cast(
            Runtime,
            SimpleNamespace(
                http_client=mock_http,
                headers={"Authorization": "Bearer test"},
            ),
        )

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            response = await post_submission(
                runtime, issue_ref="snapcraft#1", submission={"issue_id": 1}
            )

        assert response is not None
        assert response.status_code == 200
        assert mock_http.post.call_count == 2
        mock_sleep.assert_called_once_with(2)

    @pytest.mark.asyncio
    async def test_outlasts_a_seconds_long_network_blip(self) -> None:
        """A finished evaluation survives a DNS blip longer than the old ~6s window."""
        mock_http = AsyncMock()
        blip = httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
        mock_http.post = AsyncMock(
            side_effect=[blip] * 4
            + [httpx.Response(200, request=httpx.Request("POST", "http://x"))]
        )
        runtime = cast(
            Runtime,
            SimpleNamespace(
                http_client=mock_http,
                headers={"Authorization": "Bearer test"},
            ),
        )

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            response = await post_submission(
                runtime, issue_ref="snapcraft#1", submission={"issue_id": 1}
            )

        assert response is not None
        assert response.status_code == 200
        assert mock_http.post.call_count == 5
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2, 4, 8, 16]

    @pytest.mark.asyncio
    async def test_gives_up_after_thirty_seconds_of_network_errors(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            side_effect=httpx.ConnectError("Temporary failure in name resolution")
        )
        runtime = cast(
            Runtime,
            SimpleNamespace(
                http_client=mock_http,
                headers={"Authorization": "Bearer test"},
            ),
        )

        with (
            caplog.at_level("ERROR"),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            response = await post_submission(
                runtime, issue_ref="snapcraft#1", submission={"issue_id": 1}
            )

        assert response is None
        assert mock_http.post.call_count == 5
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2, 4, 8, 16]
        assert "failed to submit result after 5 attempts" in caplog.text


class TestReleaseClaim:
    """Tests for release_claim logging."""

    @pytest.mark.asyncio
    async def test_network_error_is_logged_as_one_clean_line(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed release is best-effort; the traceback adds nothing useful."""
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            side_effect=httpx.ConnectError("Temporary failure in name resolution")
        )
        runtime = cast(
            Runtime,
            SimpleNamespace(
                http_client=mock_http,
                headers={"Authorization": "Bearer test"},
            ),
        )

        with caplog.at_level("WARNING"):
            await release_claim(
                runtime,
                issue_id=1,
                issue_ref="snapcraft#1",
                reason="submit_network_error",
            )

        assert "snapcraft#1: failed to release claim" in caplog.text
        assert "Temporary failure in name resolution" in caplog.text
        assert all(record.exc_info is None for record in caplog.records)


class TestLogQueueStatus:
    """Tests for log_queue_status."""

    @pytest.mark.asyncio
    async def test_logs_status_without_open_and_without_percentage(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_http = AsyncMock()
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                200,
                json={
                    "pending": 341,
                    "total_issues": 1200,
                    "total_open": 1200,
                    "total_evaluated": 859,
                },
                request=httpx.Request("GET", "http://x/api/eval/status"),
            )
        )

        with caplog.at_level("INFO"):
            remaining = await log_queue_status(
                http_client=mock_http,
                server_url="https://craft-dashboard.name",
                filter_desc="",
                params={},
                headers={},
                llm_backend="openrouter",
                model_scoring="gpt-4",
                concurrency=5,
                limit=0,
            )

        assert remaining == 341
        assert "859/1200 issues evaluated, 341 pending" in caplog.text
        assert "open issues" not in caplog.text
        assert "%" not in caplog.text

    @pytest.mark.asyncio
    async def test_does_not_retry_on_409(self) -> None:
        mock_http = AsyncMock()
        mock_http.post = AsyncMock(
            return_value=httpx.Response(409, request=httpx.Request("POST", "http://x"))
        )
        runtime = cast(
            Runtime,
            SimpleNamespace(
                http_client=mock_http,
                headers={"Authorization": "Bearer test"},
            ),
        )

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            response = await post_submission(
                runtime, issue_ref="snapcraft#1", submission={"issue_id": 1}
            )

        assert response is not None
        assert response.status_code == 409
        assert mock_http.post.call_count == 1
        mock_sleep.assert_not_called()
