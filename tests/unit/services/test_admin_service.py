"""Tests for the admin service."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from craft_dashboard.llm.evaluator import OPEN_ISSUE_EVAL_VERSION
from craft_dashboard.models.collection_run import CollectionRun
from craft_dashboard.models.commit_scan_run import CommitScanRun
from craft_dashboard.models.eval_queue_snapshot import EvalQueueSnapshot
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project
from craft_dashboard.models.refresh_schedule import RefreshSchedule
from craft_dashboard.services import admin_collection as admin_collection_module
from craft_dashboard.services.admin_service import AdminService
from sqlalchemy import select
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler

from tests.factories import make_project

if not hasattr(SQLiteTypeCompiler, "visit_JSONB"):
    SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


class FrozenStatsDateTime(datetime):
    """Frozen datetime for deterministic token stats."""

    frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        """Return a fixed current time."""
        if tz is None:
            return cls.frozen_now.replace(tzinfo=None)
        return cls.frozen_now.astimezone(tz)


async def _seed_admin_data(session) -> None:
    aggregate = Project(
        name="all-craft", category="aggregate", github_org="canonical", display_order=0
    )
    charmcraft = Project(
        name="charmcraft", category="library", github_org="canonical", display_order=1
    )
    snapcraft = Project(
        name="snapcraft",
        category="application",
        github_org="canonical",
        display_order=2,
    )
    session.add_all([aggregate, charmcraft, snapcraft])
    await session.flush()

    now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
    session.add_all(
        [
            Issue(
                project_id=snapcraft.id,
                source="github",
                external_id="1",
                issue_type="issue",
                title="Recent issue",
                body="Recent issue body",
                state="open",
                author="dev",
                author_is_maintainer=False,
                author_is_bot=False,
                labels=[],
                created_at=now - timedelta(days=4),
                updated_at=now - timedelta(days=1),
                closed_at=None,
                url="https://example.com/snapcraft/issues/1",
                metadata_={},
                comments=[],
                last_fetched_at=now,
            ),
            Issue(
                project_id=charmcraft.id,
                source="github",
                external_id="2",
                issue_type="issue",
                title="Older issue",
                body="Older issue body",
                state="open",
                author="dev",
                author_is_maintainer=False,
                author_is_bot=False,
                labels=[],
                created_at=now - timedelta(days=12),
                updated_at=now - timedelta(days=8),
                closed_at=None,
                url="https://example.com/charmcraft/issues/2",
                metadata_={},
                comments=[],
                last_fetched_at=now,
            ),
        ]
    )
    await session.flush()

    issues = (await session.execute(select(Issue).order_by(Issue.id))).scalars().all()
    recent_issue, older_issue = issues

    session.add_all(
        [
            LLMEvaluation(
                issue_id=recent_issue.id,
                model_name="gpt-4.1",
                summary="Recent evaluation",
                suggested_action="keep_open",
                suggested_action_reason="Still active",
                scores={},
                tokens_used=120,
                prompt_tokens=70,
                completion_tokens=50,
                llm_backend="test",
                evaluated_at=now - timedelta(days=2),
                issue_data_hash="recent",
                latest=True,
            ),
            LLMEvaluation(
                issue_id=older_issue.id,
                model_name="gpt-4.1",
                summary="Older evaluation",
                suggested_action="needs_review",
                suggested_action_reason="Needs follow-up",
                scores={},
                tokens_used=300,
                prompt_tokens=200,
                completion_tokens=100,
                llm_backend="test",
                evaluated_at=now - timedelta(days=10),
                issue_data_hash="older",
                latest=True,
            ),
        ]
    )

    session.add_all(
        [
            RefreshSchedule(
                project_id=snapcraft.id,
                source="github",
                next_refresh_at=datetime(2025, 1, 6, 10, 0, tzinfo=UTC),
                last_refreshed_at=datetime(2025, 1, 9, 10, 0, tzinfo=UTC),
            ),
            RefreshSchedule(
                project_id=snapcraft.id,
                source="launchpad",
                next_refresh_at=datetime(2025, 1, 8, 10, 0, tzinfo=UTC),
                last_refreshed_at=None,
            ),
            RefreshSchedule(
                project_id=charmcraft.id,
                source="github",
                next_refresh_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                last_refreshed_at=datetime(2025, 1, 5, 10, 0, tzinfo=UTC),
            ),
            RefreshSchedule(
                project_id=aggregate.id,
                source="github",
                next_refresh_at=datetime(2025, 1, 12, 10, 0, tzinfo=UTC),
                last_refreshed_at=datetime(2025, 1, 8, 10, 0, tzinfo=UTC),
            ),
        ]
    )
    await session.commit()


async def _seed(session, *entities) -> None:
    """Persist one or more entities for a test."""
    session.add_all(entities)
    await session.commit()


class TestAdminService:
    async def test_get_lifetime_token_stats_returns_aggregate_totals(
        self, test_db_session
    ) -> None:
        """Lifetime token stats include all evaluations."""
        await _seed_admin_data(test_db_session)

        stats = await AdminService(test_db_session).get_lifetime_token_stats()

        assert stats == {
            "evaluations": 2,
            "tokens": 420,
            "prompt_tokens": 270,
            "completion_tokens": 150,
            "embedding_tokens": 0,
        }

    async def test_get_token_stats_filters_to_recent_days(
        self, test_db_session
    ) -> None:
        """Token stats can be filtered to a trailing day window."""
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_tokens.datetime", FrozenStatsDateTime
        ):
            stats = await AdminService(test_db_session).get_token_stats(days=7)

        assert stats == {
            "evaluations": 1,
            "tokens": 120,
            "prompt_tokens": 70,
            "completion_tokens": 50,
            "embedding_tokens": 0,
        }

    async def test_get_seven_day_token_stats_uses_seven_day_window(
        self, test_db_session
    ) -> None:
        """Seven day token stats delegate to the shared filtered query."""
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_tokens.datetime", FrozenStatsDateTime
        ):
            stats = await AdminService(test_db_session).get_seven_day_token_stats()

        assert stats == {
            "evaluations": 1,
            "tokens": 120,
            "prompt_tokens": 70,
            "completion_tokens": 50,
            "embedding_tokens": 0,
        }

    async def test_get_project_refresh_list_orders_by_rotation_ascending(
        self, test_db_session
    ) -> None:
        """Refresh list excludes aggregates, includes both sources, ordered
        by last_refreshed_at ascending (never-refreshed first)."""
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_collection.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            refresh_list = await AdminService(
                test_db_session
            ).get_project_refresh_list()

        assert [(e["project"], e["source"]) for e in refresh_list] == [
            ("snapcraft", "launchpad"),  # never refreshed -> sorts first
            ("charmcraft", "github"),
            ("snapcraft", "github"),
        ]
        assert all("next_refresh_at" in e for e in refresh_list)
        # Check next_refresh_at offsets starting from next minute 17 (12:17 UTC)
        assert refresh_list[0]["next_refresh_at"] == datetime(
            2025, 1, 10, 12, 17, tzinfo=UTC
        )
        assert refresh_list[1]["next_refresh_at"] == datetime(
            2025, 1, 10, 13, 17, tzinfo=UTC
        )
        assert refresh_list[2]["next_refresh_at"] == datetime(
            2025, 1, 10, 14, 17, tzinfo=UTC
        )
        assert refresh_list[0]["hours_since_last"] is None
        assert refresh_list[1]["hours_since_last"] == 122  # 5 days 2 hours ago
        assert refresh_list[2]["hours_since_last"] == 26  # 1 day 2 hours ago

    async def test_get_project_refresh_list_aggregates_recent_failures_24h(
        self, test_db_session
    ) -> None:
        """Recent failures and last errors from collection runs in the last 24h are aggregated."""
        await _seed_admin_data(test_db_session)
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)

        test_db_session.add_all(
            [
                CollectionRun(
                    source="github",
                    started_at=now - timedelta(hours=2),
                    finished_at=now - timedelta(hours=2) + timedelta(minutes=5),
                    status="completed",
                    projects_processed=2,
                    issues_collected=10,
                    errors=[
                        {"project": "charmcraft", "error": "502 Bad Gateway"},
                        {"project": "snapcraft", "error": "Rate limit exceeded"},
                    ],
                ),
                CollectionRun(
                    source="github",
                    started_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(hours=1) + timedelta(minutes=5),
                    status="completed",
                    projects_processed=2,
                    issues_collected=10,
                    errors=[
                        {"project": "charmcraft", "error": "504 Gateway Timeout"},
                    ],
                ),
                # Run older than 24h should not be counted
                CollectionRun(
                    source="github",
                    started_at=now - timedelta(hours=25),
                    finished_at=now - timedelta(hours=25) + timedelta(minutes=5),
                    status="completed",
                    projects_processed=2,
                    issues_collected=10,
                    errors=[
                        {"project": "charmcraft", "error": "Old error"},
                    ],
                ),
            ]
        )
        await test_db_session.flush()

        with patch(
            "craft_dashboard.services.admin_collection.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = now
            refresh_list = await AdminService(
                test_db_session
            ).get_project_refresh_list()

        by_proj = {e["project"]: e for e in refresh_list if e["source"] == "github"}
        assert by_proj["charmcraft"]["recent_failures_24h"] == 2
        assert by_proj["charmcraft"]["recent_last_error"] == "504 Gateway Timeout"
        assert by_proj["snapcraft"]["recent_failures_24h"] == 1
        assert by_proj["snapcraft"]["recent_last_error"] == "Rate limit exceeded"

    async def test_get_project_names_excludes_aggregate_projects(
        self, test_db_session
    ) -> None:
        """Project names exclude aggregate projects and keep display order."""
        await _seed_admin_data(test_db_session)

        project_names = await AdminService(test_db_session).get_project_names()

        assert project_names == ["charmcraft", "snapcraft"]

    @pytest.mark.parametrize(
        ("ts", "expected"),
        [
            (None, None),
            (datetime(2025, 1, 10, 0, 1, tzinfo=UTC), 0),  # today
            (datetime(2025, 1, 9, 23, 59, tzinfo=UTC), 1),  # yesterday
            (datetime(2025, 1, 5, 10, 0, tzinfo=UTC), 5),  # 5 days ago
        ],
    )
    async def test_days_delta_uses_calendar_dates_not_floored_duration(
        self, ts, expected
    ) -> None:
        """`_days_delta` compares calendar dates, not a floored duration.

        Regression test for the "1 day ago" bug: a timestamp from moments
        ago used to floor to -1 day via `timedelta.days`, always rendering
        "1 day ago" instead of "today".
        """
        with patch(
            "craft_dashboard.services.admin_collection.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            assert admin_collection_module._days_delta(ts) == expected


class TestGetRecentIssueActivity:
    async def test_returns_most_recent_issue_activity_first(
        self, test_db_session
    ) -> None:
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        test_db_session.add_all(
            [
                IssueActivity(
                    project_id=project.id,
                    issue_number=11,
                    change_type="opened",
                    title="Oldest change",
                    occurred_at=datetime(2025, 1, 10, 9, 0, tzinfo=UTC),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=12,
                    change_type="updated",
                    title="Newest change",
                    occurred_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=13,
                    change_type="closed",
                    title="Middle change",
                    occurred_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                ),
            ]
        )
        await test_db_session.commit()

        activities, total = await AdminService(
            test_db_session
        ).get_recent_issue_activity(limit=2)

        assert [activity["title"] for activity in activities] == [
            "Newest change",
            "Middle change",
        ]
        assert activities[0]["project"] == "snapcraft"
        assert activities[0]["number"] == "12"
        assert activities[0]["change_type"] == "updated"
        assert activities[0]["issue_type"] == "issue"
        assert total == 3

    async def test_respects_offset(self, test_db_session) -> None:
        """Offset skips the newest rows, for paging further back in time."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        test_db_session.add_all(
            [
                IssueActivity(
                    project_id=project.id,
                    issue_number=11,
                    change_type="opened",
                    title="Oldest change",
                    occurred_at=datetime(2025, 1, 10, 9, 0, tzinfo=UTC),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=12,
                    change_type="updated",
                    title="Newest change",
                    occurred_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=13,
                    change_type="closed",
                    title="Middle change",
                    occurred_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                ),
            ]
        )
        await test_db_session.commit()

        activities, total = await AdminService(
            test_db_session
        ).get_recent_issue_activity(limit=2, offset=2)

        assert [activity["title"] for activity in activities] == ["Oldest change"]
        assert total == 3

    async def test_joins_issue_for_live_url(self, test_db_session) -> None:
        """The issue's live GitHub URL is joined in when the issue still exists."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        test_db_session.add(
            Issue(
                project_id=project.id,
                source="github",
                external_id="12",
                issue_type="issue",
                title="Live issue title",
                state="open",
                url="https://github.com/canonical/snapcraft/issues/12",
                last_fetched_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
            )
        )
        test_db_session.add(
            IssueActivity(
                project_id=project.id,
                issue_number=12,
                change_type="updated",
                title="Recorded title",
                occurred_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
            )
        )
        await test_db_session.commit()

        activities, _total = await AdminService(
            test_db_session
        ).get_recent_issue_activity()

        assert (
            activities[0]["url"] == "https://github.com/canonical/snapcraft/issues/12"
        )
        assert activities[0]["issue_type"] == "issue"

    async def test_excludes_filtered_issues(self, test_db_session) -> None:
        """Dependency-dashboard issues listed in filtered_issues are excluded."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        test_db_session.add_all(
            [
                IssueActivity(
                    project_id=project.id,
                    issue_number=4472,
                    change_type="updated",
                    title="Dependency Dashboard",
                    occurred_at=datetime(2025, 1, 10, 12, 0, tzinfo=UTC),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=12,
                    change_type="updated",
                    title="A real issue",
                    occurred_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                ),
            ]
        )
        await test_db_session.commit()

        activities, _total = await AdminService(
            test_db_session
        ).get_recent_issue_activity(filtered_issues={"snapcraft": ["4472"]})

        assert [activity["number"] for activity in activities] == ["12"]


