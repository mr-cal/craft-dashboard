"""Tests for the per-source collection run concurrency guard.

Regression for the check-then-create race: a cron pass and an admin-triggered
refresh could both observe a source free and each create a "running"
CollectionRun, then race the watermark advance. A unique partial index on
(source) WHERE status='running' makes the database reject the second run.
"""

from datetime import UTC, datetime, timedelta

import pytest
from craft_dashboard.models.collection_run import CollectionRun
from scripts.collect import runs
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.fixture
def session_factory(test_db_engine):
    return async_sessionmaker(
        test_db_engine, class_=AsyncSession, expire_on_commit=False
    )


class TestCreateCollectionRunGuard:
    @pytest.mark.asyncio
    async def test_first_run_is_created(self, session_factory) -> None:
        run = await runs._create_collection_run("github", session_factory)
        assert run is not None
        assert run.status == "running"
        assert run.source == "github"

    @pytest.mark.asyncio
    async def test_concurrent_run_for_same_source_is_rejected(
        self, session_factory
    ) -> None:
        first = await runs._create_collection_run("github", session_factory)
        assert first is not None
        # A genuine (non-stale) run is active, so the second create is busy.
        second = await runs._create_collection_run("github", session_factory)
        assert second is None

    @pytest.mark.asyncio
    async def test_different_source_is_not_blocked(self, session_factory) -> None:
        await runs._create_collection_run("github", session_factory)
        other = await runs._create_collection_run("launchpad", session_factory)
        assert other is not None

    @pytest.mark.asyncio
    async def test_stale_running_run_is_cleared_and_retried(
        self, session_factory
    ) -> None:
        # An abandoned run (started past the 6h cutoff) must not block a new one.
        async with session_factory() as session:
            stale = CollectionRun(
                source="github",
                started_at=datetime.now(UTC) - timedelta(hours=7),
                status="running",
                projects_processed=0,
                issues_collected=0,
                errors=[],
            )
            session.add(stale)
            await session.commit()
            stale_id = stale.id

        run = await runs._create_collection_run("github", session_factory)
        assert run is not None  # stale blocker cleared, new run created

        async with session_factory() as session:
            cleared = await session.get(CollectionRun, stale_id)
            assert cleared.status == "failed"

    @pytest.mark.asyncio
    async def test_finished_run_does_not_block(self, session_factory) -> None:
        # A completed run no longer holds the unique index.
        async with session_factory() as session:
            session.add(
                CollectionRun(
                    source="github",
                    started_at=datetime.now(UTC) - timedelta(hours=1),
                    status="completed",
                    projects_processed=0,
                    issues_collected=0,
                    errors=[],
                )
            )
            await session.commit()

        run = await runs._create_collection_run("github", session_factory)
        assert run is not None
