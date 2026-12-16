"""Tests for scripts/repair_github_states.py."""

import importlib.util
import pathlib
from datetime import UTC, datetime

import pytest
from craft_dashboard.models.base import Base
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.project import Project
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

MODULE_PATH = (
    pathlib.Path(__file__).resolve().parents[3] / "scripts" / "repair_github_states.py"
)
SPEC = importlib.util.spec_from_file_location("repair_github_states", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
repair = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(repair)

_MERGED_AT = datetime(2026, 9, 28, 16, 41, 22, tzinfo=UTC)
_UPDATED_AT = datetime(2026, 9, 24, 6, 47, 12, tzinfo=UTC)


def _make_issue(
    *,
    external_id: str = "1",
    state: str = "open",
    issue_type: str = "pull_request",
    updated_at: datetime | None = _UPDATED_AT,
    closed_at: datetime | None = None,
    metadata_: dict | None = None,
    title: str = "fix: something",
) -> Issue:
    return Issue(
        project_id=1,
        source="github",
        external_id=external_id,
        issue_type=issue_type,
        title=title,
        body="Body",
        state=state,
        author="someone",
        labels=[],
        comments=[],
        metadata_=metadata_ or {},
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        updated_at=updated_at,
        closed_at=closed_at,
        last_fetched_at=datetime(2026, 9, 1, tzinfo=UTC),
    )


class TestPlanOpenItem:
    """plan_open_item verdicts for stored-open items."""

    def test_unresolvable_closes_at_last_known_activity(self) -> None:
        issue = _make_issue(external_id="6612")

        plan = repair.plan_open_item(issue, None)

        assert plan is not None
        assert plan.action == "close_not_found"
        assert plan.new_state == "closed"
        assert plan.change_type == "closed"
        assert plan.closed_at == _UPDATED_AT

    def test_still_open_is_left_alone(self) -> None:
        issue = _make_issue()

        assert repair.plan_open_item(issue, {"state": "open"}) is None

    def test_merged_transition_uses_merged_at(self) -> None:
        issue = _make_issue(external_id="2814")

        plan = repair.plan_open_item(
            issue,
            {"state": "merged", "closed_at": _MERGED_AT, "merged_at": _MERGED_AT},
        )

        assert plan is not None
        assert plan.action == "transition"
        assert plan.new_state == "merged"
        assert plan.change_type == "merged"
        assert plan.closed_at == _MERGED_AT

    def test_merged_with_nulled_merged_at_falls_back_to_closed_at(self) -> None:
        issue = _make_issue(external_id="2814")

        plan = repair.plan_open_item(
            issue,
            {"state": "merged", "closed_at": _MERGED_AT, "merged_at": None},
        )

        assert plan is not None
        assert plan.new_state == "merged"
        assert plan.closed_at == _MERGED_AT

    def test_closed_unmerged_transition(self) -> None:
        issue = _make_issue(issue_type="issue")

        plan = repair.plan_open_item(
            issue,
            {"state": "closed", "closed_at": _MERGED_AT, "merged_at": None},
        )

        assert plan is not None
        assert plan.new_state == "closed"
        assert plan.change_type == "closed"


class TestPlanClosedPr:
    """plan_closed_pr verdicts for stored-closed PRs."""

    def test_merged_verdict_flips_and_keeps_closed_at(self) -> None:
        issue = _make_issue(external_id="2814", state="closed", closed_at=_MERGED_AT)

        plan = repair.plan_closed_pr(
            issue,
            {"state": "merged", "closed_at": _MERGED_AT, "merged_at": _MERGED_AT},
        )

        assert plan is not None
        assert plan.action == "mark_merged"
        assert plan.new_state == "merged"
        assert plan.change_type == "merged"
        assert plan.closed_at == _MERGED_AT

    def test_closed_verdict_is_left_alone(self) -> None:
        issue = _make_issue(state="closed")

        assert (
            repair.plan_closed_pr(
                issue, {"state": "closed", "closed_at": _MERGED_AT, "merged_at": None}
            )
            is None
        )

    def test_unresolvable_is_left_alone(self) -> None:
        issue = _make_issue(state="closed")

        assert repair.plan_closed_pr(issue, None) is None


@pytest.fixture
def sync_session():
    """A synchronous in-memory SQLite session with just the tables under test."""
    engine = create_engine("sqlite://", echo=False)
    Base.metadata.create_all(
        engine, tables=[Project.__table__, Issue.__table__, IssueActivity.__table__]
    )
    factory = sessionmaker(engine)
    with factory() as session:
        yield session
    engine.dispose()


def _seed(session, *, issues: list[Issue]) -> Project:
    project = Project(
        name="charmcraft", category="app", github_org="canonical", display_order=1
    )
    session.add(project)
    session.flush()
    for issue in issues:
        issue.project_id = project.id
        session.add(issue)
    session.flush()
    return project


class TestApplyPlan:
    """apply_plan writes the row flip and an activity entry."""

    def test_flips_row_and_stages_activity(self, sync_session) -> None:
        issue = _make_issue(
            external_id="2814",
            state="closed",
            closed_at=_MERGED_AT,
            metadata_={"reconcile_not_found_count": 2, "review_status": "approved"},
        )
        project = _seed(sync_session, issues=[issue])

        plan = repair.RepairPlan(
            issue=issue,
            action="mark_merged",
            new_state="merged",
            closed_at=_MERGED_AT,
            change_type="merged",
        )
        repair.apply_plan(sync_session, plan, datetime.now(UTC))
        sync_session.commit()

        row = sync_session.scalar(select(Issue).where(Issue.id == issue.id))
        assert row.state == "merged"
        # SQLite drops tzinfo on round-trip; production PostgreSQL keeps it.
        assert row.closed_at == _MERGED_AT.replace(tzinfo=None)
        # The NOT_FOUND counter is dropped; other metadata survives.
        assert "reconcile_not_found_count" not in row.metadata_
        assert row.metadata_["review_status"] == "approved"

        activity = sync_session.scalar(
            select(IssueActivity).where(IssueActivity.issue_number == 2814)
        )
        assert activity is not None
        assert activity.change_type == "merged"
        assert activity.project_id == project.id


class TestRepairProject:
    """repair_project verifies against GitHub verdicts and honors --apply."""

    def test_report_only_changes_nothing(self, sync_session, monkeypatch) -> None:
        issue = _make_issue(external_id="2814", state="closed", closed_at=_MERGED_AT)
        project = _seed(sync_session, issues=[issue])
        monkeypatch.setattr(
            repair,
            "fetch_issue_states",
            lambda *_a, **_k: {
                2814: {
                    "state": "merged",
                    "closed_at": _MERGED_AT,
                    "merged_at": _MERGED_AT,
                }
            },
        )

        report = repair.repair_project(
            sync_session, project, requester=object(), apply=False
        )

        assert report.closed_prs_checked == 1
        assert report.mark_merged == 1
        row = sync_session.scalar(select(Issue).where(Issue.id == issue.id))
        assert row.state == "closed"  # untouched

    def test_apply_writes_flips_and_activity(self, sync_session, monkeypatch) -> None:
        open_issue = _make_issue(external_id="6612", issue_type="issue")
        closed_pr = _make_issue(
            external_id="2814", state="closed", closed_at=_MERGED_AT
        )
        project = _seed(sync_session, issues=[open_issue, closed_pr])
        # 2814 stays closed-unmerged (no flip); 6612 is absent from the
        # results, i.e. GitHub cannot resolve it (NOT_FOUND).
        monkeypatch.setattr(
            repair,
            "fetch_issue_states",
            lambda requester, org, name, numbers, **_k: {
                2814: {"state": "closed", "closed_at": _MERGED_AT, "merged_at": None}
            },
        )

        report = repair.repair_project(
            sync_session, project, requester=object(), apply=True
        )

        assert report.open_checked == 1
        assert report.not_found_closed == 1
        assert report.closed_not_found == 0
        open_row = sync_session.scalar(select(Issue).where(Issue.external_id == "6612"))
        assert open_row.state == "closed"
        # SQLite drops tzinfo on round-trip; production PostgreSQL keeps it.
        assert open_row.closed_at == _UPDATED_AT.replace(tzinfo=None)
        activity = sync_session.scalar(
            select(IssueActivity).where(IssueActivity.issue_number == 6612)
        )
        assert activity is not None
        assert activity.change_type == "closed"
        # The closed-unmerged PR is left as-is.
        closed_row = sync_session.scalar(
            select(Issue).where(Issue.external_id == "2814")
        )
        assert closed_row.state == "closed"
