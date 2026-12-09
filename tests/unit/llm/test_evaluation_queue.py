"""Unit tests for craft_dashboard.llm.evaluation_queue.build_pending_evaluation_query."""

from datetime import UTC, datetime

import pytest
from craft_dashboard.llm.content_hash import compute_content_hash
from craft_dashboard.llm.evaluation_queue import (
    build_pending_evaluation_query,
    issue_state_condition,
)
from craft_dashboard.llm.evaluator import (
    CLOSED_ISSUE_EVAL_VERSION,
    CLOSED_PR_EVAL_VERSION,
    OPEN_ISSUE_EVAL_VERSION,
    OPEN_PR_EVAL_VERSION,
    current_version_for_item,
    expected_version_sql_expr,
)
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from sqlalchemy import select
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler

from tests.factories import make_evaluation, make_issue, make_project

if not hasattr(SQLiteTypeCompiler, "visit_JSONB"):
    SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


async def _seed(session, *entities) -> None:
    session.add_all(entities)
    await session.commit()


class TestBuildPendingEvaluationQuery:
    """Direct (non-HTTP) tests for the pending-evaluation query builder."""

    async def test_unevaluated_issue_is_returned(self, test_db_session) -> None:
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(id=1, project_id=1, external_id="1")
        await _seed(test_db_session, project, issue)

        query = build_pending_evaluation_query().limit(1)
        row = (await test_db_session.execute(query)).first()

        assert row is not None
        assert row[0].id == 1

    async def test_up_to_date_issue_is_excluded_via_content_hash_column(
        self, test_db_session
    ) -> None:
        """The core O(1) fix: matching content_hash excludes the issue with

        no per-row hash recomputation — the query itself does the exclusion.
        """
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(id=1, project_id=1, external_id="1")
        current_hash = compute_content_hash(
            issue.title, issue.body, issue.state, issue.labels, issue.comments
        )
        evaluation = make_evaluation(
            id=1,
            issue_id=1,
            latest=True,
            summary="A long enough summary for validation purposes.",
            suggested_action="keep_open",
            suggested_action_reason="Still relevant.",
            scores={
                "impact": 50,
                "complexity": 20,
                "actionability": 80,
                "confidence": 90,
            },
            eval_version=OPEN_ISSUE_EVAL_VERSION,
            issue_data_hash=current_hash,
        )
        await _seed(test_db_session, project, issue, evaluation)

        query = build_pending_evaluation_query().limit(1)
        row = (await test_db_session.execute(query)).first()

        assert row is None

    async def test_content_hash_mismatch_requeues_issue(self, test_db_session) -> None:
        """A stale stored hash (content changed since evaluation) is requeued."""
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(id=1, project_id=1, external_id="1")
        evaluation = make_evaluation(
            id=1,
            issue_id=1,
            latest=True,
            summary="A long enough summary for validation purposes.",
            suggested_action="keep_open",
            suggested_action_reason="Still relevant.",
            scores={
                "impact": 50,
                "complexity": 20,
                "actionability": 80,
                "confidence": 90,
            },
            eval_version=OPEN_ISSUE_EVAL_VERSION,
            issue_data_hash="stale-hash-does-not-match-current-content",
        )
        await _seed(test_db_session, project, issue, evaluation)

        query = build_pending_evaluation_query().limit(1)
        row = (await test_db_session.execute(query)).first()

        assert row is not None
        assert row[0].id == 1

    async def test_force_returns_up_to_date_issue_anyway(self, test_db_session) -> None:
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(id=1, project_id=1, external_id="1")
        current_hash = compute_content_hash(
            issue.title, issue.body, issue.state, issue.labels, issue.comments
        )
        evaluation = make_evaluation(
            id=1,
            issue_id=1,
            latest=True,
            summary="A long enough summary for validation purposes.",
            suggested_action="keep_open",
            suggested_action_reason="Still relevant.",
            scores={
                "impact": 50,
                "complexity": 20,
                "actionability": 80,
                "confidence": 90,
            },
            eval_version=OPEN_ISSUE_EVAL_VERSION,
            issue_data_hash=current_hash,
        )
        await _seed(test_db_session, project, issue, evaluation)

        query = build_pending_evaluation_query(force=True).limit(1)
        row = (await test_db_session.execute(query)).first()

        assert row is not None
        assert row[0].id == 1

    async def test_closed_issue_at_current_summary_version_is_not_requeued(
        self, test_db_session
    ) -> None:
        """A closed issue evaluated at CLOSED_ISSUE_EVAL_VERSION remains up to date."""
        assert CLOSED_ISSUE_EVAL_VERSION == 6

        project = make_project(id=1, name="snapcraft")
        issue = make_issue(
            id=1, project_id=1, external_id="1", state="closed", title="t", body="b"
        )
        current_hash = compute_content_hash(
            issue.title, issue.body, issue.state, issue.labels, issue.comments
        )
        evaluation = make_evaluation(
            id=1,
            issue_id=1,
            eval_type="summary",
            suggested_action=None,
            scores={},
            eval_version=CLOSED_ISSUE_EVAL_VERSION,
            issue_data_hash=current_hash,
            latest=True,
        )
        await _seed(test_db_session, project, issue, evaluation)

        query = build_pending_evaluation_query(state="all").limit(1)
        result = await test_db_session.execute(query)
        row = result.first()

        assert row is None

    async def test_closed_issue_at_stale_version_is_requeued(
        self, test_db_session
    ) -> None:
        """A closed issue whose latest evaluation predates the current summary
        version (e.g. a genuinely stale eval_version=3) IS re-queued — the
        state-aware comparison still catches real staleness on the summary
        path.
        """
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(
            id=1, project_id=1, external_id="1", state="closed", title="t", body="b"
        )
        current_hash = compute_content_hash(
            issue.title, issue.body, issue.state, issue.labels, issue.comments
        )
        evaluation = make_evaluation(
            id=1,
            issue_id=1,
            eval_type="summary",
            suggested_action=None,
            scores={},
            eval_version=3,
            issue_data_hash=current_hash,
            latest=True,
        )
        await _seed(test_db_session, project, issue, evaluation)

        query = build_pending_evaluation_query(state="all").limit(1)
        result = await test_db_session.execute(query)
        row = result.first()

        assert row is not None

    async def test_state_closed_returns_only_non_open_issues(
        self, test_db_session
    ) -> None:
        """state="closed" selects everything that is not open — closed issues
        and merged PRs — and never an open issue."""
        project = make_project(id=1, name="snapcraft")
        open_issue = make_issue(
            id=1, project_id=1, external_id="1", state="open", title="t", body="b"
        )
        closed_issue = make_issue(
            id=2, project_id=1, external_id="2", state="closed", title="t", body="b"
        )
        merged_pr = make_issue(
            id=3,
            project_id=1,
            external_id="3",
            state="merged",
            issue_type="pull_request",
            title="t",
            body="b",
        )
        await _seed(test_db_session, project, open_issue, closed_issue, merged_pr)

        rows = (
            await test_db_session.execute(
                build_pending_evaluation_query(state="closed")
            )
        ).all()

        assert [row[0].id for row in rows] == [2, 3]

    def test_state_condition_rejects_unknown_state(self) -> None:
        with pytest.raises(ValueError, match="Unsupported issue state filter"):
            issue_state_condition("archived")

    async def test_expected_version_sql_expr_matches_issue_state(
        self, test_db_session
    ) -> None:
        open_issue = make_issue(
            id=1, project_id=1, external_id="1", state="open", issue_type="issue"
        )
        open_pr = make_issue(
            id=2, project_id=1, external_id="2", state="open", issue_type="pull_request"
        )
        closed_issue = make_issue(
            id=3, project_id=1, external_id="3", state="closed", issue_type="issue"
        )
        closed_pr = make_issue(
            id=4,
            project_id=1,
            external_id="4",
            state="closed",
            issue_type="pull_request",
        )
        project = make_project(id=1, name="snapcraft")
        await _seed(
            test_db_session, project, open_issue, open_pr, closed_issue, closed_pr
        )

        rows = (
            await test_db_session.execute(
                select(
                    Issue.id, expected_version_sql_expr().label("expected")
                ).order_by(Issue.id)
            )
        ).all()

        assert rows == [
            (1, OPEN_ISSUE_EVAL_VERSION),
            (2, OPEN_PR_EVAL_VERSION),
            (3, CLOSED_ISSUE_EVAL_VERSION),
            (4, CLOSED_PR_EVAL_VERSION),
        ]

    def test_current_version_for_item(self) -> None:
        assert (
            current_version_for_item(state="open", is_pr=False)
            == OPEN_ISSUE_EVAL_VERSION
        )
        assert (
            current_version_for_item(state="open", is_pr=True) == OPEN_PR_EVAL_VERSION
        )
        assert (
            current_version_for_item(state="closed", is_pr=False)
            == CLOSED_ISSUE_EVAL_VERSION
        )
        assert (
            current_version_for_item(state="closed", is_pr=True)
            == CLOSED_PR_EVAL_VERSION
        )

    async def test_locked_issue_is_excluded_until_lock_expires(
        self, test_db_session
    ) -> None:
        project = make_project(id=1, name="snapcraft")
        issue = make_issue(id=1, project_id=1, external_id="1")
        now = datetime(2025, 1, 1, tzinfo=UTC)
        locked_eval = LLMEvaluation(
            id=1,
            issue_id=1,
            latest=True,
            model_name="pending",
            evaluated_at=now,
            eval_locked_until=now.replace(hour=1),
            scores={},
        )
        await _seed(test_db_session, project, issue, locked_eval)

        query = build_pending_evaluation_query(now=now).limit(1)
        row = (await test_db_session.execute(query)).first()

        assert row is None

    async def test_open_issue_with_stale_evidence_generation_is_requeued(
        self, test_db_session
    ) -> None:
        project = make_project(name="craft-parts")
        test_db_session.add(project)
        await test_db_session.flush()
        issue = make_issue(
            project_id=project.id,
            state="open",
            content_hash="same-hash",
            evidence_generation=2,
        )
        test_db_session.add(issue)
        await test_db_session.flush()
        evaluation = make_evaluation(
            issue_id=issue.id,
            eval_version=OPEN_ISSUE_EVAL_VERSION,
            issue_data_hash="same-hash",
            evidence_generation=1,
            scores={"confidence": 50},
            suggested_action="keep_open",
            latest=True,
        )
        test_db_session.add(evaluation)
        await test_db_session.commit()

        result = await test_db_session.execute(build_pending_evaluation_query())
        pending_issue_ids = {row[0].id for row in result.all()}

        assert issue.id in pending_issue_ids

    async def test_closed_issue_evidence_generation_mismatch_is_ignored(
        self, test_db_session
    ) -> None:
        project = make_project(name="craft-parts")
        test_db_session.add(project)
        await test_db_session.flush()
        issue = make_issue(
            project_id=project.id,
            state="closed",
            content_hash="same-hash",
            evidence_generation=2,
        )
        test_db_session.add(issue)
        await test_db_session.flush()
        evaluation = make_evaluation(
            issue_id=issue.id,
            eval_version=CLOSED_ISSUE_EVAL_VERSION,
            issue_data_hash="same-hash",
            evidence_generation=1,
            scores={},
            suggested_action=None,
            latest=True,
        )
        test_db_session.add(evaluation)
        await test_db_session.commit()

        result = await test_db_session.execute(build_pending_evaluation_query())
        pending_issue_ids = {row[0].id for row in result.all()}

        assert issue.id not in pending_issue_ids

    async def test_closed_issue_with_scoring_eval_is_requeued_for_summary(
        self, test_db_session
    ) -> None:
        project = make_project(name="craft-parts")
        test_db_session.add(project)
        await test_db_session.flush()
        issue = make_issue(
            project_id=project.id,
            state="closed",
            content_hash="closed-hash",
        )
        test_db_session.add(issue)
        await test_db_session.flush()
        evaluation = make_evaluation(
            issue_id=issue.id,
            eval_type="scoring",
            eval_version=OPEN_ISSUE_EVAL_VERSION,
            issue_data_hash="open-hash",
            scores={"actionability": 70},
            suggested_action="keep_open",
            latest=True,
        )
        test_db_session.add(evaluation)
        await test_db_session.commit()

        result = await test_db_session.execute(
            build_pending_evaluation_query(state="all")
        )
        pending_issue_ids = {row[0].id for row in result.all()}

        assert issue.id in pending_issue_ids
