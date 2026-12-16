"""Collection-health queries for the admin dashboard.

Covers the run lifecycle (recent runs, per-run issue lists), the hourly
full-refresh rotation (refresh schedule, next expected poll), live system
status, and the GitHub API budget.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import String, cast, func, select

from craft_dashboard.collectors.github import GitHubCollector
from craft_dashboard.models.collection_run import CollectionRun, CollectionRunStatus
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project
from craft_dashboard.models.refresh_schedule import RefreshSchedule
from craft_dashboard.repositories.issue_filters import (
    build_excluded_activity_condition,
    build_excluded_issues_condition,
)
from craft_dashboard.services.admin_types import (
    ActivityEntry,
    CollectionRunSummary,
    ProjectRefreshEntry,
    SystemStatus,
    _ensure_utc,
)
from craft_dashboard.settings import Settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from craft_dashboard.collectors.github_rate_limit import RateLimitStatus


_EVALUATION_SOURCES = {"llm", "evaluation"}
_OPEN_POLL_INTERVAL = timedelta(minutes=10)
_HOURLY_ROTATION_CRON_MINUTE = 17


def _hours_delta(ts: datetime | None) -> int | None:
    """Return hours elapsed since *ts* (UTC)."""
    if ts is None:
        return None
    diff_seconds = (datetime.now(UTC) - ts.astimezone(UTC)).total_seconds()
    return max(0, round(diff_seconds / 3600))


def _days_delta(ts: datetime | None) -> int | None:
    """Return whole calendar days between *ts*'s date and today's date (UTC).

    Uses calendar-date subtraction rather than `timedelta.days` on the raw
    duration: the latter floors toward negative infinity, so e.g. a
    timestamp 30 minutes in the past yields a duration of
    `timedelta(days=-1, seconds=86370)`, whose `.days` is `-1` — rendering
    "1 day ago" for something that happened moments ago. Comparing calendar
    dates instead gives `0` for "today", `1` for "yesterday", etc.
    """
    if ts is None:
        return None
    return (datetime.now(UTC).date() - ts.astimezone(UTC).date()).days


class CollectionAdminMixin:
    """Collection run health, refresh rotation, and system status queries."""

    if TYPE_CHECKING:
        session: AsyncSession

    async def get_project_refresh_list(self) -> list[ProjectRefreshEntry]:
        """Get the per-project rotation order for the Refresh Schedule tab.

        This mirrors the ordering used by
        ``craft_dashboard.collectors.scheduler.get_least_recently_refreshed``
        (least-recently-refreshed first, never-refreshed first of all) so the
        admin page shows exactly which project/source pair the hourly
        rotation cron will pick up next. Includes both GitHub and Launchpad
        sources — the old GitHub-only filter is gone now that Launchpad also
        participates in ``RefreshSchedule``.
        """
        result = await self.session.execute(
            select(
                Project.name,
                RefreshSchedule.source,
                RefreshSchedule.last_refreshed_at,
                RefreshSchedule.consecutive_failures,
                RefreshSchedule.last_error,
                RefreshSchedule.open_poll_consecutive_failures,
                RefreshSchedule.open_poll_last_error,
                RefreshSchedule.last_open_poll_at,
                RefreshSchedule.last_open_poll_issues_collected,
                RefreshSchedule.last_full_refresh_issues_collected,
                RefreshSchedule.last_full_refresh_duration_seconds,
            )
            .join(RefreshSchedule, RefreshSchedule.project_id == Project.id)
            .where(Project.category != "aggregate")
            .order_by(
                RefreshSchedule.last_refreshed_at.asc().nullsfirst(),
                Project.name,
            )
        )
        now = datetime.now(UTC)
        recent_cutoff = now - timedelta(hours=24)
        recent_runs_res = await self.session.execute(
            select(CollectionRun.source, CollectionRun.errors)
            .where(
                CollectionRun.started_at >= recent_cutoff,
                CollectionRun.errors.is_not(None),
            )
            .order_by(CollectionRun.started_at.desc())
        )
        recent_failures_count: dict[tuple[str, str], int] = {}
        recent_last_errors: dict[tuple[str, str], str] = {}
        for source, run_errors in recent_runs_res:
            if not isinstance(run_errors, list):
                continue
            for err in run_errors:
                if isinstance(err, dict):
                    proj = err.get("project")
                    if proj:
                        key = (proj, source)
                        recent_failures_count[key] = (
                            recent_failures_count.get(key, 0) + 1
                        )
                        if key not in recent_last_errors and err.get("error"):
                            recent_last_errors[key] = str(err["error"])

        # Hourly rotation cron runs at minute 17 of every hour.
        if now.minute < _HOURLY_ROTATION_CRON_MINUTE:
            next_base = now.replace(
                minute=_HOURLY_ROTATION_CRON_MINUTE, second=0, microsecond=0
            )
        else:
            next_base = (now + timedelta(hours=1)).replace(
                minute=_HOURLY_ROTATION_CRON_MINUTE, second=0, microsecond=0
            )

        entries: list[ProjectRefreshEntry] = []
        for index, row in enumerate(result):
            last_refreshed = _ensure_utc(row.last_refreshed_at)
            next_at = next_base + timedelta(hours=index)
            hours_until = max(1, round((next_at - now).total_seconds() / 3600))
            key = (row.name, row.source)
            entries.append(
                {
                    "project": row.name,
                    "source": row.source,
                    "last_refreshed_at": last_refreshed,
                    "consecutive_failures": row.consecutive_failures,
                    "days_since_last": _days_delta(last_refreshed),
                    "hours_since_last": _hours_delta(last_refreshed),
                    "next_refresh_at": next_at,
                    "next_refresh_hours": hours_until,
                    "last_error": row.last_error,
                    "open_poll_consecutive_failures": row.open_poll_consecutive_failures,
                    "open_poll_last_error": row.open_poll_last_error,
                    "last_open_poll_at": _ensure_utc(row.last_open_poll_at),
                    "last_open_poll_issues_collected": row.last_open_poll_issues_collected,
                    "last_full_refresh_issues_collected": row.last_full_refresh_issues_collected,
                    "last_full_refresh_duration_seconds": row.last_full_refresh_duration_seconds,
                    "recent_failures_24h": recent_failures_count.get(key, 0),
                    "recent_last_error": recent_last_errors.get(key),
                }
            )
        return entries

    async def get_project_names(self) -> list[str]:
        """Get all non-aggregate project names."""
        project_result = await self.session.execute(
            select(Project.name)
            .where(Project.category != "aggregate")
            .order_by(Project.display_order)
        )
        return [row.name for row in project_result]

    async def get_recent_collection_runs(
        self,
        limit: int = 20,
        filtered_issues: dict[str, list[str]] | None = None,
    ) -> list[CollectionRunSummary]:
        """Get the most recent collection runs with health statistics.

        Args:
            limit: Maximum number of runs to return.
            filtered_issues: Issue numbers per project to exclude from the
                displayed ``issues_collected`` count (e.g. Renovate/Dependabot
                "Dependency Dashboard" meta-issues), matching
                ``craft-dashboard.toml``'s ``[issues.filter]`` config. Without
                this, the count can show issues that are filtered out
                everywhere else in the UI, which is confusing (e.g. "1 issue
                collected" but clicking through shows nothing).

        """
        result = await self.session.execute(
            select(CollectionRun).order_by(CollectionRun.started_at.desc()).limit(limit)
        )
        runs = list(result.scalars())

        filtered_counts: dict[int, int] = {}
        run_ids = [run.id for run in runs]
        if run_ids and filtered_issues:
            excl = build_excluded_issues_condition(filtered_issues)
            if excl is not None:
                # `excl` is a NOT(...) clause excluding filtered issues; negate
                # it to count only the filtered-out issues per run.
                count_query = (
                    select(Issue.collection_run_id, func.count())
                    .join(Project, Issue.project_id == Project.id)
                    .where(Issue.collection_run_id.in_(run_ids))
                    .where(~excl)
                    .group_by(Issue.collection_run_id)
                )
                count_rows = await self.session.execute(count_query)
                filtered_counts = {}
                for collection_run_id, filtered_count in count_rows.all():
                    if collection_run_id is None:
                        continue
                    filtered_counts[collection_run_id] = filtered_count

        return [
            {
                "id": run.id,
                "source": run.source,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
                "status": run.status,
                "projects_processed": run.projects_processed,
                "issues_collected": max(
                    run.issues_collected - filtered_counts.get(run.id, 0), 0
                ),
                "duration_seconds": run.duration_seconds,
                "errors": run.errors or [],
            }
            for run in runs
        ]

    async def get_recent_issue_activity(
        self,
        limit: int = 50,
        offset: int = 0,
        filtered_issues: dict[str, list[str]] | None = None,
    ) -> tuple[list[ActivityEntry], int]:
        """Return one page of recent issue/PR change events, newest first.

        Joined against ``Issue`` for the live GitHub URL; falls back to the
        title recorded at the time of the change if the issue row itself
        was later removed (e.g. project deletion). Issues listed in
        *filtered_issues* (e.g. Renovate/Dependabot "Dependency Dashboard"
        meta-issues) are excluded so they don't dominate the admin feed with
        noise.

        Returns a tuple of (page of entries, total matching count) so callers
        can render pagination controls.
        """
        query = (
            select(
                IssueActivity,
                Project.name.label("project_name"),
                Issue.url,
                Issue.issue_type,
            )
            .join(Project, Project.id == IssueActivity.project_id)
            .outerjoin(
                Issue,
                (Issue.project_id == IssueActivity.project_id)
                & (Issue.source == "github")
                & (Issue.external_id == cast(IssueActivity.issue_number, String)),
            )
        )
        excl = build_excluded_activity_condition(filtered_issues or {})
        if excl is not None:
            query = query.where(excl)

        total_query = select(func.count()).select_from(query.subquery())
        total = (await self.session.execute(total_query)).scalar_one()

        rows = await self.session.execute(
            query.order_by(IssueActivity.occurred_at.desc()).limit(limit).offset(offset)
        )
        activity: list[ActivityEntry] = [
            {
                "project": row.project_name,
                "number": str(row.IssueActivity.issue_number),
                "title": row.IssueActivity.title,
                "url": row.url,
                "issue_type": row.issue_type or "issue",
                "change_type": row.IssueActivity.change_type,
                "occurred_at": row.IssueActivity.occurred_at,
            }
            for row in rows
        ]
        return activity, total

    async def get_api_budget(self) -> RateLimitStatus | None:
        """Return the current REST and GraphQL API budgets, for the admin page.

        Without a configured GitHub token there is nothing to query; the
        admin overview renders its budget cards as "Unknown" in that case.
        """
        settings = Settings()
        if not settings.github_token:
            return None
        collector = GitHubCollector(token=settings.github_token)
        return await asyncio.to_thread(collector.check_rate_limit)

    async def get_next_expected_fetch(self) -> datetime | None:
        """Approximate when the next GitHub open-issue poll is expected."""
        # CollectionRun currently records only source="github", not whether the
        # run was the 10-minute open poll or the daily full refresh. This makes
        # the admin indicator a best-effort approximation: immediately after a
        # full-refresh run completes, the computed timestamp can be off by up to
        # one open-poll interval until the next open-mode run completes.
        last_run = await self.session.scalar(
            select(CollectionRun)
            .where(CollectionRun.source == "github")
            .where(CollectionRun.status == CollectionRunStatus.COMPLETED)
            .order_by(CollectionRun.started_at.desc())
            .limit(1)
        )
        if last_run is None:
            return None
        # Open-issue polling follows the GitHub collector cadence, not other sources.
        started_at = _ensure_utc(last_run.started_at)
        if started_at is None:
            return None
        return started_at + _OPEN_POLL_INTERVAL

    async def get_issues_for_run(
        self,
        run_id: int,
        limit: int = 100,
        filtered_issues: dict[str, list[str]] | None = None,
    ) -> tuple[list[ActivityEntry], int]:
        """Return up to *limit* issues belonging to a collection run and the total count.

        Args:
            run_id: Primary key of the collection run.
            limit: Maximum number of issues to return.
            filtered_issues: Issue numbers per project to exclude (e.g.
                Renovate/Dependabot "Dependency Dashboard" meta-issues), matching
                ``craft-dashboard.toml``'s ``[issues.filter]`` config.

        Returns:
            A tuple of (issue list, total count).  The list is sorted by project
            name then issue title and capped at *limit* entries. Issues that
            weren't actually changed by this run (unchanged since last fetch)
            are included with change_type "unchanged".

        """
        excl = build_excluded_issues_condition(filtered_issues or {})

        total_query = (
            select(func.count())
            .select_from(Issue)
            .join(Project, Issue.project_id == Project.id)
            .where(Issue.collection_run_id == run_id)
        )
        if excl is not None:
            total_query = total_query.where(excl)
        total_result = await self.session.execute(total_query)
        total = total_result.scalar_one()

        rows_query = (
            select(
                Issue,
                Project.name.label("project_name"),
                IssueActivity.change_type,
                IssueActivity.occurred_at,
            )
            .join(Project, Issue.project_id == Project.id)
            .outerjoin(
                IssueActivity,
                (IssueActivity.collection_run_id == run_id)
                & (IssueActivity.project_id == Issue.project_id)
                & (cast(IssueActivity.issue_number, String) == Issue.external_id),
            )
            .where(Issue.collection_run_id == run_id)
        )
        if excl is not None:
            rows_query = rows_query.where(excl)
        rows_result = await self.session.execute(
            rows_query.order_by(Project.name, Issue.title).limit(limit)
        )
        issues: list[ActivityEntry] = [
            {
                "project": row.project_name,
                "number": row.Issue.external_id,
                "title": row.Issue.title,
                "url": row.Issue.url,
                "issue_type": row.Issue.issue_type,
                "change_type": row.change_type or "unchanged",
                "occurred_at": row.occurred_at or row.Issue.last_fetched_at,
            }
            for row in rows_result
        ]
        return issues, total

    async def get_system_status(self) -> SystemStatus:
        """Get current system status (running processes, last run times)."""
        running_sources = set(
            await self.session.scalars(
                select(CollectionRun.source).where(
                    CollectionRun.status == CollectionRunStatus.RUNNING
                )
            )
        )
        last_collection = await self.session.scalar(
            select(
                func.max(
                    func.coalesce(CollectionRun.finished_at, CollectionRun.started_at)
                )
            ).where(~CollectionRun.source.in_(_EVALUATION_SOURCES))
        )
        last_evaluation = await self.session.scalar(
            select(func.max(LLMEvaluation.evaluated_at))
        )
        most_recent_full_refresh = await self.session.scalar(
            select(func.max(RefreshSchedule.last_refreshed_at))
        )
        most_overdue_full_refresh = await self.session.scalar(
            select(func.min(RefreshSchedule.last_refreshed_at))
        )
        full_refresh_failing_count = await self.session.scalar(
            select(func.count())
            .select_from(RefreshSchedule)
            .where(RefreshSchedule.consecutive_failures > 0)
        )
        return {
            "collection_running": any(
                source not in _EVALUATION_SOURCES for source in running_sources
            ),
            "evaluation_running": any(
                source in _EVALUATION_SOURCES for source in running_sources
            ),
            "last_collection": _ensure_utc(last_collection),
            "last_evaluation": _ensure_utc(last_evaluation),
            "most_recent_full_refresh": _ensure_utc(most_recent_full_refresh),
            "most_overdue_full_refresh": _ensure_utc(most_overdue_full_refresh),
            "full_refresh_failing_count": full_refresh_failing_count or 0,
        }
