"""Shared test fixtures for craft-dashboard."""

import os
import pathlib

# Patch SQLite type compiler to treat pgvector's VECTOR as TEXT.
# Must happen before any SQLAlchemy metadata.create_all() call.
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler

if not hasattr(SQLiteTypeCompiler, "visit_JSONB"):
    SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"

if not hasattr(SQLiteTypeCompiler, "visit_VECTOR"):
    SQLiteTypeCompiler.visit_VECTOR = lambda self, type_, **kw: "TEXT"

import craft_dashboard
import pytest
from craft_dashboard._version import __version__
from craft_dashboard.dependencies import set_session_factory
from craft_dashboard.models.base import Base
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip e2e tests unless CRAFT_DASHBOARD_E2E=1 is set."""
    if os.environ.get("CRAFT_DASHBOARD_E2E") == "1":
        return
    skip_e2e = pytest.mark.skip(
        reason="set CRAFT_DASHBOARD_E2E=1 to run end-to-end tests"
    )
    for item in items:
        if item.get_closest_marker("e2e"):
            item.add_marker(skip_e2e)


def _skip_reason(report: pytest.TestReport) -> str:
    """Extract a skip's reason from its longrepr, whatever shape it has.

    Marker skips carry a ``(path, lineno, reason)`` tuple; runtime
    ``pytest.skip()`` calls carry a plain string. An empty or missing
    reason is reported as such — a skip with no reason is exactly the
    kind of silently-disabled test this summary exists to surface.
    """
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) >= 3:
        reason = str(longrepr[2])
    elif isinstance(longrepr, str):
        reason = longrepr
    elif longrepr is not None and hasattr(longrepr, "reason"):
        reason = str(longrepr.reason)
    else:
        reason = ""
    reason = reason.removeprefix("Skipped: ").strip()
    return reason or "(no reason given)"


def pytest_terminal_summary(terminalreporter, config) -> None:
    """Print skipped tests grouped by reason with counts.

    A bare "78 skipped" in the summary hides which tests are silently
    disabled; this makes every skip's reason visible at a glance, so a
    regression test that skips itself when its seed data is missing
    cannot hide inside the skip count.
    """
    skips = terminalreporter.stats.get("skipped", [])
    if not skips:
        return
    counts: dict[str, int] = {}
    for report in skips:
        reason = _skip_reason(report)
        counts[reason] = counts.get(reason, 0) + 1
    terminalreporter.write_sep("=", f"skip breakdown ({len(skips)} total)")
    for reason, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        terminalreporter.write_line(f"{count:4d}  {reason}")


@pytest.fixture
def fixtures_dir() -> pathlib.Path:
    """Path to test fixtures directory."""
    return pathlib.Path(__file__).parent / "fixtures"


@pytest.fixture
def project_main_module():
    """Return the package module used by packaging/version integration tests."""
    craft_dashboard.__version__ = __version__
    return craft_dashboard


async def _configure_sqlite_indexes(engine: AsyncEngine) -> None:
    """Restore SQLite compatibility for partial unique indexes used in tests."""
    async with engine.begin() as conn:
        await conn.execute(text("DROP INDEX IF EXISTS ix_llm_evaluations_latest_issue"))
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX ix_llm_evaluations_latest_issue "
                "ON llm_evaluations (issue_id) WHERE latest = 1"
            )
        )


@pytest.fixture
async def test_db_engine() -> AsyncEngine:
    """Create an in-memory SQLite database engine for testing."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _configure_sqlite_indexes(engine)

    yield engine

    await engine.dispose()


@pytest.fixture
async def test_db_session(test_db_engine: AsyncEngine) -> AsyncSession:
    """Create a test database session."""
    session_factory = async_sessionmaker(
        test_db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    set_session_factory(session_factory)

    async with session_factory() as session:
        yield session


@pytest.fixture
def zero_snapshot_counts() -> dict[str, int]:
    """The canonical all-zero snapshot-counts payload (empty-input contract).

    Shared by the unit and integration snapshot tests so adding a count field
    updates one expected shape, not one copy per file.
    """
    return {
        "open_issues": 0,
        "open_prs": 0,
        "open_issues_external": 0,
        "open_issues_internal": 0,
        "open_prs_external": 0,
        "open_prs_internal": 0,
        "open_issues_bots": 0,
        "open_prs_bots": 0,
        "open_bugs": 0,
        "median_issue_age": 0,
        "median_pr_age": 0,
        "nm_median_issue_age": 0,
        "nm_median_pr_age": 0,
        "median_issue_age_internal": 0,
        "median_pr_age_internal": 0,
        "median_issue_age_bots": 0,
        "median_pr_age_bots": 0,
        "median_age": 0,
        "nm_median_age": 0,
        "median_age_internal": 0,
        "median_age_bots": 0,
        "closed_issues": 0,
        "closed_prs": 0,
        "closed_issues_external": 0,
        "closed_issues_internal": 0,
        "closed_prs_external": 0,
        "closed_prs_internal": 0,
        "closed_issues_bots": 0,
        "closed_prs_bots": 0,
        "merged_prs": 0,
        "merged_prs_external": 0,
        "merged_prs_internal": 0,
        "merged_prs_bots": 0,
        "opened_issues": 0,
        "opened_prs": 0,
        "opened_issues_external": 0,
        "opened_issues_internal": 0,
        "opened_prs_external": 0,
        "opened_prs_internal": 0,
        "opened_issues_bots": 0,
        "opened_prs_bots": 0,
    }
