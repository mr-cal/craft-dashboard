"""Tests for the issue repository."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.project import Project
from craft_dashboard.models.views import IssueFilters, IssueQueryResult, IssueView
from craft_dashboard.repositories.issue_repository import (
    _SCORE_SORT_FIELDS,
    _VALID_SORT_FIELDS,
    IssueRepository,
    _apply_author_role_filter,
    _compute_age_days,
)
from sqlalchemy import select
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler

from tests.factories import make_evaluation, make_issue, make_project

if not hasattr(SQLiteTypeCompiler, "visit_JSONB"):
    SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


class FrozenDateTime(datetime):
    """Frozen datetime for deterministic age calculations."""

    frozen_now = datetime(2025, 1, 31, 12, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        """Return a fixed current time."""
        if tz is None:
            return cls.frozen_now.replace(tzinfo=None)
        return cls.frozen_now.astimezone(tz)


FIXED_NOW = FrozenDateTime.frozen_now


async def _query(session, **kwargs):
    result = await IssueRepository(session).search(IssueFilters(**kwargs))
    return result.issues, result.total_count, result.total_pages


async def _add_project(session, **kwargs) -> Project:
    project = make_project(category="app", **kwargs)
    session.add(project)
    await session.flush()
    return project


async def _seed_projects_and_issues(session) -> None:
    snapcraft = await _add_project(session, name="snapcraft")
    charmcraft = await _add_project(session, name="charmcraft", display_order=2)
    session.add_all(
        [
            make_issue(
                project_id=snapcraft.id,
                external_id="1",
                title="Add support for core24 base",
                body="Support `base: core24` in snapcraft projects targeting Ubuntu 24.04.",
                author="sergio-cazzolato",
                author_is_maintainer=True,
                created_at=FIXED_NOW - timedelta(days=10),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/1234",
            ),
            make_issue(
                project_id=snapcraft.id,
                external_id="2",
                title="Snap refresh fails when revision pinned",
                body="Refreshing a snapped app fails when `snap refresh --revision` targets a pinned revision.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=5),
                updated_at=FIXED_NOW - timedelta(days=2),
                url="https://github.com/canonical/snapcraft/issues/2235",
            ),
            make_issue(
                project_id=snapcraft.id,
                external_id="3",
                issue_type="pull_request",
                title="fix: handle empty manifest gracefully",
                body="Avoid a traceback when snap metadata is rendered from an empty manifest during pack.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(hours=12),
                url="https://github.com/canonical/snapcraft/pull/2236",
            ),
            make_issue(
                project_id=charmcraft.id,
                external_id="4",
                title="charmcraft deploy times out on large bundles",
                body="Deploying a large bundle stalls while charmcraft waits for the controller response.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=20),
                updated_at=FIXED_NOW - timedelta(days=3),
                url="https://github.com/canonical/charmcraft/issues/4324",
            ),
        ]
    )
    await session.commit()


async def _seed_author_role_issues(session) -> None:
    project = await _add_project(session, name="snapcraft")
    session.add_all(
        [
            make_issue(
                project_id=project.id,
                external_id="10",
                title="Add support for core24 base",
                body="Support `base: core24` in snapcraft projects targeting Ubuntu 24.04.",
                author="sergio-cazzolato",
                author_is_maintainer=True,
                created_at=FIXED_NOW - timedelta(days=3),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/2234",
            ),
            make_issue(
                project_id=project.id,
                external_id="11",
                title="Snap refresh fails when revision pinned",
                body="Refreshing a snapped app fails when `snap refresh --revision` targets a pinned revision.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=2),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/2235",
            ),
            make_issue(
                project_id=project.id,
                external_id="12",
                title="chore: refresh core24 test dependencies",
                body="Automated dependency refresh for the core24 integration test matrix.",
                author="renovate[bot]",
                author_is_bot=True,
                created_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(hours=12),
                url="https://github.com/canonical/snapcraft/pull/2236",
            ),
        ]
    )
    await session.commit()


async def _seed_author_role_column_issues(session) -> None:
    project = await _add_project(session, name="snapcraft")
    session.add_all(
        [
            make_issue(
                project_id=project.id,
                external_id="13",
                title="Add support for core24 base",
                body="Support `base: core24` in snapcraft projects targeting Ubuntu 24.04.",
                author="sergio-cazzolato",
                author_is_maintainer=True,
                created_at=FIXED_NOW - timedelta(days=3),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/3234",
            ),
            make_issue(
                project_id=project.id,
                external_id="14",
                title="Snap refresh fails when revision pinned",
                body="Refreshing a snapped app fails when `snap refresh --revision` targets a pinned revision.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=2),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/3235",
            ),
            make_issue(
                project_id=project.id,
                external_id="15",
                title="chore: refresh spread dependencies",
                body="Automated dependency refresh for spread and integration jobs.",
                author="renovate[bot]",
                author_is_bot=True,
                created_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(hours=12),
                url="https://github.com/canonical/snapcraft/pull/3236",
            ),
        ]
    )
    await session.commit()


async def _seed_sorted_issues(session) -> None:
    project = await _add_project(session, name="snapcraft")
    session.add_all(
        [
            make_issue(
                project_id=project.id,
                external_id="20",
                title="Snap refresh fails when revision pinned",
                body="Refreshing a snapped app fails when `snap refresh --revision` targets a pinned revision.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(hours=6),
                url="https://github.com/canonical/snapcraft/issues/4234",
            ),
            make_issue(
                project_id=project.id,
                external_id="21",
                title="Add support for core24 base",
                body="Support `base: core24` in snapcraft projects targeting Ubuntu 24.04.",
                author="sergio-cazzolato",
                created_at=FIXED_NOW - timedelta(days=10),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/4235",
            ),
        ]
    )
    await session.commit()


async def _seed_issue_types(session) -> None:
    project = await _add_project(session, name="snapcraft")
    session.add_all(
        [
            make_issue(
                project_id=project.id,
                external_id="30",
                title="Snap refresh fails when revision pinned",
                body="Refreshing a snapped app fails when `snap refresh --revision` targets a pinned revision.",
                author="craft-contributor",
                created_at=FIXED_NOW - timedelta(days=2),
                updated_at=FIXED_NOW - timedelta(days=1),
                url="https://github.com/canonical/snapcraft/issues/5234",
            ),
            make_issue(
                project_id=project.id,
                external_id="31",
                issue_type="pull_request",
                title="fix: handle empty manifest gracefully",
                body="Avoid a traceback when snap metadata is rendered from an empty manifest during pack.",
                author="sergio-cazzolato",
                created_at=FIXED_NOW - timedelta(days=1),
                updated_at=FIXED_NOW - timedelta(hours=18),
                url="https://github.com/canonical/snapcraft/pull/5235",
            ),
        ]
    )
    await session.commit()


class TestComputeAgeDays:
    def test_none_returns_none(self) -> None:
        assert _compute_age_days(None) is None

    def test_today_returns_zero(self) -> None:
        with patch(
            "craft_dashboard.repositories.issue_repository.datetime", FrozenDateTime
        ):
            assert _compute_age_days(FrozenDateTime.frozen_now) == 0

    def test_thirty_days_ago_returns_thirty(self) -> None:
        created_at = FrozenDateTime.frozen_now - timedelta(days=30)

        with patch(
            "craft_dashboard.repositories.issue_repository.datetime", FrozenDateTime
        ):
            assert _compute_age_days(created_at) == 30

    def test_naive_datetime_is_handled(self) -> None:
        created_at = datetime(2025, 1, 1, 12, 0)

        with patch(
            "craft_dashboard.repositories.issue_repository.datetime", FrozenDateTime
        ):
            assert _compute_age_days(created_at) == 30


class _DetailQueryResult:
    def __init__(self, row=None, evaluations=None):
        self._row = row
        self._evaluations = evaluations or []

    def first(self):
        return self._row

    def scalars(self):
        return iter(self._evaluations)


class _DetailRow:
    def __init__(
        self,
        issue,
        *,
        project_name,
        summary,
        suggested_action,
        suggested_action_reason,
        scores,
    ):
        self._issue = issue
        self.project_name = project_name
        self.summary = summary
        self.suggested_action = suggested_action
        self.suggested_action_reason = suggested_action_reason
        self.scores = scores

    def __getitem__(self, index):
        if index == 0:
            return self._issue
        raise IndexError(index)


class TestGetIssueDetail:
    async def test_returns_issue_with_current_evaluation_and_history(self) -> None:
        issue = make_issue(
            project_id=1,
            external_id="321",
            title="Support core24 builds end to end",
            body="Steps to reproduce\n1. Build\n2. Observe failure",
            author="sergio-cazzolato",
            labels=["bug", "core24"],
            created_at=FIXED_NOW - timedelta(days=5),
            updated_at=FIXED_NOW - timedelta(days=1),
            url="https://github.com/canonical/snapcraft/issues/321",
        )
        latest = make_evaluation(
            issue_id=issue.id,
            model_name="gpt-4.1",
            summary="Regression in the core24 build pipeline.",
            suggested_action="needs_review",
            suggested_action_reason="Recent failures need maintainer attention.",
            scores={"actionability": 0.8, "complexity": 0.7},
            evaluated_at=FIXED_NOW - timedelta(hours=1),
            latest=True,
        )
        earlier = make_evaluation(
            issue_id=issue.id,
            model_name="gpt-4o-mini",
            summary="Earlier summary.",
            suggested_action="keep_open",
            suggested_action_reason="Still active.",
            scores={"actionability": 0.7},
            evaluated_at=FIXED_NOW - timedelta(days=1),
            latest=False,
        )
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _DetailQueryResult(
                    _DetailRow(
                        issue,
                        project_name="snapcraft",
                        summary=latest.summary,
                        suggested_action=latest.suggested_action,
                        suggested_action_reason=latest.suggested_action_reason,
                        scores=latest.scores,
                    )
                ),
                _DetailQueryResult(evaluations=[latest, earlier]),
            ]
        )

        detail = await IssueRepository(session).get_issue_detail("snapcraft", "321")

        assert detail is not None
        assert detail["project_name"] == "snapcraft"
        assert detail["title"] == "Support core24 builds end to end"
        assert detail["summary"] == "Regression in the core24 build pipeline."
        assert detail["suggested_action"] == "needs_review"
        assert [entry["model_name"] for entry in detail["evaluation_history"]] == [
            "gpt-4.1",
            "gpt-4o-mini",
        ]

    async def test_returns_none_when_issue_does_not_exist(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_DetailQueryResult())

        detail = await IssueRepository(session).get_issue_detail("snapcraft", "999")

        assert detail is None

    async def test_evaluation_history_query_excludes_claim_bookkeeping_rows(
        self,
    ) -> None:
        """`pending` claim placeholders and `released:*` rows must be
        excluded at the query level so they can never appear in the
        evaluation history or be picked as evaluation_history[0] (the
        "current evaluation") even when they're the most recent row.
        """
        issue = make_issue(
            id=1,
            project_id=1,
            external_id="6413",
            title="Flaky build",
        )
        session = AsyncMock()
        session.execute = AsyncMock(
            side_effect=[
                _DetailQueryResult(
                    _DetailRow(
                        issue,
                        project_name="snapcraft",
                        summary=None,
                        suggested_action=None,
                        suggested_action_reason=None,
                        scores=None,
                    )
                ),
                _DetailQueryResult(evaluations=[]),
            ]
        )

        await IssueRepository(session).get_issue_detail("snapcraft", "6413")

        history_query = session.execute.call_args_list[1].args[0]
        compiled = str(history_query.compile(compile_kwargs={"literal_binds": True}))
        assert "'pending'" in compiled
        assert "'released:%'" in compiled


class TestGetIssueActivityHistory:
    async def test_returns_history_newest_first_for_the_given_issue(
        self, test_db_session
    ) -> None:
        project = await _add_project(test_db_session, name="snapcraft")
        other_project = await _add_project(test_db_session, name="charmcraft")
        test_db_session.add_all(
            [
                IssueActivity(
                    project_id=project.id,
                    issue_number=321,
                    change_type="opened",
                    title="Oldest change",
                    occurred_at=FIXED_NOW - timedelta(days=5),
                ),
                IssueActivity(
                    project_id=project.id,
                    issue_number=321,
                    change_type="updated",
                    title="Newest change",
                    occurred_at=FIXED_NOW - timedelta(hours=1),
                ),
                # Different issue number in the same project: must be excluded.
                IssueActivity(
                    project_id=project.id,
                    issue_number=999,
                    change_type="updated",
                    title="Unrelated issue",
                    occurred_at=FIXED_NOW - timedelta(hours=2),
                ),
                # Same issue number in a different project: must be excluded.
                IssueActivity(
                    project_id=other_project.id,
                    issue_number=321,
                    change_type="updated",
                    title="Same number, other project",
                    occurred_at=FIXED_NOW - timedelta(hours=3),
                ),
            ]
        )
        await test_db_session.flush()

        history = await IssueRepository(test_db_session).get_issue_activity_history(
            "snapcraft", "321"
        )

        assert [entry["change_type"] for entry in history] == ["updated", "opened"]
        assert [entry["title"] for entry in history] == [
            "Newest change",
            "Oldest change",
        ]

    async def test_returns_empty_list_when_no_history_exists(
        self, test_db_session
    ) -> None:
        await _add_project(test_db_session, name="snapcraft")

        history = await IssueRepository(test_db_session).get_issue_activity_history(
            "snapcraft", "1"
        )

        assert history == []

    async def test_returns_empty_list_for_non_numeric_issue_number(
        self, test_db_session
    ) -> None:
        await _add_project(test_db_session, name="snapcraft")

        history = await IssueRepository(test_db_session).get_issue_activity_history(
            "snapcraft", "not-a-number"
        )

        assert history == []


class TestQueryIssuesFilters:
    async def test_returns_issue_query_result_with_issue_views(
        self, test_db_session
    ) -> None:
        await _seed_projects_and_issues(test_db_session)

        result = await IssueRepository(test_db_session).search(
            IssueFilters(sort_by="title")
        )

        assert isinstance(result, IssueQueryResult)
        assert result.total_count == 4
        assert result.total_pages == 1
        assert result.page == 1
        assert isinstance(result.issues[0], IssueView)

    async def test_no_filter_returns_all_open_issues(self, test_db_session) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, _, total_pages = await _query(test_db_session, sort_by="title")

        assert len(issues) == 4
        assert total_pages == 1

    async def test_search_returns_closed_at_for_merged_pr(
        self, test_db_session
    ) -> None:
        """IssueView.closed_at carries the merge/close time from the DB row."""
        project = await _add_project(test_db_session, name="snapcraft")
        merged_at = FIXED_NOW - timedelta(days=2)
        test_db_session.add(
            make_issue(
                project_id=project.id,
                external_id="9",
                issue_type="pull_request",
                title="fix: sort libraries alphabetically",
                state="merged",
                closed_at=merged_at,
                url="https://github.com/canonical/snapcraft/pull/9",
            )
        )
        await test_db_session.commit()

        issues, *_ = await _query(
            test_db_session, project="snapcraft", state="merged", sort_by="title"
        )

        assert len(issues) == 1
        # SQLite drops tzinfo on round-trip; production PostgreSQL keeps it.
        assert issues[0].closed_at == merged_at.replace(tzinfo=None)

    async def test_search_returns_none_closed_at_for_open_issues(
        self, test_db_session
    ) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="title")

        assert all(issue.closed_at is None for issue in issues)

    async def test_project_filter_returns_matching_project(
        self, test_db_session
    ) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, project="snapcraft", sort_by="title")

        assert len(issues) == 3
        assert {issue.project_name for issue in issues} == {"snapcraft"}

    async def test_multiple_projects_filter_returns_all_matches(
        self, test_db_session
    ) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session, project="snapcraft,charmcraft", sort_by="title"
        )

        assert len(issues) == 4

    async def test_source_filter_returns_github_issues(self, test_db_session) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, source="github", sort_by="title")

        assert len(issues) == 4
        assert {issue.source for issue in issues} == {"github"}

    async def test_pagination_returns_single_page_of_results(
        self, test_db_session
    ) -> None:
        await _seed_projects_and_issues(test_db_session)

        issues, _, total_pages = await _query(test_db_session, page=1, sort_by="title")

        assert len(issues) == 4
        assert total_pages == 1


class TestQueryIssuesAuthorRole:
    async def test_maintainer_filter_returns_only_maintainer(
        self, test_db_session
    ) -> None:
        await _seed_author_role_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session, author_role="maintainer", sort_by="title"
        )

        assert len(issues) == 1
        assert [issue.author for issue in issues] == ["sergio-cazzolato"]

    async def test_contributor_filter_returns_only_contributor(
        self, test_db_session
    ) -> None:
        await _seed_author_role_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session, author_role="contributor", sort_by="title"
        )

        assert len(issues) == 1
        assert [issue.author for issue in issues] == ["craft-contributor"]

    async def test_bot_filter_returns_only_bot(self, test_db_session) -> None:
        await _seed_author_role_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session,
            author_role="bot",
            sort_by="title",
        )

        assert len(issues) == 1
        assert [issue.author for issue in issues] == ["renovate[bot]"]

    async def test_multiple_author_roles_return_combined_matches(
        self, test_db_session
    ) -> None:
        await _seed_author_role_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session,
            author_role="maintainer,contributor",
            sort_by="title",
        )

        assert len(issues) == 2
        assert {issue.author for issue in issues} == {
            "sergio-cazzolato",
            "craft-contributor",
        }


class TestQueryIssuesAuthorRoleColumn:
    async def test_bot_filter_matches_author_is_bot_without_suffix(
        self, test_db_session
    ) -> None:
        await _seed_author_role_column_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session,
            author_role="bot",
            sort_by="title",
        )

        assert [issue.author for issue in issues] == ["renovate[bot]"]

    async def test_bot_filter_excludes_non_bot_maintainer(
        self, test_db_session
    ) -> None:
        await _seed_author_role_column_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session,
            author_role="bot",
            sort_by="title",
        )

        assert "sergio-cazzolato" not in {issue.author for issue in issues}

    async def test_contributor_filter_matches_non_bot_contributor(
        self, test_db_session
    ) -> None:
        await _seed_author_role_column_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session,
            author_role="contributor",
            sort_by="title",
        )

        assert [issue.author for issue in issues] == ["craft-contributor"]


class TestApplyAuthorRoleFilter:
    async def test_combines_maintainer_and_bot_filters_using_columns(
        self, test_db_session
    ) -> None:
        await _seed_author_role_column_issues(test_db_session)

        query = _apply_author_role_filter(
            select(Issue.author),
            "maintainer,bot",
        ).order_by(Issue.author)

        authors = list((await test_db_session.execute(query)).scalars())

        assert authors == ["renovate[bot]", "sergio-cazzolato"]

    async def test_empty_author_role_leaves_query_unfiltered(
        self, test_db_session
    ) -> None:
        await _seed_author_role_column_issues(test_db_session)

        query = _apply_author_role_filter(select(Issue.author), "").order_by(
            Issue.author
        )

        authors = list((await test_db_session.execute(query)).scalars())

        assert authors == ["craft-contributor", "renovate[bot]", "sergio-cazzolato"]


class TestQueryIssuesSearch:
    async def test_search_by_title(self, test_db_session) -> None:
        """Search filter matches issues by title."""
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, search="core24", sort_by="title")

        assert len(issues) == 1
        assert issues[0]["title"] == "Add support for core24 base"

    async def test_search_by_external_id(self, test_db_session) -> None:
        """Search filter matches issues by external_id."""
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, search="4", sort_by="title")

        # external_id "4" matches charmcraft issue
        assert any(i["external_id"] == "4" for i in issues)

    async def test_search_no_match(self, test_db_session) -> None:
        """Search filter with no matching term returns empty."""
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(
            test_db_session, search="nonexistent-xyz", sort_by="title"
        )

        assert len(issues) == 0

    async def test_search_by_project_name(self, test_db_session) -> None:
        """Search filter matches issues by project name."""
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, search="charmcraft", sort_by="title")

        assert len(issues) > 0
        assert all(i["project_name"] == "charmcraft" for i in issues)

    async def test_search_does_not_match_body(self, test_db_session) -> None:
        """Literal search is narrow: title/project/number only, not body.

        Body-content relevance is handled by semantic search instead, so
        ILIKE matching against long free text doesn't bury exact
        title/number/project matches under noisy hits.
        """
        await _seed_projects_and_issues(test_db_session)

        # "traceback" only appears in the body of the "empty manifest" issue,
        # not in its title, project name, or issue number.
        issues, *_ = await _query(test_db_session, search="traceback", sort_by="title")

        assert len(issues) == 0


class TestQueryIssuesPerPage:
    async def test_items_per_page_limits_results(self, test_db_session) -> None:
        """items_per_page parameter limits the number of returned issues."""
        await _seed_projects_and_issues(test_db_session)

        issues, _, total_pages = await _query(
            test_db_session, items_per_page=2, sort_by="title"
        )

        assert len(issues) == 2
        assert total_pages == 2

    async def test_items_per_page_pagination(self, test_db_session) -> None:
        """Page 2 with items_per_page=2 returns remaining issues."""
        await _seed_projects_and_issues(test_db_session)

        issues, _, total_pages = await _query(
            test_db_session, items_per_page=2, page=2, sort_by="title"
        )

        assert len(issues) == 2
        assert total_pages == 2


class TestQueryIssuesSortValidation:
    async def test_invalid_sort_field_defaults_to_impact(self, test_db_session) -> None:
        """An invalid sort field falls back to impact sort."""
        await _seed_projects_and_issues(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="invalid_field")

        assert len(issues) == 4


class TestQueryIssuesSort:
    async def test_title_sort_returns_alphabetical_order(self, test_db_session) -> None:
        await _seed_sorted_issues(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="title")

        assert [issue.title for issue in issues] == [
            "Add support for core24 base",
            "Snap refresh fails when revision pinned",
        ]

    async def test_reverse_title_sort_returns_reverse_alphabetical_order(
        self, test_db_session
    ) -> None:
        await _seed_sorted_issues(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="-title")

        assert [issue.title for issue in issues] == [
            "Snap refresh fails when revision pinned",
            "Add support for core24 base",
        ]

    async def test_age_sort_returns_oldest_first(self, test_db_session) -> None:
        await _seed_sorted_issues(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="age")

        assert [issue.title for issue in issues] == [
            "Add support for core24 base",
            "Snap refresh fails when revision pinned",
        ]


class TestQueryIssuesIssueType:
    async def test_issue_type_issue_filters_to_issues(self, test_db_session) -> None:
        await _seed_issue_types(test_db_session)

        issues, *_ = await _query(test_db_session, issue_type="issue", sort_by="title")

        assert len(issues) == 1
        assert [issue.issue_type for issue in issues] == ["issue"]

    async def test_issue_type_pull_request_filters_to_prs(
        self, test_db_session
    ) -> None:
        await _seed_issue_types(test_db_session)

        issues, *_ = await _query(
            test_db_session, issue_type="pull_request", sort_by="title"
        )

        assert len(issues) == 1
        assert [issue.issue_type for issue in issues] == ["pull_request"]


async def _seed_issues_with_scores(session) -> None:
    """Seed issues with LLM evaluation scores for testing."""
    project = await _add_project(session, name="snapcraft")

    issue_stale = make_issue(
        project_id=project.id,
        external_id="100",
        title="snapcraft pack fails with LXD backend on Ubuntu 24.04",
        body="When running `snapcraft pack` with the LXD backend, the build fails during prime with a mount namespace error.",
        author="craft-contributor",
        created_at=FIXED_NOW - timedelta(days=30),
        updated_at=FIXED_NOW - timedelta(days=30),
        url="https://github.com/canonical/snapcraft/issues/6100",
    )
    session.add(issue_stale)
    await session.flush()
    session.add(
        make_evaluation(
            issue_id=issue_stale.id,
            summary="Stale LXD regression report without recent maintainer follow-up",
            suggested_action="close",
            suggested_action_reason="No activity since the Ubuntu 24.04 migration",
            scores={
                "actionability": 0.1,
                "complexity": 0.3,
                "impact": 0.8,
                "quick_win": 56,
                "confidence": 70.0,
            },
        )
    )

    issue_ready = make_issue(
        project_id=project.id,
        external_id="101",
        title="Add support for core24 base",
        body="Please add support for `base: core24` so new snaps can target Ubuntu 24.04.",
        author="sergio-cazzolato",
        created_at=FIXED_NOW - timedelta(days=1),
        updated_at=FIXED_NOW - timedelta(hours=1),
        url="https://github.com/canonical/snapcraft/issues/6101",
    )
    session.add(issue_ready)
    await session.flush()
    session.add(
        make_evaluation(
            issue_id=issue_ready.id,
            summary="Clear enhancement request with maintainers aligned on core24 support",
            suggested_action="work",
            suggested_action_reason="Implementation scope is clear and unblocked",
            scores={
                "actionability": 0.95,
                "complexity": 0.2,
                "impact": 0.9,
                "quick_win": 72,
                "confidence": 85.0,
            },
        )
    )

    issue_complex = make_issue(
        project_id=project.id,
        external_id="102",
        title="Refactor manifest parsing for multi-arch builds",
        body="Rework manifest parsing so multi-architecture builds share a consistent metadata pipeline.",
        author="jdoe-canonical",
        created_at=FIXED_NOW - timedelta(days=5),
        updated_at=FIXED_NOW - timedelta(days=2),
        url="https://github.com/canonical/snapcraft/issues/6102",
    )
    session.add(issue_complex)
    await session.flush()
    session.add(
        make_evaluation(
            issue_id=issue_complex.id,
            summary="Large refactor touching manifest parsing and multi-arch build logic",
            suggested_action="investigate",
            suggested_action_reason="Touches multiple build stages and architecture-specific paths",
            scores={
                "actionability": 0.4,
                "complexity": 0.95,
                "impact": 0.4,
                "quick_win": 2,
                "confidence": 60.0,
            },
        )
    )

    session.add(
        make_issue(
            project_id=project.id,
            external_id="103",
            title="charmcraft deploy times out on large bundles",
            body="Deploying a large bundle stalls while charmcraft waits for the controller response.",
            author="craft-contributor",
            created_at=FIXED_NOW - timedelta(days=3),
            updated_at=FIXED_NOW - timedelta(days=1),
            url="https://github.com/canonical/charmcraft/issues/6103",
        )
    )

    await session.commit()


class TestQueryIssuesLLMScores:
    """Test that _query_issues properly returns all LLM score fields."""

    def test_impact_and_quick_win_are_sortable_score_fields(self) -> None:
        assert "impact" in _SCORE_SORT_FIELDS
        assert "quick_win" in _SCORE_SORT_FIELDS
        assert "impact" in _VALID_SORT_FIELDS
        assert "quick_win" in _VALID_SORT_FIELDS

    async def test_query_returns_all_score_fields(self, test_db_session) -> None:
        """_query_issues should return all LLM score fields for issues."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="impact")

        # Find the issue with scores
        scored_issue = next(
            (issue for issue in issues if issue.external_id == "100"), None
        )
        assert scored_issue is not None

        # Verify all score fields are present
        assert "actionability" in scored_issue
        assert "complexity" in scored_issue
        assert "impact" in scored_issue
        assert "quick_win" in scored_issue
        assert "confidence" in scored_issue
        assert "suggested_action" in scored_issue
        assert "suggested_action_reason" in scored_issue

        # Verify score values
        assert scored_issue.actionability == 0.1
        assert scored_issue.complexity == 0.3
        assert scored_issue.impact == 0.8
        assert scored_issue.quick_win == 56
        assert scored_issue.get("impact") == 0.8
        assert scored_issue.confidence == 70.0
        assert scored_issue.suggested_action == "close"
        assert (
            scored_issue.suggested_action_reason
            == "No activity since the Ubuntu 24.04 migration"
        )

    async def test_query_handles_missing_scores(self, test_db_session) -> None:
        """_query_issues should handle issues without LLM evaluations."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="title")

        # Find the issue without scores
        unscored_issue = next(
            (issue for issue in issues if issue.external_id == "103"), None
        )
        assert unscored_issue is not None

        # Verify score fields are None
        assert unscored_issue.actionability is None
        assert unscored_issue.complexity is None
        assert unscored_issue.impact is None
        assert unscored_issue.quick_win is None
        assert unscored_issue.confidence is None
        assert unscored_issue.suggested_action is None
        assert unscored_issue.suggested_action_reason is None

    async def test_sort_by_actionability_score(self, test_db_session) -> None:
        """Sort by actionability should order by actionability score descending."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="actionability")

        # First issue should be the one with highest actionability
        assert issues[0]["external_id"] == "101"
        assert issues[0]["actionability"] == 0.95

    async def test_sort_by_complexity_score(self, test_db_session) -> None:
        """Sort by complexity should order by complexity score descending."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="complexity")

        # First issue should be the one with highest complexity
        assert issues[0]["external_id"] == "102"
        assert issues[0]["complexity"] == 0.95

    async def test_sort_by_confidence_score(self, test_db_session) -> None:
        """Sort by confidence should order by confidence score descending."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="confidence")

        # First issue should be the one with highest confidence
        assert issues[0]["external_id"] == "101"
        assert issues[0]["confidence"] == 85.0

    async def test_sort_by_impact_score(self, test_db_session) -> None:
        """Sort by impact should order by impact score descending."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="impact")

        assert issues[0]["external_id"] == "101"
        assert issues[0]["impact"] == 0.9

    async def test_sort_by_quick_win_score(self, test_db_session) -> None:
        """Sort by quick_win should order by quick_win score descending."""
        await _seed_issues_with_scores(test_db_session)

        issues, *_ = await _query(test_db_session, sort_by="quick_win")

        assert issues[0]["external_id"] == "101"
        assert issues[0]["quick_win"] == 72


class TestLLMStatusFilter:
    """Tests for the llm_status filter parameter."""

    async def test_no_llm_filter_returns_unevaluated_issues(
        self, test_db_session
    ) -> None:
        """llm_status=no_llm should return only issues without LLM evaluations."""
        await _seed_projects_and_issues(test_db_session)
        await test_db_session.commit()

        # All seeded issues have no LLM evaluations
        issues, *_ = await _query(test_db_session, llm_status="no_llm")
        assert len(issues) > 0

        # Now add an evaluation for one issue
        issue_result = await test_db_session.execute(
            select(Issue).where(Issue.external_id == "1")
        )
        issue = issue_result.scalar_one()
        test_db_session.add(
            make_evaluation(
                issue_id=issue.id,
                model_name="test",
                summary="A summary",
                suggested_action="keep_open",
                suggested_action_reason="reason",
                scores={"actionability": 0.5},
            )
        )
        await test_db_session.commit()

        issues_after, *_ = await _query(test_db_session, llm_status="no_llm")
        ids = [i["external_id"] for i in issues_after]
        assert "1" not in ids

    async def test_partial_llm_filter_returns_incomplete_evaluations(
        self, test_db_session
    ) -> None:
        """llm_status=partial_llm should return issues with incomplete LLM data."""
        await _seed_projects_and_issues(test_db_session)
        await test_db_session.commit()

        issue_result = await test_db_session.execute(
            select(Issue).where(Issue.external_id == "1")
        )
        issue = issue_result.scalar_one()
        # Add evaluation with missing summary
        test_db_session.add(
            make_evaluation(
                issue_id=issue.id,
                model_name="test",
                summary="",
                suggested_action="keep_open",
                suggested_action_reason="reason",
                scores={"actionability": 0.5},
            )
        )
        await test_db_session.commit()

        issues, *_ = await _query(test_db_session, llm_status="partial_llm")
        ids = [i["external_id"] for i in issues]
        assert "1" in ids

    async def test_empty_llm_status_returns_all(self, test_db_session) -> None:
        """Empty llm_status should not filter anything."""
        await _seed_projects_and_issues(test_db_session)
        await test_db_session.commit()

        all_issues, *_ = await _query(test_db_session, llm_status="")
        no_filter, *_ = await _query(test_db_session)
        assert len(all_issues) == len(no_filter)


class TestFindSimilarIssues:
    """Tests for IssueRepository.find_similar_issues."""

    async def test_find_similar_issues_returns_empty_when_no_embedding(
        self, test_db_session
    ) -> None:
        """Returns [] if the current issue has no embedding (always in SQLite tests)."""
        project = make_project()
        test_db_session.add(project)
        await test_db_session.flush()

        issue = make_issue(project_id=project.id, external_id="10")
        test_db_session.add(issue)
        await test_db_session.flush()

        test_db_session.add(make_evaluation(issue_id=issue.id, latest=True))
        await test_db_session.flush()

        repo = IssueRepository(test_db_session)
        result = await repo.find_similar_issues(issue_id=issue.id)
        assert result == []

    async def test_find_similar_issues_returns_empty_for_unknown_issue(
        self, test_db_session
    ) -> None:
        """Returns [] if the issue has no evaluation row."""
        repo = IssueRepository(test_db_session)
        result = await repo.find_similar_issues(issue_id=99999)
        assert result == []


class TestFindRelatedBySummaryEmbedding:
    """Tests for IssueRepository.find_related_by_summary_embedding."""

    async def test_passes_expected_sql_and_params(self) -> None:
        row = type(
            "Row",
            (),
            {
                "id": 2,
                "external_id": "20",
                "title": "Similar issue",
                "url": "https://example.com/20",
                "state": "open",
                "project_name": "snapcraft",
                "summary": "Similar summary",
                "distance": 0.09,
            },
        )()
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter([row]))

        result = await IssueRepository(session).find_related_by_summary_embedding(
            query_embedding=[0.1] * 3,
            exclude_issue_id=1,
            top_n=5,
            similarity_threshold=0.8,
        )

        sql, params = session.execute.await_args.args
        assert "e.summary_embedding <=> CAST(:embedding AS vector)" in sql.text
        # exclude_id must be explicitly cast so asyncpg can determine its type;
        # without the cast, asyncpg raises AmbiguousParameterError because the
        # parameter only ever appears in an "IS NULL" comparison and a
        # not-equals comparison, neither of which pins a concrete type.
        assert "CAST(:exclude_id AS INTEGER) IS NULL" in sql.text
        assert "e.issue_id != CAST(:exclude_id AS INTEGER)" in sql.text
        assert params == {
            "embedding": str([0.1] * 3),
            "exclude_id": 1,
            "distance_threshold": 0.19999999999999996,
            "limit": 5,
        }
        assert result == [
            {
                "id": 2,
                "external_id": "20",
                "title": "Similar issue",
                "url": "https://example.com/20",
                "state": "open",
                "project_name": "snapcraft",
                "summary": "Similar summary",
                "similarity": 0.91,
            }
        ]

    async def test_adds_filtered_issues_exclusion_clauses(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter([]))

        await IssueRepository(
            session, filtered_issues={"snapcraft": ["4472"], "rockcraft": ["42"]}
        ).find_related_by_summary_embedding(query_embedding=[0.1] * 3)

        (sql, _params) = session.execute.await_args.args
        assert "NOT (" in sql.text
        assert "p.name = :filtered_project_0" in sql.text
        assert "i.external_id IN :filtered_ids_0" in sql.text
        assert "p.name = :filtered_project_1" in sql.text
        assert "i.external_id IN :filtered_ids_1" in sql.text


class _SemanticSearchRow:
    def __init__(self, **kwargs) -> None:
        self.issue = _FakeIssue(
            **{
                k: v
                for k, v in kwargs.items()
                if k not in ("distance", "has_related_links")
            }
        )
        self.project_name = kwargs["project_name"]
        self.summary = kwargs["summary"]
        self.suggested_action = kwargs["suggested_action"]
        self.suggested_action_reason = kwargs["suggested_action_reason"]
        self.scores = kwargs["scores"]
        self.distance = kwargs["distance"]
        self.has_related_links = kwargs.get("has_related_links", False)

    def __getitem__(self, index: int):
        assert index == 0
        return self.issue


class _FakeIssue:
    def __init__(self, **kwargs) -> None:
        # closed_at is read by semantic_search()'s IssueView construction;
        # rows that don't care about it behave like open items.
        self.closed_at = kwargs.pop("closed_at", None)
        self.__dict__.update(kwargs)


class TestSemanticSearch:
    """Tests for IssueRepository.semantic_search."""

    async def test_returns_issue_views_ordered_by_similarity(self) -> None:
        rows = [
            _SemanticSearchRow(
                id=1,
                source="github",
                external_id="10",
                title="Fix YAML parser crash",
                author="alice",
                issue_type="issue",
                state="open",
                url="https://example.com/10",
                labels=["bug"],
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
                author_is_maintainer=True,
                author_is_bot=False,
                project_name="snapcraft",
                summary="Parser crashes on malformed input.",
                suggested_action="needs_triage",
                suggested_action_reason="Needs investigation.",
                scores={"actionability": 5},
                distance=0.1,
                has_related_links=True,
            ),
            _SemanticSearchRow(
                id=2,
                source="github",
                external_id="20",
                title="Improve error handling",
                author="bob",
                issue_type="issue",
                state="open",
                url="https://example.com/20",
                labels=[],
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
                author_is_maintainer=False,
                author_is_bot=False,
                project_name="charmcraft",
                summary=None,
                suggested_action=None,
                suggested_action_reason=None,
                scores=None,
                distance=0.3,
            ),
        ]
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter(rows))

        result = await IssueRepository(session).semantic_search(
            query_embedding=[0.1] * 1024,
            filters=IssueFilters(),
        )

        assert [issue.id for issue in result] == [1, 2]
        assert result[0].title == "Fix YAML parser crash"
        assert result[0].actionability == 5
        assert result[0].has_related_links is True
        assert result[1].summary is None
        assert result[1].scores == {}
        assert result[1].has_related_links is False

    async def test_passes_exclude_ids_and_thresholds_to_query(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter([]))

        await IssueRepository(session).semantic_search(
            query_embedding=[0.1] * 1024,
            filters=IssueFilters(),
            exclude_issue_ids={1, 2},
            limit=5,
            similarity_threshold=0.8,
        )

        (query,) = session.execute.await_args.args
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "issues.id NOT IN (1, 2)" in compiled or (
            "issues.id NOT IN (2, 1)" in compiled
        )
        assert "LIMIT 5" in compiled
        # similarity_threshold=0.8 -> distance_threshold=0.2 (float rounding)
        assert "0.19999999" in compiled or "0.2" in compiled

    async def test_respects_active_filters(self, test_db_session) -> None:
        """Semantic search must not return issues excluded by active filters.

        e.g. filtering state=open should never surface a closed issue, even
        if its embedding is within the similarity threshold.
        """
        await _seed_projects_and_issues(test_db_session)

        rows = [
            _SemanticSearchRow(
                id=999,
                source="github",
                external_id="999",
                title="Closed issue that would otherwise match",
                author="alice",
                issue_type="issue",
                state="closed",
                url="https://example.com/999",
                labels=[],
                created_at=FIXED_NOW,
                updated_at=FIXED_NOW,
                author_is_maintainer=True,
                author_is_bot=False,
                project_name="snapcraft",
                summary=None,
                suggested_action=None,
                suggested_action_reason=None,
                scores=None,
                distance=0.1,
            ),
        ]
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter(rows))

        await IssueRepository(session).semantic_search(
            query_embedding=[0.1] * 1024,
            filters=IssueFilters(state="open"),
        )

        (query,) = session.execute.await_args.args
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "issues.state = 'open'" in compiled


class TestSemanticSearchExcludesLiteralMatches:
    """semantic_search negates the literal match when a query is active.

    That keeps the semantic tier to issues the literal search did not already
    return, so the merged [literal ++ semantic] list can be paginated as one
    sequence with no issue appearing on two pages.
    """

    async def test_literal_condition_is_negated_when_search_is_set(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter([]))

        await IssueRepository(session).semantic_search(
            query_embedding=[0.1] * 1024,
            filters=IssueFilters(search="core24", state="open"),
        )

        (query,) = session.execute.await_args.args
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        # The search token appears, under a negation (NOT (...)) rather than
        # applied as a positive filter.
        assert "core24" in compiled
        assert "not (" in compiled.lower()

    async def test_no_literal_condition_without_a_search(self) -> None:
        session = AsyncMock()
        session.execute = AsyncMock(return_value=iter([]))

        await IssueRepository(session).semantic_search(
            query_embedding=[0.1] * 1024,
            filters=IssueFilters(state="open"),
        )

        (query,) = session.execute.await_args.args
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        # No query means no negated literal-match clause.
        assert "not (" not in compiled.lower()


class TestSearchSortTiebreaker:
    """Every issue sort ends with the primary-key tiebreaker.

    OFFSET/LIMIT pagination over tied rows — e.g. the whole unevaluated
    cohort that coalesces to score 0 — is only stable if the ORDER BY has a
    unique final term. Without one, Postgres may order ties differently per
    query, duplicating rows across pages or skipping them. SQLite resolves
    ties in id order, so the invariant is checked structurally on the
    compiled ORDER BY rather than behaviorally.
    """

    @pytest.mark.parametrize(
        "sort_by",
        ["impact", "-impact", "age", "-age", "updated", "title", "author", "number"],
    )
    async def test_order_by_ends_with_primary_key_tiebreaker(self, sort_by) -> None:
        session = AsyncMock()
        session.scalar = AsyncMock(return_value=0)  # the count query
        session.execute = AsyncMock(return_value=iter([]))  # main query -> no rows
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        session.bind = bind

        await IssueRepository(session).search(
            IssueFilters(sort_by=sort_by, items_per_page=10)
        )

        (query,) = session.execute.await_args.args
        compiled = str(query.compile())
        order_by = compiled.split("ORDER BY", 1)[1]
        order_by = order_by.split("LIMIT")[0].split("OFFSET")[0]
        last_term = order_by.strip().split(",")[-1].strip()
        assert last_term.startswith("issues.id"), (
            f"sort {sort_by!r} has no primary-key tiebreaker: {order_by!r}"
        )
