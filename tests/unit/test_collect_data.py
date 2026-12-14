"""Tests for the data collection script logging."""

import importlib.util
import json
import logging
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import urllib3.exceptions
from github import GithubException
from sqlalchemy.dialects import postgresql as pg_dialect

MODULE_PATH = (
    pathlib.Path(__file__).resolve().parents[2] / "scripts" / "collect_data.py"
)
SPEC = importlib.util.spec_from_file_location("collect_data_script", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
collect_data = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collect_data)

from craft_dashboard.collectors import RateLimitError  # noqa: E402
from scripts.collect import (  # noqa: E402
    github_pass,
    launchpad_pass,
    projects,
    retry,
    runs,
)


class _FakeResult:
    def __init__(self, value: int | None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> int | None:
        return self._value

    def scalar_one(self) -> int:
        assert self._value is not None
        return self._value


class _FakeSession:
    def __init__(self, result_value: int | None) -> None:
        self._result_value = result_value

    async def execute(self, _stmt: object) -> _FakeResult:
        return _FakeResult(self._result_value)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class _RecordingSession:
    """Fake session that records executed statements."""

    def __init__(self, project_id: int = 1) -> None:
        self._project_id = project_id
        self.executed_statements: list = []

    async def execute(self, stmt: object) -> _FakeResult:
        self.executed_statements.append(stmt)
        return _FakeResult(self._project_id)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


def _make_session_factory(result_value: int | None = None):
    @asynccontextmanager
    async def _session() -> AsyncIterator[_FakeSession]:
        yield _FakeSession(result_value)

    return _session


class TestGetOrCreateProject:
    @pytest.mark.asyncio
    async def test_returns_project_id(self) -> None:
        session = _RecordingSession(project_id=42)

        result = await projects._get_or_create_project(
            session, "snapcraft", "application", 0
        )

        assert result == 42

    @pytest.mark.asyncio
    async def test_uses_on_conflict_do_update(self) -> None:
        """Verify the upsert updates category and display_order on conflict."""
        session = _RecordingSession(project_id=7)

        await projects._get_or_create_project(session, "snapcraft", "application", 0)

        upsert_stmt = session.executed_statements[0]
        compiled = str(upsert_stmt.compile(dialect=pg_dialect.dialect()))
        assert "ON CONFLICT" in compiled
        assert "DO UPDATE SET" in compiled
        assert "category" in compiled
        assert "display_order" in compiled


class TestSummarizeException:
    def test_github_exception_is_concise(self) -> None:
        # Simulate the huge partial GraphQL response PyGithub embeds in `data`.
        huge_data = {"errors": [{"message": "boom"}], "data": {"x": "y" * 100_000}}
        exc = GithubException(400, data=huge_data, headers={}, message="400 boom")

        summary = collect_data._summarize_exception(exc)

        assert summary == "400 400 boom"
        assert len(summary) < 100

    def test_github_exception_without_message_uses_status_only(self) -> None:
        exc = GithubException(500, data=None, headers={})

        summary = collect_data._summarize_exception(exc)

        assert summary == "500"

    def test_long_generic_exception_is_truncated(self) -> None:
        exc = ValueError("x" * 1000)

        summary = collect_data._summarize_exception(exc)

        assert summary.startswith("x" * 500)
        assert summary.endswith("[truncated, 1000 chars total]")
        assert len(summary) < 600

    def test_short_generic_exception_is_unchanged(self) -> None:
        exc = ValueError("short error")

        summary = collect_data._summarize_exception(exc)

        assert summary == "short error"


class TestRetryGithub:
    """Tests for _retry_github's transient-error retry behavior.

    Regression coverage for the craft-parts production incident: GitHub
    occasionally truncates a large GraphQL response mid-stream, which
    PyGithub surfaces as a bare TypeError, json.JSONDecodeError, or
    urllib3/requests connection error rather than a GithubException — these
    used to bypass retry entirely and permanently fail the collection run.
    """

    @pytest.mark.asyncio
    async def test_retries_github_exception(self) -> None:
        attempts = 0

        async def flaky() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise GithubException(503, data=None, headers={})
            return "ok"

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        result = await retry._retry_github(flaky, "test op")

        assert result == "ok"
        assert attempts == 3

    @pytest.mark.asyncio
    async def test_retries_json_decode_error(self) -> None:
        attempts = 0

        async def flaky() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise json.JSONDecodeError("Unterminated string", "{", 5)
            return "ok"

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        result = await retry._retry_github(flaky, "test op")

        assert result == "ok"
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_retries_nonetype_typeerror(self) -> None:
        """Covers PyGithub's `if "errors" in data` crashing when a truncated
        response body causes `data` to end up `None`."""
        attempts = 0

        async def flaky() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise TypeError("argument of type 'NoneType' is not iterable")
            return "ok"

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        result = await retry._retry_github(flaky, "test op")

        assert result == "ok"
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_retries_protocol_error(self) -> None:
        attempts = 0

        async def flaky() -> str:
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise urllib3.exceptions.ProtocolError("Response ended prematurely")
            return "ok"

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        result = await retry._retry_github(flaky, "test op")

        assert result == "ok"
        assert attempts == 2

    @pytest.mark.asyncio
    async def test_reraises_transient_error_after_exhausting_attempts(self) -> None:
        async def always_fails() -> str:
            raise json.JSONDecodeError("Unterminated string", "{", 5)

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        with pytest.raises(json.JSONDecodeError):
            await retry._retry_github(always_fails, "test op")

    @pytest.mark.asyncio
    async def test_does_not_retry_unrelated_exception(self) -> None:
        attempts = 0

        async def flaky() -> str:
            nonlocal attempts
            attempts += 1
            raise ValueError("not a transient/network error")

        retry._GITHUB_RETRY_BASE_SLEEP = 0
        with pytest.raises(ValueError, match="not a transient/network error"):
            await retry._retry_github(flaky, "test op")

        assert attempts == 1


class TestCollectGithubLogging:
    @pytest.mark.asyncio
    async def test_collect_github_logs_timed_phase_completion(
        self, monkeypatch, caplog
    ) -> None:
        token = ("tok", "en")[0] + ("tok", "en")[1]
        settings = SimpleNamespace(
            github_token=token,
            refresh_age_days=7,
            collect_dependencies_interval_hours=24,
            collect_releases_interval_hours=24,
            collect_ci_interval_hours=1,
            collect_project_concurrency=2,
        )
        config = SimpleNamespace(
            craft_projects=["snapcraft"],
            craft_applications=["snapcraft"],
            craft_libraries=[],
            maintainers=["alice"],
            hotfix_min_versions={},
            refresh_interval_days=7,
            filtered_issues={},
        )
        dep_collector = MagicMock()
        dep_collector.collect_dependencies = AsyncMock(return_value=7)
        gh_collector = MagicMock()
        gh_collector.collect_issues = AsyncMock(return_value=4)
        gh_collector.collect_releases = AsyncMock(return_value=3)

        monkeypatch.setattr(
            github_pass,
            "DependencyCollector",
            lambda token, org, craft_libraries: dep_collector,
        )
        monkeypatch.setattr(
            github_pass,
            "GitHubCollector",
            lambda token, org, maintainers: gh_collector,
        )
        monkeypatch.setattr(
            github_pass, "_get_or_create_project", AsyncMock(return_value=101)
        )
        monkeypatch.setattr(github_pass, "generate_snapshot", AsyncMock())
        monkeypatch.setattr(github_pass, "update_refresh_schedule", AsyncMock())
        monkeypatch.setattr(github_pass, "record_refresh_error", AsyncMock())
        monkeypatch.setattr(
            github_pass, "is_due_for_refresh", lambda next_refresh: True
        )
        monkeypatch.setattr(collect_data.asyncio, "sleep", AsyncMock())

        caplog.set_level(logging.INFO)

        result = await collect_data._collect_github(
            settings,
            config,
            _make_session_factory(),
            projects=["snapcraft"],
            run_started_at=collect_data.time.monotonic(),
            mode="full",
        )

        assert result.projects_processed == {"snapcraft"}
        assert result.issues_collected == 4
        assert "Collecting GitHub data for snapcraft (elapsed:" in caplog.text
        assert (
            "canonical/snapcraft: dependencies collected (7 dependencies) in "
            in caplog.text
        )
        assert "canonical/snapcraft: issues collection completed in " in caplog.text
        assert "(4 issues collected)" in caplog.text
        assert "canonical/snapcraft: releases collected (3 branches) in " in caplog.text
        assert "Generated snapshot for snapcraft in " in caplog.text


class TestReleaseCollectionIndependentOfRefresh:
    """Regression: releases must be collected even when refresh is not due."""

    @pytest.mark.asyncio
    async def test_releases_collected_when_refresh_not_due(
        self, monkeypatch, caplog
    ) -> None:
        token = ("tok", "en")[0] + ("tok", "en")[1]
        settings = SimpleNamespace(
            github_token=token,
            refresh_age_days=7,
            collect_dependencies_interval_hours=24,
            collect_releases_interval_hours=24,
            collect_ci_interval_hours=1,
            collect_project_concurrency=2,
        )
        config = SimpleNamespace(
            craft_projects=["snapcraft"],
            craft_applications=["snapcraft"],
            craft_libraries=[],
            maintainers=["alice"],
            hotfix_min_versions={},
            refresh_interval_days=7,
            filtered_issues={},
        )
        dep_collector = MagicMock()
        dep_collector.collect_dependencies = AsyncMock(return_value=0)
        gh_collector = MagicMock()
        gh_collector.collect_issues = AsyncMock(return_value=0)
        gh_collector.collect_releases = AsyncMock(return_value=5)

        monkeypatch.setattr(
            github_pass,
            "DependencyCollector",
            lambda token, org, craft_libraries: dep_collector,
        )
        monkeypatch.setattr(
            github_pass,
            "GitHubCollector",
            lambda token, org, maintainers: gh_collector,
        )
        monkeypatch.setattr(
            github_pass, "_get_or_create_project", AsyncMock(return_value=101)
        )
        monkeypatch.setattr(github_pass, "generate_snapshot", AsyncMock())
        monkeypatch.setattr(github_pass, "update_refresh_schedule", AsyncMock())
        monkeypatch.setattr(github_pass, "record_refresh_error", AsyncMock())
        monkeypatch.setattr(
            github_pass, "is_due_for_refresh", lambda next_refresh: False
        )
        monkeypatch.setattr(collect_data.asyncio, "sleep", AsyncMock())

        caplog.set_level(logging.INFO)

        await collect_data._collect_github(
            settings,
            config,
            _make_session_factory(),
            projects=["snapcraft"],
            run_started_at=collect_data.time.monotonic(),
            mode="full",
        )

        gh_collector.collect_releases.assert_called_once()
        assert "releases collected (5 branches)" in caplog.text
        gh_collector.collect_issues.assert_not_called()

    @pytest.mark.asyncio
    async def test_releases_collected_for_libraries(self, monkeypatch, caplog) -> None:
        """Libraries should also have releases collected (for hotfix branch tracking)."""
        token = ("tok", "en")[0] + ("tok", "en")[1]
        settings = SimpleNamespace(
            github_token=token,
            refresh_age_days=7,
            collect_dependencies_interval_hours=24,
            collect_releases_interval_hours=24,
            collect_ci_interval_hours=1,
            collect_project_concurrency=2,
        )
        config = SimpleNamespace(
            craft_projects=["craft-parts"],
            craft_applications=[],  # craft-parts is a library, not app
            craft_libraries=["craft-parts"],
            maintainers=["alice"],
            hotfix_min_versions={},
            refresh_interval_days=7,
            filtered_issues={},
        )
        dep_collector = MagicMock()
        dep_collector.collect_dependencies = AsyncMock(return_value=0)
        gh_collector = MagicMock()
        gh_collector.collect_issues = AsyncMock(return_value=0)
        gh_collector.collect_releases = AsyncMock(return_value=2)

        monkeypatch.setattr(
            github_pass,
            "DependencyCollector",
            lambda token, org, craft_libraries: dep_collector,
        )
        monkeypatch.setattr(
            github_pass,
            "GitHubCollector",
            lambda token, org, maintainers: gh_collector,
        )
        monkeypatch.setattr(
            github_pass, "_get_or_create_project", AsyncMock(return_value=201)
        )
        monkeypatch.setattr(github_pass, "generate_snapshot", AsyncMock())
        monkeypatch.setattr(github_pass, "update_refresh_schedule", AsyncMock())
        monkeypatch.setattr(github_pass, "record_refresh_error", AsyncMock())
        monkeypatch.setattr(
            github_pass, "is_due_for_refresh", lambda next_refresh: False
        )
        monkeypatch.setattr(collect_data.asyncio, "sleep", AsyncMock())

        caplog.set_level(logging.INFO)

        await collect_data._collect_github(
            settings,
            config,
            _make_session_factory(),
            projects=["craft-parts"],
            run_started_at=collect_data.time.monotonic(),
        )

        gh_collector.collect_releases.assert_called_once()
        assert "releases collected (2 branches)" in caplog.text


class TestCollectLaunchpadLogging:
    @pytest.mark.asyncio
    async def test_collect_launchpad_logs_bug_collection_timing(
        self, monkeypatch, caplog
    ) -> None:
        config = SimpleNamespace(
            launchpad_projects=["snapcraft"],
            craft_projects=[],
            maintainers=["alice"],
            launchpad_maintainers=["alice"],
            filtered_issues={},
        )
        lp_collector = MagicMock()
        lp_collector.collect_bugs = AsyncMock(return_value=150)

        monkeypatch.setattr(
            launchpad_pass,
            "LaunchpadCollector",
            lambda projects, launchpad_maintainers: lp_collector,
        )
        monkeypatch.setattr(
            launchpad_pass, "_get_or_create_project", AsyncMock(return_value=202)
        )
        monkeypatch.setattr(launchpad_pass, "generate_snapshot", AsyncMock())

        caplog.set_level(logging.INFO)

        result = await collect_data._collect_launchpad(
            config,
            _make_session_factory(result_value=202),
            projects=["snapcraft"],
            run_started_at=collect_data.time.monotonic(),
        )

        assert result.projects_processed == {"snapcraft"}
        assert result.issues_collected == 150
        assert "Collecting Launchpad data for snapcraft (elapsed:" in caplog.text
        assert "snapcraft (launchpad): 150 bugs fetched in " in caplog.text


class TestGitHubRateLimitHalt:
    """Regression: RateLimitError must cleanly halt collection pass without cascading errors."""

    @pytest.mark.asyncio
    async def test_rate_limit_halts_and_skips_remaining_projects(
        self, monkeypatch, caplog
    ) -> None:
        token = ("tok", "en")[0] + ("tok", "en")[1]
        settings = SimpleNamespace(
            github_token=token,
            refresh_age_days=7,
            collect_dependencies_interval_hours=24,
            collect_releases_interval_hours=24,
            collect_ci_interval_hours=1,
            # Sequential execution keeps the halt deterministic: the first
            # RateLimitError must stop later projects from starting.
            collect_project_concurrency=1,
        )
        config = SimpleNamespace(
            craft_projects=["snapcraft", "rockcraft"],
            craft_applications=["snapcraft", "rockcraft"],
            craft_libraries=[],
            maintainers=["alice"],
            hotfix_min_versions={},
            refresh_interval_days=7,
            filtered_issues={},
        )
        dep_collector = MagicMock()
        dep_collector.collect_dependencies = AsyncMock(return_value=0)
        gh_collector = MagicMock()
        gh_collector.collect_releases = AsyncMock(return_value=1)
        gh_collector.collect_issues = AsyncMock(
            side_effect=RateLimitError(resource="graphql", remaining=0, limit=5000)
        )
        record_error = AsyncMock()

        monkeypatch.setattr(
            github_pass,
            "DependencyCollector",
            lambda token, org, craft_libraries: dep_collector,
        )
        monkeypatch.setattr(
            github_pass,
            "GitHubCollector",
            lambda token, org, maintainers: gh_collector,
        )
        monkeypatch.setattr(
            github_pass, "_get_or_create_project", AsyncMock(return_value=101)
        )
        monkeypatch.setattr(github_pass, "generate_snapshot", AsyncMock())
        monkeypatch.setattr(github_pass, "record_refresh_error", record_error)
        monkeypatch.setattr(
            github_pass, "_check_initial_rate_limit", lambda collector: None
        )
        monkeypatch.setattr(
            github_pass,
            "_log_rate_limit_after_project",
            AsyncMock(),
        )

        caplog.set_level(logging.WARNING)

        result = await collect_data._collect_github(
            settings,
            config,
            _make_session_factory(),
            projects=["snapcraft", "rockcraft"],
            run_started_at=collect_data.time.monotonic(),
            mode="open",
        )

        assert (
            "GitHub rate limit exhausted: graphql rate limit exhausted" in caplog.text
        )
        assert len(result.errors) == 1
        assert result.errors[0]["source"] == "github"
        assert "graphql rate limit exhausted" in result.errors[0]["error"]
        assert result.projects_processed == {"snapcraft"}
        record_error.assert_not_called()


class TestMainLogging:
    @pytest.mark.asyncio
    async def test_main_logs_final_collection_summary(
        self, monkeypatch, caplog
    ) -> None:
        fake_engine = MagicMock()
        fake_engine.dispose = AsyncMock()
        settings = SimpleNamespace(
            log_level="INFO",
            config_file="craft-dashboard.toml",
            database_url="postgresql://db/test",
        )

        monotonic_values = iter([10.0, 145.0])

        def fake_monotonic() -> float:
            return next(monotonic_values, 145.0)

        monkeypatch.setattr(collect_data, "Settings", lambda: settings)
        monkeypatch.setattr(collect_data, "load_config", lambda path: SimpleNamespace())
        monkeypatch.setattr(collect_data, "get_engine", lambda url: fake_engine)
        monkeypatch.setattr(
            collect_data, "get_session_factory", lambda engine: "session-factory"
        )
        monkeypatch.setattr(
            runs,
            "_get_running_collection_run",
            AsyncMock(return_value=None),
            raising=False,
        )
        monkeypatch.setattr(
            collect_data,
            "_create_collection_run",
            AsyncMock(return_value=SimpleNamespace(id=1)),
        )
        monkeypatch.setattr(
            collect_data,
            "_finish_collection_run",
            AsyncMock(),
        )
        monkeypatch.setattr(
            collect_data,
            "_collect_github",
            AsyncMock(
                return_value=collect_data.CollectionStats(
                    projects_processed={"snapcraft", "rockcraft"},
                    issues_collected=40,
                )
            ),
        )
        monkeypatch.setattr(
            collect_data,
            "_collect_launchpad",
            AsyncMock(
                return_value=collect_data.CollectionStats(
                    projects_processed={"snapcraft"},
                    issues_collected=10,
                )
            ),
        )
        monkeypatch.setattr(
            collect_data,
            "time",
            SimpleNamespace(monotonic=fake_monotonic),
        )

        caplog.set_level(logging.INFO)

        await collect_data._main("all", 0, [], verbose=False)

        assert (
            "Collection complete: 2 projects processed, 50 issues collected, total time: 2m 15s"
            in caplog.text
        )


class TestRotationMode:
    """Tests for `--mode rotation`, the hourly continuous-rotation selector."""

    def _patch_common(self, monkeypatch) -> None:
        fake_engine = MagicMock()
        fake_engine.dispose = AsyncMock()
        settings = SimpleNamespace(
            log_level="INFO",
            config_file="craft-dashboard.toml",
            database_url="postgresql://db/test",
        )
        monkeypatch.setattr(collect_data, "Settings", lambda: settings)
        monkeypatch.setattr(collect_data, "load_config", lambda path: SimpleNamespace())
        monkeypatch.setattr(collect_data, "get_engine", lambda url: fake_engine)
        monkeypatch.setattr(
            collect_data, "get_session_factory", lambda engine: _make_session_factory()
        )
        monkeypatch.setattr(
            collect_data,
            "_wait_for_source_available",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            collect_data,
            "_create_collection_run",
            AsyncMock(return_value=SimpleNamespace(id=1)),
        )
        monkeypatch.setattr(collect_data, "_finish_collection_run", AsyncMock())

    @pytest.mark.asyncio
    async def test_rotation_selects_github_project(self, monkeypatch) -> None:
        """Rotation mode fully refreshes just the selected GitHub project."""
        self._patch_common(monkeypatch)
        monkeypatch.setattr(
            collect_data,
            "get_least_recently_refreshed",
            AsyncMock(return_value=(1, "charmcraft", "github")),
        )
        collect_github_mock = AsyncMock(
            return_value=collect_data.CollectionStats(
                projects_processed={"charmcraft"}, issues_collected=5
            )
        )
        monkeypatch.setattr(collect_data, "_collect_github", collect_github_mock)
        collect_launchpad_mock = AsyncMock()
        monkeypatch.setattr(collect_data, "_collect_launchpad", collect_launchpad_mock)

        await collect_data._main("all", 0, [], verbose=False, mode="rotation")

        collect_github_mock.assert_awaited_once()
        _args, kwargs = collect_github_mock.await_args
        assert kwargs["projects"] == ["charmcraft"]
        assert kwargs["force_schedule"] is True
        assert kwargs["mode"] == "all"
        collect_launchpad_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rotation_selects_launchpad_project(self, monkeypatch) -> None:
        """Rotation mode strips the ' (launchpad)' display suffix before collecting."""
        self._patch_common(monkeypatch)
        monkeypatch.setattr(
            collect_data,
            "get_least_recently_refreshed",
            AsyncMock(return_value=(2, "snapcraft (launchpad)", "launchpad")),
        )
        collect_github_mock = AsyncMock()
        monkeypatch.setattr(collect_data, "_collect_github", collect_github_mock)
        collect_launchpad_mock = AsyncMock(
            return_value=collect_data.CollectionStats(
                projects_processed={"snapcraft"}, issues_collected=3
            )
        )
        monkeypatch.setattr(collect_data, "_collect_launchpad", collect_launchpad_mock)

        await collect_data._main("all", 0, [], verbose=False, mode="rotation")

        collect_launchpad_mock.assert_awaited_once()
        _args, kwargs = collect_launchpad_mock.await_args
        assert kwargs["projects"] == ["snapcraft"]
        collect_github_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rotation_no_projects_is_a_noop(self, monkeypatch, caplog) -> None:
        """With no projects to rotate to, rotation logs a warning and returns cleanly."""
        self._patch_common(monkeypatch)
        monkeypatch.setattr(
            collect_data,
            "get_least_recently_refreshed",
            AsyncMock(return_value=None),
        )
        collect_github_mock = AsyncMock()
        collect_launchpad_mock = AsyncMock()
        monkeypatch.setattr(collect_data, "_collect_github", collect_github_mock)
        monkeypatch.setattr(collect_data, "_collect_launchpad", collect_launchpad_mock)

        caplog.set_level(logging.WARNING)
        await collect_data._main("all", 0, [], verbose=False, mode="rotation")

        assert "Rotation: no projects found" in caplog.text
        collect_github_mock.assert_not_awaited()
        collect_launchpad_mock.assert_not_awaited()


class _RollbackTrackingSession:
    """Fake session that records whether a rollback was requested."""

    def __init__(self) -> None:
        self.rolled_back = False

    async def rollback(self) -> None:
        self.rolled_back = True


class TestPhaseFailureRollback:
    """A failed phase must not leave the shared session's transaction aborted.

    bincraft's CI pass aborted on a DataError (a 400+ character workflow
    name), and every later query on the same per-project session then failed
    with InFailedSQLTransactionError, taking the open-issue phase down with
    it.
    """

    @pytest.mark.asyncio
    async def test_failed_phase_rolls_back_and_skips_watermark(
        self, monkeypatch
    ) -> None:
        session = _RollbackTrackingSession()
        run = AsyncMock(return_value=False)
        upsert = AsyncMock()
        monkeypatch.setattr(github_pass, "_upsert_collection_watermark", upsert)
        monkeypatch.setattr(
            github_pass, "_get_collection_watermark", AsyncMock(return_value=None)
        )

        await github_pass._run_phase_when_due(
            session,
            387214,
            "bincraft",
            "github:ci",
            1,
            force=True,
            phase_name="ci",
            run=run,
        )

        run.assert_awaited_once()
        assert session.rolled_back
        upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_successful_phase_skips_rollback_and_advances_watermark(
        self, monkeypatch
    ) -> None:
        session = _RollbackTrackingSession()
        run = AsyncMock(return_value=True)
        upsert = AsyncMock()
        monkeypatch.setattr(github_pass, "_upsert_collection_watermark", upsert)
        monkeypatch.setattr(
            github_pass, "_get_collection_watermark", AsyncMock(return_value=None)
        )

        await github_pass._run_phase_when_due(
            session,
            387214,
            "bincraft",
            "github:ci",
            1,
            force=True,
            phase_name="ci",
            run=run,
        )

        assert not session.rolled_back
        upsert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_open_issue_failure_rolls_back_session(self, monkeypatch) -> None:
        session = _RollbackTrackingSession()
        config = SimpleNamespace(maintainers=["alice"], filtered_issues={})
        monkeypatch.setattr(
            github_pass, "_get_collection_watermark", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            github_pass,
            "_retry_github",
            AsyncMock(side_effect=RuntimeError("aborted")),
        )
        monkeypatch.setattr(github_pass, "record_refresh_error", AsyncMock())

        stats = github_pass.CollectionStats()
        await github_pass._collect_open_issues(
            MagicMock(),
            config,
            session,
            _make_session_factory(),
            "bincraft",
            387214,
            stats,
            set(),
            0,
            None,
        )

        assert session.rolled_back
        assert stats.errors[0]["project"] == "bincraft"
