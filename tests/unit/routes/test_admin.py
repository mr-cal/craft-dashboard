"""Tests for admin routes."""

import asyncio
import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from craft_dashboard.app import create_app
from craft_dashboard.dependencies import get_db_session
from craft_dashboard.routes import admin as admin_routes
from craft_dashboard.routes.admin import _verify_origin
from fastapi import FastAPI
from fastapi.testclient import TestClient
from github import GithubException
from starlette.exceptions import HTTPException

_ADMIN_TOKEN = "test-token-123"


class _EmptyResult:
    def scalars(self):
        return []

    def __iter__(self):
        return iter(())

    def scalar_one(self):
        return 0

    def one(self):
        return SimpleNamespace(
            evaluations=0,
            tokens=0,
            prompt_tokens=0,
            completion_tokens=0,
            total_evaluations=0,
            total_tokens=0,
            total_prompt_tokens=0,
            total_completion_tokens=0,
            recent_evaluations=0,
            recent_tokens=0,
            recent_prompt_tokens=0,
            recent_completion_tokens=0,
        )


class _AdminSession:
    async def scalar(self, _query):
        return 0

    async def scalars(self, _query):
        return []

    async def execute(self, _query):
        return _EmptyResult()

    async def commit(self) -> None:
        return None


class _HealthFailureSession(_AdminSession):
    def __init__(self) -> None:
        self._health_check_seen = False

    async def execute(self, query):
        if not self._health_check_seen and str(query) == "SELECT 1":
            self._health_check_seen = True
            msg = "database password leaked"
            raise RuntimeError(msg)
        return await super().execute(query)


async def _override_admin_db_session():
    yield _AdminSession()


@asynccontextmanager
async def _noop_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    yield


def _create_admin_app(session_override=_override_admin_db_session):
    app = create_app()
    app.router.lifespan_context = _noop_lifespan
    app.state.settings = SimpleNamespace(
        admin_token=_ADMIN_TOKEN,
        refresh_age_days=7,
        commit_scanner_daily_invalidation_warn_threshold=200,
    )
    app.dependency_overrides[get_db_session] = session_override
    return app


def _stub_admin_page_metrics(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recent_activity=None,
    api_budget=None,
    api_budget_exception: Exception | None = None,
    next_expected_fetch=None,
) -> None:
    async def _fake_recent_activity(
        self,
        limit: int = 50,
        offset: int = 0,
        filtered_issues: dict | None = None,
    ):
        assert limit == 10
        assert offset == 0
        activity = recent_activity if recent_activity is not None else []
        return activity, len(activity)

    async def _fake_api_budget(self):
        if api_budget_exception is not None:
            raise api_budget_exception
        return api_budget or {
            "core_remaining": 5000,
            "core_limit": 5000,
            "core_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
            "graphql_remaining": 5000,
            "graphql_limit": 5000,
            "graphql_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
        }

    async def _fake_next_expected_fetch(self):
        return next_expected_fetch

    async def _fake_system_status(self):
        return {
            "collection_running": False,
            "evaluation_running": False,
            "last_collection": None,
            "last_evaluation": None,
            "most_recent_full_refresh": None,
            "most_overdue_full_refresh": None,
            "full_refresh_failing_count": 0,
        }

    monkeypatch.setattr(
        "craft_dashboard.routes.admin.AdminService.get_recent_issue_activity",
        _fake_recent_activity,
    )
    monkeypatch.setattr(
        "craft_dashboard.routes.admin.AdminService.get_api_budget",
        _fake_api_budget,
    )
    monkeypatch.setattr(
        "craft_dashboard.routes.admin.AdminService.get_next_expected_fetch",
        _fake_next_expected_fetch,
    )
    monkeypatch.setattr(
        "craft_dashboard.routes.admin.AdminService.get_system_status",
        _fake_system_status,
    )


