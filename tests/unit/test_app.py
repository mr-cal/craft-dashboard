"""Tests for the FastAPI application factory."""

import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from craft_dashboard.app import (
    JSONFormatter,
    _format_age_days,
    _ref_external_url,
    create_app,
    lifespan,
)
from craft_dashboard.settings import Settings
from fastapi import FastAPI
from fastapi.testclient import TestClient


@asynccontextmanager
async def _noop_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    yield


class TestCreateApp:
    """Tests for create_app."""

    def test_app_returns_fastapi_instance(self) -> None:
        """create_app returns a FastAPI application."""
        app = create_app()
        assert app.title == "craft-dashboard"

    def test_health_endpoint(self) -> None:
        """The /health endpoint returns 200."""
        app = create_app()
        app.router.lifespan_context = _noop_lifespan

        mock_session = AsyncMock()

        async def fake_session():
            yield mock_session

        app.dependency_overrides[
            __import__(
                "craft_dashboard.dependencies", fromlist=["get_db_session"]
            ).get_db_session
        ] = fake_session

        client = TestClient(app)
        response = client.get("/health")

        assert response.status_code == 200
        assert response.json() == {"status": "ok", "database": "ok"}

    def test_404_handler_returns_html(self) -> None:
        """The 404 handler returns an HTML error page."""
        app = create_app()
        app.router.lifespan_context = _noop_lifespan
        client = TestClient(app, raise_server_exceptions=False)

        response = client.get("/nonexistent-page-xyz")

        assert response.status_code == 404
        assert "text/html" in response.headers.get("content-type", "")

    def test_500_handler_is_registered(self) -> None:
        """The 500 error handler is registered."""
        app = create_app()
        assert 500 in app.exception_handlers

    def test_index_page(self) -> None:
        """The index page returns HTML with dashboard content."""
        app = create_app()
        app.router.lifespan_context = _noop_lifespan

        with patch("craft_dashboard.routes.dashboard.get_db_session"):
            # Mock the result of execute() - use MagicMock not AsyncMock
            mock_execute_result = MagicMock()
            mock_execute_result.scalars.return_value.all.return_value = []
            mock_execute_result.scalar.return_value = None  # For Snapshot queries

            mock_session = AsyncMock()
            mock_session.execute.return_value = mock_execute_result
            mock_session.scalar.return_value = 0

            async def fake_session():
                yield mock_session

            app.dependency_overrides[
                __import__(
                    "craft_dashboard.dependencies", fromlist=["get_db_session"]
                ).get_db_session
            ] = fake_session

            client = TestClient(app)
            response = client.get("/")

            assert response.status_code == 200
            assert "craft-dashboard" in response.text

    async def test_lifespan_logs_warnings_for_missing_required_secrets(
        self, caplog
    ) -> None:
        """Startup logs warnings when required secrets are missing."""
        app = FastAPI()
        app.state.settings = Settings(
            database_url="postgresql+asyncpg://localhost/test",
            admin_token="",
            github_token="",
            eval_api_token="",
            config_file="craft-dashboard.toml",
        )
        engine = MagicMock()
        engine.dispose = AsyncMock()

        with (
            patch("craft_dashboard.app.get_engine", return_value=engine),
            patch("craft_dashboard.app.get_session_factory", return_value=MagicMock()),
            patch("craft_dashboard.app.set_session_factory"),
            patch("craft_dashboard.app.load_config", return_value=MagicMock()),
            caplog.at_level(logging.WARNING),
        ):
            async with lifespan(app):
                pass

        assert caplog.messages == [
            "⚠️  ADMIN_TOKEN is not set. Admin endpoints will reject all requests.",
            "⚠️  GITHUB_TOKEN is not set. Data collection will fail.",
            "⚠️  EVAL_API_TOKEN is not set. Eval API endpoints will reject all requests.",
            "⚠️  EMBEDDING_API_KEY is not set. Semantic search and summary embeddings will fail.",
        ]

    async def test_lifespan_configures_engine_pool_settings(self) -> None:
        """Lifespan passes pool recycle and timeout settings to get_engine."""
        app = FastAPI()
        app.state.settings = Settings(
            database_url="postgresql+asyncpg://localhost/test",
            db_pool_size=3,
            db_max_overflow=4,
            db_pool_recycle=120,
            db_pool_timeout=45,
            db_statement_timeout_ms=25000,
            db_lock_timeout_ms=4000,
            admin_token="",
            github_token="",
            eval_api_token="",
            embedding_api_key="",
            config_file="craft-dashboard.toml",
        )
        engine = MagicMock()
        engine.dispose = AsyncMock()

        with (
            patch(
                "craft_dashboard.app.get_engine", return_value=engine
            ) as mock_get_engine,
            patch("craft_dashboard.app.get_session_factory", return_value=MagicMock()),
            patch("craft_dashboard.app.set_session_factory"),
            patch("craft_dashboard.app.load_config", return_value=MagicMock()),
        ):
            async with lifespan(app):
                mock_get_engine.assert_called_once_with(
                    "postgresql+asyncpg://localhost/test",
                    pool_size=3,
                    max_overflow=4,
                    pool_recycle=120,
                    pool_timeout=45,
                    statement_timeout_ms=25000,
                    lock_timeout_ms=4000,
                )

    def test_json_formatter_formats_log_record(self) -> None:
        """JSONFormatter produces valid JSON."""
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="hello %s",
            args=("world",),
            exc_info=None,
        )
        output = formatter.format(record)
        data = json.loads(output)
        assert data["message"] == "hello world"
        assert data["level"] == "INFO"
        assert "timestamp" in data

    def test_rate_limiter_is_configured(self) -> None:
        """Rate limiter is set up on the app."""
        app = create_app()
        assert hasattr(app.state, "limiter")