class TestGetIssuesForRun:
    async def test_change_type_joined_from_matching_activity(
        self, test_db_session
    ) -> None:
        """An issue changed by this run shows its recorded change_type."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        run = CollectionRun(
            source="github",
            status="completed",
            started_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
        )
        test_db_session.add(run)
        await test_db_session.flush()

        test_db_session.add(
            Issue(
                project_id=project.id,
                source="github",
                external_id="12",
                issue_type="issue",
                title="Newly opened issue",
                state="open",
                url="https://github.com/canonical/snapcraft/issues/12",
                last_fetched_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                collection_run_id=run.id,
            )
        )
        test_db_session.add(
            IssueActivity(
                project_id=project.id,
                issue_number=12,
                change_type="created",
                title="Newly opened issue",
                occurred_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                collection_run_id=run.id,
            )
        )
        await test_db_session.commit()

        issues, total = await AdminService(test_db_session).get_issues_for_run(run.id)

        assert total == 1
        assert issues[0]["change_type"] == "created"
        assert issues[0]["project"] == "snapcraft"
        assert issues[0]["number"] == "12"
        assert issues[0]["issue_type"] == "issue"
        assert issues[0]["url"] == "https://github.com/canonical/snapcraft/issues/12"

    async def test_unchanged_issue_falls_back_to_unchanged(
        self, test_db_session
    ) -> None:
        """An issue collected but not changed this run shows change_type 'unchanged'."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        run = CollectionRun(
            source="github",
            status="completed",
            started_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
        )
        test_db_session.add(run)
        await test_db_session.flush()

        test_db_session.add(
            Issue(
                project_id=project.id,
                source="github",
                external_id="13",
                issue_type="issue",
                title="Untouched issue",
                state="open",
                url="https://github.com/canonical/snapcraft/issues/13",
                last_fetched_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                collection_run_id=run.id,
            )
        )
        await test_db_session.commit()

        issues, total = await AdminService(test_db_session).get_issues_for_run(run.id)

        assert total == 1
        assert issues[0]["change_type"] == "unchanged"
        occurred_at = issues[0]["occurred_at"]
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        assert occurred_at == datetime(2025, 1, 10, 11, 0, tzinfo=UTC)

    async def test_excludes_filtered_issues(self, test_db_session) -> None:
        """Dependency-dashboard issues listed in filtered_issues are excluded."""
        project = Project(
            name="snapcraft",
            category="application",
            github_org="canonical",
            display_order=1,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        run = CollectionRun(
            source="github",
            status="completed",
            started_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
        )
        test_db_session.add(run)
        await test_db_session.flush()

        test_db_session.add_all(
            [
                Issue(
                    project_id=project.id,
                    source="github",
                    external_id="4472",
                    issue_type="issue",
                    title="Dependency Dashboard",
                    state="open",
                    url="https://github.com/canonical/snapcraft/issues/4472",
                    last_fetched_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                    collection_run_id=run.id,
                ),
                Issue(
                    project_id=project.id,
                    source="github",
                    external_id="12",
                    issue_type="issue",
                    title="A real issue",
                    state="open",
                    url="https://github.com/canonical/snapcraft/issues/12",
                    last_fetched_at=datetime(2025, 1, 10, 11, 0, tzinfo=UTC),
                    collection_run_id=run.id,
                ),
            ]
        )
        await test_db_session.commit()

        issues, total = await AdminService(test_db_session).get_issues_for_run(
            run.id, filtered_issues={"snapcraft": ["4472"]}
        )

        assert total == 1
        assert [issue["number"] for issue in issues] == ["12"]


class TestGetApiBudget:
    async def test_returns_none_without_a_github_token(self, test_db_session) -> None:
        """The overview page must degrade to "Unknown" budget cards, not 500.

        PyGithub's Auth.Token asserts on empty tokens, so constructing the
        collector without a configured GITHUB_TOKEN (the state on any stack
        without credentials) previously crashed the whole admin page.
        """
        with (
            patch(
                "craft_dashboard.services.admin_collection.Settings",
                return_value=SimpleNamespace(github_token=""),
            ) as settings,
            patch(
                "craft_dashboard.services.admin_collection.GitHubCollector"
            ) as collector,
        ):
            budget = await AdminService(test_db_session).get_api_budget()

        assert budget is None
        collector.assert_not_called()
        assert settings.return_value.github_token == ""

    async def test_checks_rate_limit_off_event_loop(self, test_db_session) -> None:
        api_token = "unit-test-token"
        expected_budget = {
            "core_remaining": 4999,
            "core_limit": 5000,
            "core_reset": datetime(2025, 1, 10, 12, 30, tzinfo=UTC),
            "graphql_remaining": 4998,
            "graphql_limit": 5000,
            "graphql_reset": datetime(2025, 1, 10, 12, 45, tzinfo=UTC),
        }

        with (
            patch(
                "craft_dashboard.services.admin_collection.Settings",
                return_value=SimpleNamespace(github_token=api_token),
            ),
            patch(
                "craft_dashboard.services.admin_collection.GitHubCollector"
            ) as collector,
            patch(
                "craft_dashboard.services.admin_collection.asyncio.to_thread"
            ) as to_thread,
        ):
            to_thread.return_value = expected_budget

            budget = await AdminService(test_db_session).get_api_budget()

        assert collector.call_args.kwargs == {"token": api_token}
        to_thread.assert_awaited_once_with(collector.return_value.check_rate_limit)
        assert budget == expected_budget


class TestGetNextExpectedFetch:
    async def test_returns_ten_minutes_after_latest_completed_github_run(
        self, test_db_session
    ) -> None:
        test_db_session.add_all(
            [
                CollectionRun(
                    source="github",
                    started_at=datetime(2025, 1, 10, 9, 40, tzinfo=UTC),
                    finished_at=datetime(2025, 1, 10, 9, 42, tzinfo=UTC),
                    status="completed",
                    projects_processed=1,
                    issues_collected=10,
                    errors=[],
                    duration_seconds=120.0,
                ),
                CollectionRun(
                    source="github",
                    started_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                    finished_at=None,
                    status="running",
                    projects_processed=1,
                    issues_collected=3,
                    errors=[],
                    duration_seconds=None,
                ),
                CollectionRun(
                    source="github",
                    started_at=datetime(2025, 1, 10, 9, 55, tzinfo=UTC),
                    finished_at=datetime(2025, 1, 10, 9, 57, tzinfo=UTC),
                    status="failed",
                    projects_processed=1,
                    issues_collected=2,
                    errors=[{"error": "boom"}],
                    duration_seconds=120.0,
                ),
                CollectionRun(
                    source="launchpad",
                    started_at=datetime(2025, 1, 10, 10, 5, tzinfo=UTC),
                    finished_at=datetime(2025, 1, 10, 10, 6, tzinfo=UTC),
                    status="completed",
                    projects_processed=1,
                    issues_collected=4,
                    errors=[],
                    duration_seconds=60.0,
                ),
            ]
        )
        await test_db_session.commit()

        next_fetch = await AdminService(test_db_session).get_next_expected_fetch()

        assert next_fetch == datetime(2025, 1, 10, 9, 50, tzinfo=UTC)

    async def test_returns_none_when_no_completed_github_runs_exist(
        self, test_db_session
    ) -> None:
        test_db_session.add_all(
            [
                CollectionRun(
                    source="github",
                    started_at=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
                    finished_at=None,
                    status="running",
                    projects_processed=1,
                    issues_collected=0,
                    errors=[],
                    duration_seconds=None,
                ),
                CollectionRun(
                    source="launchpad",
                    started_at=datetime(2025, 1, 10, 10, 5, tzinfo=UTC),
                    finished_at=datetime(2025, 1, 10, 10, 6, tzinfo=UTC),
                    status="completed",
                    projects_processed=1,
                    issues_collected=4,
                    errors=[],
                    duration_seconds=60.0,
                ),
            ]
        )
        await test_db_session.commit()

        next_fetch = await AdminService(test_db_session).get_next_expected_fetch()

        assert next_fetch is None


class TestLLMServiceStatus:
    """Tests for AdminService.get_llm_service_status."""

    async def test_status_is_unknown_when_never_polled(self, test_db_session) -> None:
        """No recorded activity yet (e.g. right after a fresh deploy)."""
        with (
            patch(
                "craft_dashboard.services.admin_evaluations.get_eval_activity",
                return_value=(None, None),
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.get_quota_pause_until",
                return_value=None,
            ),
        ):
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status == {
            "status": "unknown",
            "last_poll_at": None,
            "last_result_at": None,
            "quota_resume_at": None,
        }

    async def test_status_is_running_when_recently_polled(
        self, test_db_session
    ) -> None:
        """A poll within the stale window counts as running."""
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
        last_poll = now - timedelta(seconds=10)
        last_result = now - timedelta(seconds=40)
        with (
            patch(
                "craft_dashboard.services.admin_evaluations.get_eval_activity",
                return_value=(last_poll, last_result),
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.get_quota_pause_until",
                return_value=None,
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.datetime",
                FrozenStatsDateTime,
            ),
        ):
            FrozenStatsDateTime.frozen_now = now
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status == {
            "status": "running",
            "last_poll_at": last_poll,
            "last_result_at": last_result,
            "quota_resume_at": None,
        }

    async def test_status_is_stalled_quota_when_quota_paused(
        self, test_db_session
    ) -> None:
        """A reported, unexpired quota pause overrides running/stalled."""
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
        last_poll = now - timedelta(seconds=10)
        resume_at = now + timedelta(minutes=20)
        with (
            patch(
                "craft_dashboard.services.admin_evaluations.get_eval_activity",
                return_value=(last_poll, None),
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.get_quota_pause_until",
                return_value=resume_at,
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.datetime",
                FrozenStatsDateTime,
            ),
        ):
            FrozenStatsDateTime.frozen_now = now
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status["status"] == "stalled_quota"
        assert status["quota_resume_at"] == resume_at

    async def test_status_is_stalled_when_poll_is_too_old(
        self, test_db_session
    ) -> None:
        """A poll older than the stale window counts as stalled."""
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
        last_poll = now - timedelta(minutes=10)
        with (
            patch(
                "craft_dashboard.services.admin_evaluations.get_eval_activity",
                return_value=(last_poll, None),
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.get_quota_pause_until",
                return_value=None,
            ),
            patch(
                "craft_dashboard.services.admin_evaluations.datetime",
                FrozenStatsDateTime,
            ),
        ):
            FrozenStatsDateTime.frozen_now = now
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status["status"] == "stalled"

    async def test_last_result_falls_back_to_persisted_evaluation(
        self, test_db_session
    ) -> None:
        """Falls back to the DB when in-memory activity was reset (e.g. by a redeploy).

        ``_last_result_submitted_at`` lives only in process memory, so it's
        ``None`` right after every app restart even if the worker submitted
        results for weeks beforehand. The admin page should show that
        persisted history instead of a misleading "Never".
        """
        project = Project(
            name="charmcraft",
            category="library",
            github_org="canonical",
            display_order=0,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        issue = Issue(
            project_id=project.id,
            source="github",
            external_id="1",
            issue_type="issue",
            title="Some issue",
            body="Body",
            state="open",
            author="dev",
            author_is_maintainer=False,
            author_is_bot=False,
            labels=[],
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, tzinfo=UTC),
            closed_at=None,
            url="https://example.com/charmcraft/issues/1",
            metadata_={},
            comments=[],
            last_fetched_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        test_db_session.add(issue)
        await test_db_session.flush()

        last_evaluated_at = datetime(2025, 1, 9, 8, 0, tzinfo=UTC)
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue.id,
                model_name="gpt-4.1",
                summary="Summary",
                suggested_action="keep_open",
                suggested_action_reason="Still active",
                scores={},
                tokens_used=100,
                prompt_tokens=60,
                completion_tokens=40,
                llm_backend="test",
                evaluated_at=last_evaluated_at,
                issue_data_hash="hash",
                latest=True,
            )
        )
        await test_db_session.commit()

        with patch(
            "craft_dashboard.services.admin_evaluations.get_eval_activity",
            return_value=(None, None),
        ):
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status["status"] == "unknown"
        assert status["last_result_at"] == last_evaluated_at

    async def test_last_result_ignores_pending_placeholder_rows(
        self, test_db_session
    ) -> None:
        """A claimed-but-unfinished "pending" row must not count as a result.

        ``/api/eval/next`` inserts a placeholder ``LLMEvaluation`` row
        (``model_name="pending"``, no summary) the moment it claims a
        never-before-evaluated issue, stamped with the claim time via the
        column's ``server_default``. That claim time isn't a real result and
        must not make "Last result" look more recent than the last actual
        completed evaluation.
        """
        project = Project(
            name="charmcraft",
            category="library",
            github_org="canonical",
            display_order=0,
        )
        test_db_session.add(project)
        await test_db_session.flush()

        issue = Issue(
            project_id=project.id,
            source="github",
            external_id="1",
            issue_type="issue",
            title="Some issue",
            body="Body",
            state="open",
            author="dev",
            author_is_maintainer=False,
            author_is_bot=False,
            labels=[],
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, tzinfo=UTC),
            closed_at=None,
            url="https://example.com/charmcraft/issues/1",
            metadata_={},
            comments=[],
            last_fetched_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        test_db_session.add(issue)
        await test_db_session.flush()

        completed_at = datetime(2025, 1, 9, 8, 0, tzinfo=UTC)
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue.id,
                model_name="gpt-4.1",
                summary="Summary",
                suggested_action="keep_open",
                suggested_action_reason="Still active",
                scores={},
                tokens_used=100,
                prompt_tokens=60,
                completion_tokens=40,
                llm_backend="test",
                evaluated_at=completed_at,
                issue_data_hash="hash",
                latest=True,
            )
        )
        # A newer "pending" claim placeholder, e.g. from a fresh poll of a
        # different issue — must not be picked up as the "last result".
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue.id,
                model_name="pending",
                summary=None,
                suggested_action=None,
                suggested_action_reason=None,
                scores={},
                tokens_used=0,
                prompt_tokens=0,
                completion_tokens=0,
                llm_backend="test",
                evaluated_at=datetime(2025, 1, 10, 18, 0, tzinfo=UTC),
                issue_data_hash="hash",
                latest=False,
            )
        )
        await test_db_session.commit()

        with patch(
            "craft_dashboard.services.admin_evaluations.get_eval_activity",
            return_value=(None, None),
        ):
            status = await AdminService(test_db_session).get_llm_service_status()

        assert status["last_result_at"] == completed_at

    """Tests for AdminService.get_recent_evaluations."""

    async def test_returns_evaluations_newest_first(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)

        recent, total = await AdminService(test_db_session).get_recent_evaluations(
            limit=20
        )

        assert [entry["suggested_action"] for entry in recent] == [
            "keep_open",
            "needs_review",
        ]
        assert recent[0]["project"] == "snapcraft"
        assert recent[0]["model_name"] == "gpt-4.1"
        assert "tokens_used" not in recent[0]
        assert total == 2

    async def test_respects_limit(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)

        recent, total = await AdminService(test_db_session).get_recent_evaluations(
            limit=1
        )

        assert len(recent) == 1
        assert recent[0]["suggested_action"] == "keep_open"
        assert total == 2

    async def test_respects_offset(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)

        recent, total = await AdminService(test_db_session).get_recent_evaluations(
            limit=1, offset=1
        )

        assert len(recent) == 1
        assert recent[0]["suggested_action"] == "needs_review"
        assert total == 2

    async def test_excludes_pending_and_released_claims(self, test_db_session) -> None:
        """Worker claims with model_name='pending' or 'released:...' are excluded."""
        await _seed_admin_data(test_db_session)
        now = datetime.now(tz=UTC)
        issue3 = Issue(
            project_id=1,
            source="github",
            external_id="3",
            issue_type="issue",
            title="Pending claim issue",
            state="open",
            url="https://example.com/3",
            last_fetched_at=now,
        )
        issue4 = Issue(
            project_id=1,
            source="github",
            external_id="4",
            issue_type="issue",
            title="Released claim issue",
            state="open",
            url="https://example.com/4",
            last_fetched_at=now,
        )
        test_db_session.add_all([issue3, issue4])
        await test_db_session.flush()

        # Add an in-flight worker claim and a released placeholder
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue3.id,
                model_name="pending",
                eval_type="scoring",
                evaluated_at=now,
                latest=True,
            )
        )
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue4.id,
                model_name="released:timeout",
                eval_type="scoring",
                evaluated_at=now,
                latest=True,
            )
        )
        await test_db_session.commit()

        recent, total = await AdminService(test_db_session).get_recent_evaluations(
            limit=20
        )

        assert not any(entry["model_name"] == "pending" for entry in recent)
        assert not any(entry["model_name"].startswith("released:") for entry in recent)
        assert total == 2


