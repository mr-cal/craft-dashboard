"""Commit-scan queries for the admin dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, literal, select

from craft_dashboard.models.commit_scan_run import CommitScanRun

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from craft_dashboard.services.admin_types import (
        CommitScanHistoryPoint,
        CommitScanSummary,
    )


class CommitScanAdminMixin:
    """Commit-scanner invalidation history and warning state."""

    if TYPE_CHECKING:
        session: AsyncSession

    _SIGNAL_COLUMNS = (
        CommitScanRun.invalidated_qualified_ref,
        CommitScanRun.invalidated_path,
        CommitScanRun.invalidated_semantic,
        CommitScanRun.invalidated_bare_ref,
        CommitScanRun.invalidated_launchpad,
    )

    async def get_commit_scan_history(
        self, days: int = 45
    ) -> list[CommitScanHistoryPoint]:
        """Return daily commit-scanner invalidation totals, broken out by signal."""
        since = datetime.now(UTC) - timedelta(days=days)
        day = func.date(CommitScanRun.scanned_at).label("day")
        query = (
            select(
                day,
                func.sum(CommitScanRun.invalidated_qualified_ref).label(
                    "qualified_ref"
                ),
                func.sum(CommitScanRun.invalidated_path).label("path"),
                func.sum(CommitScanRun.invalidated_semantic).label("semantic"),
                func.sum(CommitScanRun.invalidated_bare_ref).label("bare_ref"),
                func.sum(CommitScanRun.invalidated_launchpad).label("launchpad"),
            )
            .where(
                CommitScanRun.scanned_at >= since,
                CommitScanRun.dry_run.is_(False),
            )
            .group_by(day)
            .order_by(day)
        )
        result = await self.session.execute(query)
        return [
            {
                "day": str(row.day),
                "qualified_ref": row.qualified_ref or 0,
                "path": row.path or 0,
                "semantic": row.semantic or 0,
                "bare_ref": row.bare_ref or 0,
                "launchpad": row.launchpad or 0,
            }
            for row in result
        ]

    async def get_commit_scan_summary(
        self, days: int = 7, warn_threshold: int | None = None
    ) -> CommitScanSummary:
        """Return rolling invalidation totals and warning state."""
        since = datetime.now(UTC) - timedelta(days=days)
        total_expr = sum(
            (func.coalesce(func.sum(column), 0) for column in self._SIGNAL_COLUMNS),
            literal(0),
        )
        query = select(total_expr.label("rolling_total")).where(
            CommitScanRun.scanned_at >= since,
            CommitScanRun.dry_run.is_(False),
        )
        rolling_total = (await self.session.execute(query)).scalar_one()
        return {
            "rolling_total": rolling_total,
            "warn_threshold": warn_threshold,
            "warn": warn_threshold is not None and rolling_total > warn_threshold,
        }
