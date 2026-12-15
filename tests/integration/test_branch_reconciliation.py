"""Integration tests for branch reconciliation against the GitHub branch list."""

from datetime import UTC, datetime

import pytest
from craft_dashboard.collectors.github_release_store import reconcile_branches
from craft_dashboard.models.dependency import Dependency
from craft_dashboard.models.project import Project
from craft_dashboard.models.project_branch import ProjectBranch
from craft_dashboard.models.release import Release
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed_tracked_branches(session: AsyncSession) -> Project:
    """Project with main + hotfix/9.2 tracked, deps on both, and a release."""
    project = Project(name="snapcraft", category="application", github_org="canonical")
    session.add(project)
    await session.flush()
    now = datetime.now(UTC)
    session.add_all(
        [
            ProjectBranch(
                project_id=project.id, name="main", is_active=True, last_seen=now
            ),
            ProjectBranch(
                project_id=project.id,
                name="hotfix/9.2",
                is_active=True,
                last_seen=now,
            ),
            Dependency(
                project_id=project.id,
                branch="main",
                dependency_name="craft-parts",
                version_spec=">=2.0",
                source_file="uv.lock",
                fetched_at=now,
            ),
            Dependency(
                project_id=project.id,
                branch="hotfix/9.2",
                dependency_name="craft-parts",
                version_spec=">=2.0",
                source_file="uv.lock",
                fetched_at=now,
            ),
            Release(
                project_id=project.id,
                version="9.2.1",
                branch="hotfix/9.2",
                released_at=now,
                is_hotfix=True,
                metadata_={},
            ),
        ]
    )
    await session.commit()
    return project


async def _dependency_branches(session: AsyncSession, project_id: int) -> set[str]:
    return set(
        await session.scalars(
            select(Dependency.branch).where(Dependency.project_id == project_id)
        )
    )


@pytest.mark.asyncio
async def test_marks_missing_branch_inactive_and_deletes_dependencies(
    test_db_session: AsyncSession,
) -> None:
    """A branch absent from GitHub stops being active and loses its deps."""
    project = await _seed_tracked_branches(test_db_session)

    await reconcile_branches(test_db_session, project.id, ["main"])
    await test_db_session.commit()

    stale = await test_db_session.scalar(
        select(ProjectBranch).where(ProjectBranch.name == "hotfix/9.2")
    )
    assert stale is not None
    assert stale.is_active is False
    assert await _dependency_branches(test_db_session, project.id) == {"main"}


@pytest.mark.asyncio
async def test_keeps_release_rows_for_deleted_branch(
    test_db_session: AsyncSession,
) -> None:
    """Releases belong to tags, which survive branch deletion."""
    project = await _seed_tracked_branches(test_db_session)

    await reconcile_branches(test_db_session, project.id, ["main"])
    await test_db_session.commit()

    release = await test_db_session.scalar(
        select(Release).where(Release.branch == "hotfix/9.2")
    )
    assert release is not None
    assert release.version == "9.2.1"


@pytest.mark.asyncio
async def test_reactivates_returning_branch(test_db_session: AsyncSession) -> None:
    """A branch deleted and re-pushed flips back to active."""
    project = await _seed_tracked_branches(test_db_session)
    await reconcile_branches(test_db_session, project.id, ["main"])
    await test_db_session.commit()

    await reconcile_branches(test_db_session, project.id, ["main", "hotfix/9.2"])
    await test_db_session.commit()

    returning = await test_db_session.scalar(
        select(ProjectBranch).where(ProjectBranch.name == "hotfix/9.2")
    )
    assert returning is not None
    assert returning.is_active is True


@pytest.mark.asyncio
async def test_first_run_creates_registry_rows(test_db_session: AsyncSession) -> None:
    """The first pass registers every tracked branch as active."""
    project = Project(name="rockcraft", category="application", github_org="canonical")
    test_db_session.add(project)
    await test_db_session.commit()

    await reconcile_branches(test_db_session, project.id, ["main", "hotfix/1.15"])
    await test_db_session.commit()

    names = set(
        await test_db_session.scalars(
            select(ProjectBranch.name).where(ProjectBranch.project_id == project.id)
        )
    )
    assert names == {"main", "hotfix/1.15"}