class TestDailyEvaluationStats:
    """Tests for AdminService.get_daily_evaluation_stats."""

    async def test_counts_evaluations_per_day_within_window(
        self, test_db_session
    ) -> None:
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            stats = await AdminService(test_db_session).get_daily_evaluation_stats(
                days=7
            )

        # Only the evaluation from 2 days ago falls within the 7-day window;
        # the one from 10 days ago is excluded.
        assert stats == [{"date": "2025-01-08", "count": 1}]

    async def test_excludes_evaluations_outside_window(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            stats = await AdminService(test_db_session).get_daily_evaluation_stats(
                days=14
            )

        assert len(stats) == 2

    async def test_orders_days_newest_first(self, test_db_session) -> None:
        """The admin table reads top-down, so the most recent day is first."""
        await _seed_admin_data(test_db_session)

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            stats = await AdminService(test_db_session).get_daily_evaluation_stats(
                days=14
            )

        assert stats == [
            {"date": "2025-01-08", "count": 1},
            {"date": "2024-12-31", "count": 1},
        ]

    async def test_excludes_pending_placeholder_rows(self, test_db_session) -> None:
        """A "pending" claim placeholder must not inflate a day's count.

        ``/api/eval/next`` inserts one of these the moment it claims a
        never-before-evaluated issue, stamped with the claim time — that's
        an in-flight claim, not a completed evaluation.
        """
        await _seed_admin_data(test_db_session)
        issue = (
            (await test_db_session.execute(select(Issue).order_by(Issue.id)))
            .scalars()
            .first()
        )
        test_db_session.add(
            LLMEvaluation(
                issue_id=issue.id,
                model_name="pending",
                summary=None,
                suggested_action=None,
                suggested_action_reason=None,
                scores={},
                tokens_used=0,
                prompt_tokens=0,
                completion_tokens=0,
                llm_backend="test",
                evaluated_at=datetime(2025, 1, 8, 9, 0, tzinfo=UTC),
                issue_data_hash="hash",
                latest=False,
            )
        )
        await test_db_session.commit()

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
            stats = await AdminService(test_db_session).get_daily_evaluation_stats(
                days=7
            )

        # Still just the one real evaluation from 2025-01-08; the pending
        # placeholder on the same day must not add a second count.
        assert stats == [{"date": "2025-01-08", "count": 1}]


class TestQueueDepthHistory:
    """Tests for AdminService.get_queue_depth_history."""

    async def test_returns_samples_within_window_ordered_by_time(
        self, test_db_session
    ) -> None:
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
        test_db_session.add_all(
            [
                EvalQueueSnapshot(
                    captured_at=now - timedelta(hours=1),
                    pending_count=5,
                    total_open=50,
                    evaluated_today=3,
                ),
                EvalQueueSnapshot(
                    captured_at=now - timedelta(hours=72),
                    pending_count=1,
                    total_open=40,
                    evaluated_today=1,
                ),
                EvalQueueSnapshot(
                    captured_at=now - timedelta(minutes=10),
                    pending_count=6,
                    total_open=51,
                    evaluated_today=4,
                ),
            ]
        )
        await test_db_session.commit()

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = now
            history = await AdminService(test_db_session).get_queue_depth_history(
                hours=48
            )

        assert [point["pending_count"] for point in history] == [5, 6]
        assert history[0]["captured_at"] < history[1]["captured_at"]

    async def test_defaults_to_45_days(self, test_db_session) -> None:
        now = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
        test_db_session.add_all(
            [
                EvalQueueSnapshot(
                    captured_at=now - timedelta(days=40),
                    pending_count=10,
                    total_open=50,
                    evaluated_today=3,
                ),
                EvalQueueSnapshot(
                    captured_at=now - timedelta(days=50),
                    pending_count=20,
                    total_open=50,
                    evaluated_today=1,
                ),
            ]
        )
        await test_db_session.commit()

        with patch(
            "craft_dashboard.services.admin_evaluations.datetime", FrozenStatsDateTime
        ):
            FrozenStatsDateTime.frozen_now = now
            history = await AdminService(test_db_session).get_queue_depth_history()

        assert [point["pending_count"] for point in history] == [10]

    async def test_returns_empty_list_when_no_samples(self, test_db_session) -> None:
        history = await AdminService(test_db_session).get_queue_depth_history()

        assert history == []


class TestGetCommitScanHistory:
    """Tests for AdminService commit scan invalidation stats."""

    async def test_get_commit_scan_history_returns_daily_totals_by_signal(
        self, test_db_session
    ) -> None:
        project = make_project(id=1, name="craft-parts")
        await _seed(test_db_session, project)
        run = CommitScanRun(
            project_id=1,
            scanned_at=datetime.now(tz=UTC),
            commits_scanned=5,
            sha_before="a" * 40,
            sha_after="b" * 40,
            duration_seconds=1.0,
            invalidated_qualified_ref=2,
            invalidated_path=3,
            invalidated_semantic=1,
            invalidated_bare_ref=0,
            invalidated_launchpad=4,
        )
        await _seed(test_db_session, run)

        service = AdminService(test_db_session)
        history = await service.get_commit_scan_history(days=7)

        assert len(history) >= 1
        assert history[0]["qualified_ref"] == 2
        assert history[0]["path"] == 3
        assert history[0]["launchpad"] == 4

    async def test_get_commit_scan_history_defaults_to_45_days(
        self, test_db_session
    ) -> None:
        project = make_project(id=1, name="craft-parts")
        await _seed(test_db_session, project)
        run_40d = CommitScanRun(
            project_id=1,
            scanned_at=datetime.now(tz=UTC) - timedelta(days=40),
            commits_scanned=5,
            sha_before="a" * 40,
            sha_after="b" * 40,
            duration_seconds=1.0,
            invalidated_qualified_ref=1,
            invalidated_path=0,
            invalidated_semantic=0,
            invalidated_bare_ref=0,
            invalidated_launchpad=0,
        )
        run_50d = CommitScanRun(
            project_id=1,
            scanned_at=datetime.now(tz=UTC) - timedelta(days=50),
            commits_scanned=5,
            sha_before="a" * 40,
            sha_after="b" * 40,
            duration_seconds=1.0,
            invalidated_qualified_ref=1,
            invalidated_path=0,
            invalidated_semantic=0,
            invalidated_bare_ref=0,
            invalidated_launchpad=0,
        )
        await _seed(test_db_session, run_40d)
        await _seed(test_db_session, run_50d)

        service = AdminService(test_db_session)
        history = await service.get_commit_scan_history()

        assert len(history) == 1
        assert history[0]["qualified_ref"] == 1

    async def test_get_commit_scan_history_rolling_total_and_threshold_warning(
        self, test_db_session
    ) -> None:
        project = make_project(id=1, name="craft-parts")
        await _seed(test_db_session, project)
        run = CommitScanRun(
            project_id=1,
            scanned_at=datetime.now(tz=UTC),
            commits_scanned=5,
            sha_before="a" * 40,
            sha_after="b" * 40,
            duration_seconds=1.0,
            invalidated_qualified_ref=2,
            invalidated_path=3,
            invalidated_semantic=1,
            invalidated_bare_ref=0,
            invalidated_launchpad=4,
        )
        await _seed(test_db_session, run)

        service = AdminService(test_db_session)
        summary = await service.get_commit_scan_summary(days=7, warn_threshold=5)

        assert summary["rolling_total"] == 10
        assert summary["warn_threshold"] == 5
        assert summary["warn"] is True

    async def test_get_commit_scan_history_dry_run_rows_excluded(
        self, test_db_session
    ) -> None:
        project = make_project(id=1, name="craft-parts")
        await _seed(test_db_session, project)
        await _seed(
            test_db_session,
            CommitScanRun(
                project_id=1,
                scanned_at=datetime.now(tz=UTC),
                commits_scanned=5,
                sha_before="a" * 40,
                sha_after="b" * 40,
                duration_seconds=1.0,
                invalidated_qualified_ref=99,
                invalidated_path=0,
                invalidated_semantic=0,
                invalidated_bare_ref=0,
                invalidated_launchpad=0,
                dry_run=True,
            ),
        )

        service = AdminService(test_db_session)
        history = await service.get_commit_scan_history(days=7)
        summary = await service.get_commit_scan_summary(days=7, warn_threshold=5)

        assert history == []
        assert summary["rolling_total"] == 0
        assert summary["warn"] is False


class TestOutdatedEvaluationCounts:
    """Tests for AdminService.get_outdated_evaluation_counts."""

    async def test_buckets_by_reason(self, test_db_session) -> None:
        """Both seeded issues are open, evaluated, but with a null
        eval_version — they should both land in version_outdated."""
        await _seed_admin_data(test_db_session)

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()

        assert counts == {
            "never_evaluated": 0,
            "version_outdated": 2,
            "content_changed": 0,
        }

    async def test_never_evaluated_issue_is_counted(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)
        project = (
            (
                await test_db_session.execute(
                    select(Project).where(Project.name == "snapcraft")
                )
            )
            .scalars()
            .first()
        )
        test_db_session.add(
            Issue(
                project_id=project.id,
                source="github",
                external_id="99",
                issue_type="issue",
                title="Unevaluated issue",
                body="",
                state="open",
                author="dev",
                author_is_maintainer=False,
                author_is_bot=False,
                labels=[],
                created_at=datetime(2025, 1, 1, tzinfo=UTC),
                updated_at=datetime(2025, 1, 1, tzinfo=UTC),
                closed_at=None,
                url="https://example.com/snapcraft/issues/99",
                metadata_={},
                comments=[],
                last_fetched_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
        )
        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()

        assert counts["never_evaluated"] == 1

    async def test_content_changed_issue_is_counted(self, test_db_session) -> None:
        await _seed_admin_data(test_db_session)
        issue = (
            (await test_db_session.execute(select(Issue).order_by(Issue.id)))
            .scalars()
            .first()
        )
        issue.content_hash = "new-content"
        evaluation = (
            (
                await test_db_session.execute(
                    select(LLMEvaluation).where(LLMEvaluation.issue_id == issue.id)
                )
            )
            .scalars()
            .first()
        )
        evaluation.eval_version = OPEN_ISSUE_EVAL_VERSION
        evaluation.issue_data_hash = "stale-content"
        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()

        assert counts["content_changed"] == 1

    async def test_evidence_generation_drift_counted_in_content_changed(
        self, test_db_session
    ) -> None:
        await _seed_admin_data(test_db_session)
        issue = (
            (await test_db_session.execute(select(Issue).order_by(Issue.id)))
            .scalars()
            .first()
        )
        issue.content_hash = "same-content"
        issue.evidence_generation = 2
        issue.state = "open"
        evaluation = (
            (
                await test_db_session.execute(
                    select(LLMEvaluation).where(LLMEvaluation.issue_id == issue.id)
                )
            )
            .scalars()
            .first()
        )
        evaluation.eval_version = OPEN_ISSUE_EVAL_VERSION
        evaluation.issue_data_hash = "same-content"
        evaluation.evidence_generation = 1
        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()

        assert counts["content_changed"] == 1

    async def test_closed_issues_needing_summarization_are_counted(
        self, test_db_session
    ) -> None:
        await _seed_admin_data(test_db_session)
        project = (
            (
                await test_db_session.execute(
                    select(Project).where(Project.name == "snapcraft")
                )
            )
            .scalars()
            .first()
        )
        # Add closed issue never evaluated
        closed_never_eval = Issue(
            project_id=project.id,
            source="github",
            external_id="100",
            issue_type="issue",
            title="Closed unevaluated issue",
            body="",
            state="closed",
            author="dev",
            author_is_maintainer=False,
            author_is_bot=False,
            labels=[],
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, tzinfo=UTC),
            closed_at=datetime(2025, 1, 2, tzinfo=UTC),
            url="https://example.com/snapcraft/issues/100",
            metadata_={},
            comments=[],
            last_fetched_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
        test_db_session.add(closed_never_eval)
        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()
        assert counts["never_evaluated"] == 1
        assert counts["version_outdated"] == 2

    async def test_closed_issue_with_scoring_eval_counted_in_content_changed_not_version_outdated(
        self, test_db_session
    ) -> None:
        """A closed issue whose latest eval was done while open (eval_type='scoring')
        is counted under content_changed, not version_outdated."""
        await _seed_admin_data(test_db_session)
        evals = (await test_db_session.execute(select(LLMEvaluation))).scalars().all()
        for ev in evals:
            ev.eval_version = OPEN_ISSUE_EVAL_VERSION
            ev.eval_type = "scoring"
            ev.issue_data_hash = "hash"

        issues = (
            (await test_db_session.execute(select(Issue).order_by(Issue.id)))
            .scalars()
            .all()
        )
        for iss in issues:
            iss.content_hash = "hash"

        # Now take one issue and close it, so its state changed
        issue = issues[0]
        issue.state = "closed"
        issue.content_hash = "new-closed-hash"

        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()
        assert counts["version_outdated"] == 0
        assert counts["content_changed"] == 1

    async def test_closed_issue_with_stale_summary_version_counted_in_version_outdated(
        self, test_db_session
    ) -> None:
        """A closed issue with eval_type='summary' but an older eval_version=3
        is counted under version_outdated."""
        await _seed_admin_data(test_db_session)
        evals = (await test_db_session.execute(select(LLMEvaluation))).scalars().all()
        for ev in evals:
            ev.eval_version = OPEN_ISSUE_EVAL_VERSION
            ev.eval_type = "scoring"
            ev.issue_data_hash = "hash"

        issues = (
            (await test_db_session.execute(select(Issue).order_by(Issue.id)))
            .scalars()
            .all()
        )
        for iss in issues:
            iss.content_hash = "hash"

        issue = issues[0]
        issue.state = "closed"
        ev = (
            (
                await test_db_session.execute(
                    select(LLMEvaluation).where(LLMEvaluation.issue_id == issue.id)
                )
            )
            .scalars()
            .first()
        )
        ev.eval_type = "summary"
        ev.eval_version = 3

        await test_db_session.commit()

        counts = await AdminService(test_db_session).get_outdated_evaluation_counts()
        assert counts["version_outdated"] == 1
        assert counts["content_changed"] == 0