class TestRefExternalUrl:
    """Tests for _ref_external_url template filter."""

    def test_github_simple_ref(self) -> None:
        assert (
            _ref_external_url("craft-providers#823")
            == "https://github.com/canonical/craft-providers/issues/823"
        )

    def test_github_qualified_ref(self) -> None:
        assert (
            _ref_external_url("canonical/craft-parts#123")
            == "https://github.com/canonical/craft-parts/issues/123"
        )

    def test_launchpad_ref(self) -> None:
        assert (
            _ref_external_url("snapcraft (launchpad)#2048")
            == "https://bugs.launchpad.net/snapcraft/+bug/2048"
        )

    def test_launchpad_slug_ref(self) -> None:
        assert (
            _ref_external_url("snapcraft-launchpad#2048")
            == "https://bugs.launchpad.net/snapcraft/+bug/2048"
        )

    def test_snapcraft_high_number_routes_to_launchpad(self) -> None:
        assert (
            _ref_external_url("snapcraft#1661787")
            == "https://bugs.launchpad.net/snapcraft/+bug/1661787"
        )

    def test_snapcraft_low_number_routes_to_github(self) -> None:
        assert (
            _ref_external_url("snapcraft#500")
            == "https://github.com/canonical/snapcraft/issues/500"
        )

    def test_lp_prefix_routes_to_launchpad(self) -> None:
        assert (
            _ref_external_url("lp#1774254")
            == "https://bugs.launchpad.net/snapcraft/+bug/1774254"
        )

    def test_invalid_refs(self) -> None:
        assert _ref_external_url(None) is None
        assert _ref_external_url("") is None
        assert _ref_external_url("invalid-no-hash") is None
        assert _ref_external_url("#123") is None


class TestFormatAgeDays:
    """Tests for _format_age_days template filter."""

    def test_none_and_invalid(self) -> None:
        assert _format_age_days(None) == "—"
        assert _format_age_days("invalid") == "—"

    def test_under_a_year(self) -> None:
        assert _format_age_days(0) == "0d"
        assert _format_age_days(24) == "24d"
        assert _format_age_days(364) == "364d"

    def test_over_a_year(self) -> None:
        assert _format_age_days(365) == "1y"
        assert _format_age_days(715) == "2y"
        assert _format_age_days(882) == "2.4y"
        assert _format_age_days(3804) == "10.4y"

    def test_use_days_flag(self) -> None:
        assert _format_age_days(0, use_days=True) == "0 days"
        assert _format_age_days(24, use_days=True) == "24 days"
        assert _format_age_days(365, use_days=True) == "1 years"
        assert _format_age_days(882, use_days=True) == "2.4 years"