class TestAdminRoutes:
    """Tests for admin routes."""

    def test_admin_refresh_requires_auth(self) -> None:
        """POST /admin/refresh returns 401 without token."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.post("/admin/refresh")

        assert response.status_code == 401

    def test_admin_refresh_rejects_bad_token(self) -> None:
        """POST /admin/refresh returns 401 with wrong token."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.post(
                "/admin/refresh",
                headers={"Authorization": "Bearer wrong-token"},
            )

        assert response.status_code == 401

    def test_admin_health_requires_auth(self) -> None:
        """GET /admin/health returns 401 without token."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.get("/admin/health")

        assert response.status_code == 401

    def test_admin_health_hides_database_error_details(self) -> None:
        """GET /admin/health returns a sanitized database error."""

        async def _override_failing_session():
            yield _HealthFailureSession()

        app = _create_admin_app(session_override=_override_failing_session)

        with TestClient(app) as client:
            response = client.get(
                "/admin/health",
                headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            )

        assert response.status_code == 200
        assert response.json()["status"] == "degraded"
        assert response.json()["database"] == "error"
        assert "database password leaked" not in response.text


class TestAdminRefreshWithAuth:
    """Authenticated tests for admin routes."""

    def test_refresh_with_valid_token(self) -> None:
        """POST /admin/refresh accepts the configured admin token."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.post(
                "/admin/refresh",
                headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            )

        assert response.status_code == 202
        assert response.json()["status"] == "refresh_queued"
        assert "Data refresh has been queued" in response.headers["HX-Trigger"]

    def test_refresh_logs_when_queued(self, caplog) -> None:
        """POST /admin/refresh emits an audit log when work is queued."""
        app = _create_admin_app()

        with caplog.at_level(logging.INFO, logger="craft_dashboard.routes.admin"):
            with TestClient(app) as client:
                response = client.post(
                    "/admin/refresh",
                    headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
                )

        assert response.status_code == 202
        assert "Admin: refresh queued" in caplog.text

    def test_refresh_spawns_collect_data_subprocess(self, monkeypatch) -> None:
        """POST /admin/refresh spawns collect_data.py as a subprocess."""
        app = _create_admin_app()
        seen: dict[str, object] = {}

        class _FakeProcess:
            pass

        async def _fake_create_subprocess_exec(*args, **kwargs):
            seen["args"] = args
            return _FakeProcess()

        monkeypatch.setattr(
            "craft_dashboard.routes.admin.asyncio.create_subprocess_exec",
            _fake_create_subprocess_exec,
        )

        with TestClient(app) as client:
            response = client.post(
                "/admin/refresh",
                headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            )

        assert response.status_code == 202
        assert "collect_data.py" in seen.get("args", ("",))[1]
        assert seen["args"][0] == sys.executable

    def test_re_evaluate_route_is_removed(self) -> None:
        """POST /admin/re-evaluate is no longer exposed."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.post("/admin/re-evaluate")

        assert response.status_code == 404

    def test_admin_page_omits_re_evaluate_controls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin no longer renders the re-evaluate UI."""
        app = _create_admin_app()
        _stub_admin_page_metrics(monkeypatch)

        with TestClient(app) as client:
            response = client.get("/admin")

        assert response.status_code == 200
        assert "Re-evaluate issues" not in response.text
        assert "triggerEvaluate" not in response.text
        assert "triggerDryRun" not in response.text


