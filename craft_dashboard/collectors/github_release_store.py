"""Database writes backing GitHub release collection."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from craft_dashboard.models.release import Release


async def upsert_release(
    session: AsyncSession,
    *,
    project_id: int,
    version: str,
    branch: str,
    released_at: datetime | None,
    is_hotfix: bool,
    metadata: dict,
) -> None:
    """Stage one release row per project and branch.

    Metadata is deliberately left out of the conflict update so previously
    computed commits_since_tag and tag_on_main survive a failed git compare.
    """
    from sqlalchemy.dialects.postgresql import (  # noqa: PLC0415
        insert,
    )

    stmt = insert(Release).values(
        project_id=project_id,
        version=version,
        branch=branch,
        released_at=released_at,
        is_hotfix=is_hotfix,
        metadata_=metadata,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["project_id", "branch"],
        set_={
            "version": stmt.excluded.version,
            "released_at": stmt.excluded.released_at,
            "is_hotfix": stmt.excluded.is_hotfix,
        },
    )
    await session.execute(stmt)


async def fetch_release_metadata(
    session: AsyncSession, project_id: int, branch: str
) -> dict:
    """Return the stored metadata for a branch's release row, or an empty dict."""
    result = await session.execute(
        sa.select(Release.metadata_).where(
            Release.project_id == project_id,
            Release.branch == branch,
        )
    )
    return result.scalar_one_or_none() or {}


async def update_release_metadata(
    session: AsyncSession, project_id: int, branch: str, metadata: dict
) -> None:
    """Stage a metadata update for a branch's release row."""
    await session.execute(
        sa.update(Release)
        .where(Release.project_id == project_id, Release.branch == branch)
        .values(metadata_=metadata)
    )


async def reconcile_branches(
    session: AsyncSession,
    project_id: int,
    branches_to_track: list[str],
) -> None:
    """Record which tracked branches exist on GitHub as of this pass.

    Branches seen this pass are marked active. Previously tracked branches
    missing from GitHub are marked inactive and their dependency rows are
    deleted — dependency data is derived and re-collected if the branch
    returns. Release rows are deliberately kept: releases belong to tags,
    which survive branch deletion, so the history stays accurate.

    Stages changes on the session; the release phase's commit covers them.
    """
    from sqlalchemy import delete, update  # noqa: PLC0415
    from sqlalchemy.dialects.postgresql import insert  # noqa: PLC0415

    from craft_dashboard.models.dependency import Dependency  # noqa: PLC0415
    from craft_dashboard.models.project_branch import ProjectBranch  # noqa: PLC0415

    now = datetime.now(UTC)
    seen = set(branches_to_track)

    for branch in branches_to_track:
        stmt = insert(ProjectBranch).values(
            project_id=project_id,
            name=branch,
            is_active=True,
            last_seen=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["project_id", "name"],
            set_={"is_active": True, "last_seen": stmt.excluded.last_seen},
        )
        await session.execute(stmt)

    existing = set(
        await session.scalars(
            sa.select(ProjectBranch.name).where(ProjectBranch.project_id == project_id)
        )
    )
    for branch in existing - seen:
        await session.execute(
            update(ProjectBranch)
            .where(
                ProjectBranch.project_id == project_id,
                ProjectBranch.name == branch,
            )
            .values(is_active=False)
        )
        await session.execute(
            delete(Dependency).where(
                Dependency.project_id == project_id,
                Dependency.branch == branch,
            )
        )
