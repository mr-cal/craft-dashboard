"""Payload types shared by the admin service modules.

The admin dashboard reads data for several unrelated concerns (token usage,
collection health, LLM evaluations, commit scans). Each concern lives in its
own ``admin_*.py`` module; the payload TypedDicts they all return are defined
here so a consumer can import the shapes without importing a query module.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TypedDict


class TokenStats(TypedDict):
    """Token usage totals shown on the admin dashboard."""

    evaluations: int
    tokens: int
    prompt_tokens: int
    completion_tokens: int
    embedding_tokens: int


class ProjectRefreshEntry(TypedDict):
    """Per-project rotation entry shown on the admin dashboard's Refresh Schedule tab.

    Ordered by ``last_refreshed_at`` ascending (never-refreshed first) —
    this ordering *is* the hourly rotation queue (see
    ``craft_dashboard.collectors.scheduler.get_least_recently_refreshed``),
    so the first entry is always "up next".
    """

    project: str
    source: str
    last_refreshed_at: datetime | None
    consecutive_failures: int
    days_since_last: int | None
    hours_since_last: int | None
    next_refresh_at: datetime
    next_refresh_hours: int
    last_error: str | None
    # Tracked separately from the full-refresh columns above: the frequent
    # (every 10 minutes) open-issue-only poll fails far more often on large
    # repos, mostly on transient/self-healing network errors, and shouldn't
    # be conflated with full-refresh health (see
    # ``craft_dashboard.collectors.scheduler.record_refresh_error``).
    open_poll_consecutive_failures: int
    open_poll_last_error: str | None
    last_open_poll_at: datetime | None
    last_open_poll_issues_collected: int | None
    last_full_refresh_issues_collected: int | None
    last_full_refresh_duration_seconds: float | None
    recent_failures_24h: int
    recent_last_error: str | None


class CollectionRunSummary(TypedDict):
    """Recent collection run summary shown on the admin dashboard."""

    id: int
    source: str
    started_at: datetime
    finished_at: datetime | None
    status: str
    projects_processed: int
    issues_collected: int
    duration_seconds: float | None
    errors: list[dict]


class SystemStatus(TypedDict):
    """Live collection and evaluation status payload."""

    collection_running: bool
    evaluation_running: bool
    last_collection: datetime | None
    last_evaluation: datetime | None
    # Hourly full-project refresh rotation (see
    # ``craft_dashboard.collectors.scheduler.get_least_recently_refreshed``):
    # the most recently completed full refresh, the most overdue one (i.e.
    # "up next" in the rotation), and how many projects currently have a
    # failing full refresh, so the Overview tab surfaces rotation health
    # without needing to open the Refresh Schedule tab.
    most_recent_full_refresh: datetime | None
    most_overdue_full_refresh: datetime | None
    full_refresh_failing_count: int


class LLMServiceStatus(TypedDict):
    """Status of the continuous `evaluate` worker, derived from HTTP activity.

    No direct process/heartbeat signal exists from the worker itself (it's a
    remote HTTP client, possibly not even on this host) — status is inferred
    from how recently it has called `/api/eval/next` or `/api/eval/result`,
    plus any self-reported quota-pause (see ``report_quota_pause``).
    """

    status: str  # "running" | "stalled" | "stalled_quota" | "unknown"
    last_poll_at: datetime | None
    last_result_at: datetime | None
    quota_resume_at: datetime | None


class RecentEvaluationEntry(TypedDict):
    """A single recently-submitted evaluation shown on the admin dashboard.

    Deliberately excludes token/cost fields — the admin page doesn't surface
    OpenRouter spend.
    """

    issue_id: int
    project: str
    external_id: str
    title: str
    url: str | None
    issue_type: str
    state: str
    model_name: str
    suggested_action: str | None
    evaluated_at: datetime


class DailyEvaluationCount(TypedDict):
    """Count of evaluations submitted on a given calendar day."""

    date: str
    count: int


class OutdatedEvaluationCounts(TypedDict):
    """Breakdown of open issues needing (re-)evaluation, by reason.

    Mirrors the "is_up_to_date" condition in
    ``build_pending_evaluation_query``/``_maybe_record_queue_snapshot``, split
    into mutually exclusive reasons so the LLM Evaluations tab can show *why*
    issues need (re-)evaluation, not just how many:

    - ``never_evaluated``: no evaluation exists at all yet.
    - ``version_outdated``: an evaluation exists but used an older
      evaluation version.
    - ``content_changed``: an evaluation exists at the current eval version,
      but the issue's content has changed since (``content_hash`` mismatch).
    """

    never_evaluated: int
    version_outdated: int
    content_changed: int


class QueueDepthPoint(TypedDict):
    """A single sampled point of eval queue depth, for charting over time."""

    captured_at: datetime
    pending_count: int
    total_open: int
    evaluated_today: int


class CommitScanHistoryPoint(TypedDict):
    """Daily commit-scan invalidation totals by signal."""

    day: str
    qualified_ref: int
    path: int
    semantic: int
    bare_ref: int
    launchpad: int


class CommitScanSummary(TypedDict):
    """Rolling invalidation headline and warning state."""

    rolling_total: int
    warn_threshold: int | None
    warn: bool


class ActivityEntry(TypedDict):
    """A single issue/PR event.

    Shared by the recent-activity feed and the per-run detail view so both
    render identical columns.
    """

    project: str
    number: str
    title: str
    url: str | None
    issue_type: str
    change_type: str
    occurred_at: datetime


def _ensure_utc(value: datetime | None) -> datetime | None:
    """Attach UTC to naive timestamps returned by SQLite tests."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)
