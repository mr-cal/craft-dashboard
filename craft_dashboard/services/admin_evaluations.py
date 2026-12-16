"""LLM-evaluation queries for the admin dashboard.

Covers the evaluate worker's status, recent evaluation pages, daily counts,
queue-depth history, and the breakdown of issues needing (re-)evaluation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from craft_dashboard.llm.evaluator import is_version_outdated_sql_expr
from craft_dashboard.models.eval_queue_snapshot import EvalQueueSnapshot
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project
from craft_dashboard.repositories.issue_filters import (
    build_excluded_issues_condition,
)
from craft_dashboard.services.admin_types import (
    DailyEvaluationCount,
    LLMServiceStatus,
    OutdatedEvaluationCounts,
    QueueDepthPoint,
    RecentEvaluationEntry,
    _ensure_utc,
)
from craft_dashboard.services.eval_activity import (
    ACTIVITY_STALE_AFTER,
    get_eval_activity,
    get_quota_pause_until,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class EvaluationAdminMixin:
    """Evaluation-worker status and evaluation-history queries."""

    if TYPE_CHECKING:
        session: AsyncSession

    async def get_llm_service_status(self) -> LLMServiceStatus:
        """Derive the continuous `evaluate` worker's status from HTTP activity.

        "running" requires a `/next` poll within the stale window (the worker
        polls even when there's nothing to do, so this alone proves it's
        alive); "stalled_quota" means the worker self-reported a quota
        backoff that hasn't resumed yet (see ``report_quota_pause``) — this
        takes priority over plain "stalled" so an intentional, self-resolving
        pause isn't confused with a broken worker; "stalled" means it *has*
        called in before but not recently enough and isn't quota-paused;
        "unknown" means it has never been observed at all (e.g. right after
        a fresh deploy, before the worker's first poll).
        """
        last_poll_at, last_result_at = get_eval_activity()
        quota_resume_at = get_quota_pause_until()
        if quota_resume_at is not None:
            status = "stalled_quota"
        elif last_poll_at is None:
            status = "unknown"
        elif datetime.now(UTC) - last_poll_at <= ACTIVITY_STALE_AFTER:
            status = "running"
        else:
            status = "stalled"

        if last_result_at is None:
            # `_last_result_submitted_at` is in-memory only and resets on
            # every app restart (frequent here — every push to `main`
            # redeploys). Fall back to the persisted last evaluation so the
            # admin page doesn't misleadingly show "Never" for a worker
            # that's been submitting results for weeks, just not since the
            # most recent restart. Excludes "pending" claim placeholders
            # (inserted by `/api/eval/next` when it locks a never-before-
            # evaluated issue) and rows with no summary yet — those aren't
            # completed results, just in-flight claims, and would otherwise
            # make this look more recent than the last real evaluation.
            last_result_at = _ensure_utc(
                await self.session.scalar(
                    select(func.max(LLMEvaluation.evaluated_at)).where(
                        LLMEvaluation.model_name != "pending",
                        LLMEvaluation.summary.is_not(None),
                        LLMEvaluation.summary != "",
                    )
                )
            )

        return {
            "status": status,
            "last_poll_at": last_poll_at,
            "last_result_at": last_result_at,
            "quota_resume_at": quota_resume_at,
        }

    async def get_recent_evaluations(
        self, limit: int = 20, offset: int = 0
    ) -> tuple[list[RecentEvaluationEntry], int]:
        """Return one page of recently submitted evaluations, newest first.

        Deliberately omits token/cost fields — the admin page doesn't surface
        OpenRouter spend.

        Returns a tuple of (page of entries, total matching count) so callers
        can render pagination controls.
        """
        base_query = (
            select(
                LLMEvaluation.issue_id,
                Project.name.label("project_name"),
                Issue.external_id,
                Issue.title,
                Issue.url,
                Issue.issue_type,
                Issue.state,
                LLMEvaluation.model_name,
                LLMEvaluation.suggested_action,
                LLMEvaluation.evaluated_at,
            )
            .join(Issue, LLMEvaluation.issue_id == Issue.id)
            .join(Project, Issue.project_id == Project.id)
            .where(
                LLMEvaluation.latest.is_(True),
                LLMEvaluation.model_name != "pending",
                ~LLMEvaluation.model_name.like("released:%"),
            )
        )

        total_query = select(func.count()).select_from(base_query.subquery())
        total = (await self.session.execute(total_query)).scalar_one()

        result = await self.session.execute(
            base_query.order_by(LLMEvaluation.evaluated_at.desc())
            .limit(limit)
            .offset(offset)
        )
        evaluations: list[RecentEvaluationEntry] = [
            {
                "issue_id": row.issue_id,
                "project": row.project_name,
                "external_id": row.external_id,
                "title": row.title,
                "url": row.url,
                "issue_type": row.issue_type,
                "state": row.state,
                "model_name": row.model_name,
                "suggested_action": row.suggested_action,
                "evaluated_at": typing_cast("datetime", _ensure_utc(row.evaluated_at)),
            }
            for row in result
        ]
        return evaluations, total

    async def get_daily_evaluation_stats(
        self, days: int = 14
    ) -> list[DailyEvaluationCount]:
        """Return evaluation counts per day for the last `days` days.

        Counts every submitted evaluation (not just `latest=True` rows), so
        re-evaluations of the same issue each count toward the day they were
        submitted. Excludes `model_name == "pending"` claim placeholders
        (created by `/api/eval/next` when it locks a never-before-evaluated
        issue) — those aren't completed evaluations and would otherwise
        inflate a day's count for issues that are only *in flight*, not
        actually evaluated yet. No cost fields — the admin page doesn't
        surface OpenRouter spend.
        """
        since = datetime.now(UTC) - timedelta(days=days)
        day = func.date(LLMEvaluation.evaluated_at)
        query = (
            select(day.label("day"), func.count(LLMEvaluation.id).label("total"))
            .where(
                LLMEvaluation.evaluated_at >= since,
                LLMEvaluation.model_name != "pending",
                ~LLMEvaluation.model_name.like("released:%"),
            )
            .group_by(day)
            .order_by(day.desc())
        )
        result = await self.session.execute(query)
        return [{"date": str(row.day), "count": row.total} for row in result]

    async def get_queue_depth_history(
        self, days: int = 45, hours: int | None = None
    ) -> list[QueueDepthPoint]:
        """Return recent eval queue-depth samples.

        Defaults to the last 45 days. If ``hours`` is specified, it overrides
        ``days``.

        Samples are recorded as a side effect of `/api/eval/next` (see
        ``_maybe_record_queue_snapshot``), throttled to at most one every
        few minutes — so this reflects queue depth only while some worker
        (in-cluster or otherwise) has been actively polling.
        """
        if hours is not None:
            since = datetime.now(UTC) - timedelta(hours=hours)
        else:
            since = datetime.now(UTC) - timedelta(days=days)
        query = (
            select(EvalQueueSnapshot)
            .where(EvalQueueSnapshot.captured_at >= since)
            .order_by(EvalQueueSnapshot.captured_at)
        )
        result = await self.session.execute(query)
        return [
            {
                "captured_at": typing_cast("datetime", _ensure_utc(row.captured_at)),
                "pending_count": row.pending_count,
                "total_open": row.total_open,
                "evaluated_today": row.evaluated_today,
            }
            for row in result.scalars()
        ]

    async def get_outdated_evaluation_counts(
        self, filtered_issues: dict[str, list[str]] | None = None
    ) -> OutdatedEvaluationCounts:
        """Return issue counts needing (re-)evaluation across open and closed states, bucketed by reason.

        Mirrors the priority tiers in
        ``craft_dashboard.llm.evaluation_queue.build_pending_evaluation_query``.
        """
        latest_evaluation = aliased(LLMEvaluation)
        never_evaluated = latest_evaluation.id.is_(None)
        version_outdated = latest_evaluation.id.is_not(
            None
        ) & is_version_outdated_sql_expr(
            latest_evaluation.eval_type,
            latest_evaluation.eval_version,
            Issue.state,
        )
        content_changed = (
            latest_evaluation.id.is_not(None)
            & ~is_version_outdated_sql_expr(
                latest_evaluation.eval_type,
                latest_evaluation.eval_version,
                Issue.state,
            )
            & (
                Issue.content_hash.is_distinct_from(latest_evaluation.issue_data_hash)
                | (
                    (Issue.state == "open")
                    & Issue.evidence_generation.is_distinct_from(
                        latest_evaluation.evidence_generation
                    )
                )
            )
        )

        query = (
            select(
                func.count().filter(never_evaluated),
                func.count().filter(version_outdated),
                func.count().filter(content_changed),
            )
            .select_from(Issue)
            .join(Project, Issue.project_id == Project.id)
            .outerjoin(
                latest_evaluation,
                (latest_evaluation.issue_id == Issue.id) & latest_evaluation.latest,
            )
            .where(Project.category != "aggregate")
        )
        excl = build_excluded_issues_condition(filtered_issues or {})
        if excl is not None:
            query = query.where(excl)

        row = (await self.session.execute(query)).one()
        return {
            "never_evaluated": row[0] or 0,
            "version_outdated": row[1] or 0,
            "content_changed": row[2] or 0,
        }