class TestAdminLogs:
    """Tests for the admin logs endpoint."""

    def test_logs_requires_auth(self) -> None:
        """GET /admin/logs returns 401 without token."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.get("/admin/logs")

        assert response.status_code == 401

    def test_logs_returns_text(self) -> None:
        """GET /admin/logs returns plain text when authorized."""
        app = _create_admin_app()

        with TestClient(app) as client:
            response = client.get(
                "/admin/logs",
                headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            )

        assert response.status_code == 200
        assert "text/plain" in response.headers["content-type"]

    def test_logs_does_not_escape_html(self, mocker) -> None:
        """GET /admin/logs returns raw unescaped text so quotes and angle brackets are readable."""
        app = _create_admin_app()

        proc_mock = MagicMock()
        proc_mock.communicate = AsyncMock(
            return_value=(b'<info> process "worker" started & ready\n', b"")
        )
        mocker.patch("asyncio.wait_for", AsyncMock(return_value=proc_mock))

        with TestClient(app) as client:
            response = client.get(
                "/admin/logs",
                headers={"Authorization": f"Bearer {_ADMIN_TOKEN}"},
            )

        assert response.status_code == 200
        assert '<info> process "worker" started & ready' in response.text
        assert "&lt;" not in response.text
        assert "&quot;" not in response.text


class TestVerifyOrigin:
    def test_same_origin_passes(self) -> None:
        """Requests from the same origin pass."""
        request = MagicMock()
        request.headers = {
            "origin": "https://dashboard.example.com",
            "host": "dashboard.example.com",
        }
        _verify_origin(request)

    def test_cross_origin_rejected(self) -> None:
        """Cross-origin requests are rejected."""
        request = MagicMock()
        request.headers = {
            "origin": "https://evil.com",
            "host": "dashboard.example.com",
        }
        with pytest.raises(HTTPException) as exc_info:
            _verify_origin(request)
        assert exc_info.value.status_code == 403

    def test_no_origin_header_passes(self) -> None:
        """API clients without Origin header pass."""
        request = MagicMock()
        headers = MagicMock()
        headers.get = lambda key, default="": {"host": "dashboard.example.com"}.get(
            key, default
        )
        request.headers = headers
        _verify_origin(request)


class TestAdminPage:
    """Tests for the admin dashboard page."""

    def test_admin_page_no_auth_required(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET /admin renders without admin authentication."""
        app = _create_admin_app()
        _stub_admin_page_metrics(monkeypatch)

        with TestClient(app) as client:
            response = client.get("/admin")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Admin" in response.text

    def test_admin_page_includes_system_status_panel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin shows the HTMX-powered system status panel."""
        app = _create_admin_app()
        _stub_admin_page_metrics(monkeypatch)

        with TestClient(app) as client:
            response = client.get("/admin")

        assert response.status_code == 200
        assert "System status" in response.text
        assert 'hx-get="/admin/status"' in response.text
        assert 'hx-trigger="load, every 60s"' in response.text
        assert 'data-system-status-kind="collection"' in response.text
        assert 'data-system-status-kind="evaluation"' in response.text

    def test_admin_page_renders_api_budget_recent_activity_and_next_fetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin shows API budgets, next fetch, and recent issue activity."""
        app = _create_admin_app()
        _stub_admin_page_metrics(
            monkeypatch,
            recent_activity=[
                {
                    "occurred_at": datetime(2025, 1, 10, 12, 34, tzinfo=UTC),
                    "number": "42",
                    "change_type": "closed",
                    "project": "snapcraft",
                    "title": "Closed after merge",
                    "url": "https://github.com/canonical/snapcraft/issues/42",
                    "issue_type": "pull_request",
                }
            ],
            api_budget={
                "core_remaining": 4999,
                "core_limit": 5000,
                "core_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
                "graphql_remaining": 4998,
                "graphql_limit": 5000,
                "graphql_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
            },
            next_expected_fetch=datetime(2025, 1, 10, 12, 40, tzinfo=UTC),
        )

        with TestClient(app) as client:
            response = client.get("/admin")

        assert response.status_code == 200
        assert "Recent activity" in response.text
        assert "REST API budget" in response.text
        assert "4999 / 5000 remaining" in response.text
        assert "GraphQL API budget" in response.text
        assert "4998 / 5000 remaining" in response.text
        assert "Next open-issue fetch" in response.text
        assert "2025-01-10 12:40 PM UTC" in response.text
        assert "Closed after merge" in response.text
        assert "#42" in response.text
        assert "#42" in response.text
        assert "closed" in response.text
        assert "Closed after merge" in response.text

    def test_admin_page_shows_unknown_when_next_fetch_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin shows Unknown when no next open-issue fetch is available."""
        app = _create_admin_app()
        _stub_admin_page_metrics(
            monkeypatch,
            api_budget={
                "core_remaining": 100,
                "core_limit": 5000,
                "core_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
                "graphql_remaining": 200,
                "graphql_limit": 5000,
                "graphql_reset": datetime(2025, 1, 10, 13, 0, tzinfo=UTC),
            },
        )

        with TestClient(app) as client:
            response = client.get("/admin")

        assert response.status_code == 200
        assert "Next open-issue fetch" in response.text
        assert "Unknown" in response.text

    def test_admin_page_handles_api_budget_lookup_failures(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """GET /admin keeps rendering when the API budget lookup fails."""
        app = _create_admin_app()
        _stub_admin_page_metrics(
            monkeypatch,
            api_budget_exception=GithubException(401, {"message": "Bad credentials"}),
        )

        with caplog.at_level(logging.WARNING, logger="craft_dashboard.routes.admin"):
            with TestClient(app) as client:
                response = client.get("/admin")

        assert response.status_code == 200
        assert "REST API budget" in response.text
        assert "GraphQL API budget" in response.text
        assert response.text.count("Unknown") >= 2
        assert "Admin page: API budget lookup failed" in caplog.text

    def test_admin_evaluations_page_calls_admin_service_sequentially(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin/evaluations does not overlap AsyncSession-backed calls."""
        app = _create_admin_app()
        state = {"active": 0, "max_active": 0}

        def _guard(result):
            async def _inner(self, *args, **kwargs):
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                await asyncio.sleep(0)
                state["active"] -= 1
                return result

            return _inner

        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_lifetime_token_stats",
            _guard(
                {
                    "evaluations": 0,
                    "tokens": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                }
            ),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_seven_day_token_stats",
            _guard(
                {
                    "evaluations": 0,
                    "tokens": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                }
            ),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_llm_service_status",
            _guard(
                {
                    "status": "unknown",
                    "last_poll_at": None,
                    "last_result_at": None,
                    "quota_resume_at": None,
                }
            ),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_recent_evaluations",
            _guard(([], 0)),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_daily_evaluation_stats",
            _guard([]),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_queue_depth_history",
            _guard([]),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_outdated_evaluation_counts",
            _guard(
                {
                    "never_evaluated": 0,
                    "version_outdated": 0,
                    "content_changed": 0,
                }
            ),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_commit_scan_history",
            _guard([]),
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_commit_scan_summary",
            _guard({"rolling_total": 0, "warn_threshold": 200, "warn": False}),
        )

        with TestClient(app) as client:
            response = client.get("/admin/evaluations")

        assert response.status_code == 200
        assert state["max_active"] == 1

    def test_admin_evaluations_page_renders_charts_in_full_width_columns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET /admin/evaluations renders charts inside col-12 full-width columns."""
        app = _create_admin_app()

        async def _stub_token_stats(self, *args, **kwargs):
            return {
                "evaluations": 1,
                "tokens": 100,
                "prompt_tokens": 80,
                "completion_tokens": 20,
            }

        async def _stub_status(self, *args, **kwargs):
            return {
                "status": "running",
                "last_poll_at": None,
                "last_result_at": None,
                "quota_resume_at": None,
            }

        async def _stub_recent(self, *args, **kwargs):
            return [], 0

        async def _stub_daily(self, *args, **kwargs):
            return []

        async def _stub_queue(self, *args, **kwargs):
            return [
                {
                    "captured_at": "2026-09-16T10:00:00Z",
                    "pending_count": 5,
                    "total_open": 20,
                }
            ]

        async def _stub_outdated(self, *args, **kwargs):
            return {
                "never_evaluated": 0,
                "version_outdated": 0,
                "content_changed": 0,
            }

        async def _stub_scan_history(self, *args, **kwargs):
            return [
                {
                    "day": "2026-09-16",
                    "qualified_ref": 1,
                    "path": 0,
                    "semantic": 0,
                    "bare_ref": 0,
                    "launchpad": 0,
                }
            ]

        async def _stub_scan_summary(self, *args, **kwargs):
            return {"rolling_total": 1, "warn_threshold": 200, "warn": False}

        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_lifetime_token_stats",
            _stub_token_stats,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_seven_day_token_stats",
            _stub_token_stats,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_llm_service_status",
            _stub_status,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_recent_evaluations",
            _stub_recent,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_daily_evaluation_stats",
            _stub_daily,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_queue_depth_history",
            _stub_queue,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_outdated_evaluation_counts",
            _stub_outdated,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_commit_scan_history",
            _stub_scan_history,
        )
        monkeypatch.setattr(
            "craft_dashboard.routes.admin.AdminService.get_commit_scan_summary",
            _stub_scan_summary,
        )

        with TestClient(app) as client:
            response = client.get("/admin/evaluations")

        assert response.status_code == 200
        assert (
            '<div style="position: relative; width: 100%; height: 320px;">\n'
            '      <canvas id="queue-depth-chart" style="width: 100%; height: 100%;"></canvas>\n'
            "    </div>" in response.text
        )
        assert (
            '<div style="position: relative; width: 100%; height: 320px;">\n'
            '      <canvas id="invalidations-chart" style="width: 100%; height: 100%;"></canvas>\n'
            "    </div>" in response.text
        )
        assert "maintainAspectRatio: false" in response.text
        assert (
            '<script src="/static/vendor/chart.umd.min.js"></script>' in response.text
        )
        # Ensure col-12 is used instead of bare col inside the chart rows
        assert (
            '<div class="row">\n  <div class="col-12">\n    <h3>Eval queue depth over time</h3>'
            in response.text
        )
        assert (
            '<div class="row">\n  <div class="col-12">\n    <h3>Daily invalidations by signal</h3>'
            in response.text
        )


class TestSpawnBackground:
    """_spawn_background holds a strong reference to the task until it ends.

    Regression: the ``asyncio.create_task`` result was discarded and asyncio
    keeps only a weak reference to a task — a fire-and-forget task (the refresh
    subprocess) could be garbage-collected before it ever ran.
    """

    async def test_retains_task_while_running_and_releases_on_completion(self) -> None:
        admin_routes._background_tasks.clear()

        async def _work():
            return "done"

        task = admin_routes._spawn_background(_work())
        try:
            # Held by a strong reference while the task is alive.
            assert task in admin_routes._background_tasks
            await task
            # The done callback is scheduled via call_soon; let the loop run it.
            await asyncio.sleep(0)
            # Released once the task completes.
            assert task not in admin_routes._background_tasks
        finally:
            admin_routes._background_tasks.clear()
