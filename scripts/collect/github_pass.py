"""GitHub collection pass: dependencies, releases, and issues per project."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from craft_dashboard.collectors import RateLimitError
from craft_dashboard.collectors.ci_collector import CIFailureCollector
from craft_dashboard.collectors.dependencies import DependencyCollector
from craft_dashboard.collectors.github import GitHubCollector
from craft_dashboard.collectors.scheduler import (
    is_due_for_refresh,
    record_open_poll_success,
    record_refresh_error,
    update_refresh_schedule,
)
from craft_dashboard.collectors.snapshots import generate_snapshot
from craft_dashboard.models.refresh_schedule import RefreshSchedule
from craft_dashboard.settings import Settings
from github import GithubException
from sqlalchemy import select

from scripts.collect.projects import (
    _get_collection_watermark,
    _get_or_create_project,
    _upsert_collection_watermark,
)
from scripts.collect.reporting import (
    CollectionStats,
    _format_duration,
    _summarize_exception,
)
from scripts.collect.retry import _retry_github

logger = logging.getLogger(__name__)


def _get_dep_branches(
    dep_collector: "DependencyCollector",
    project_name: str,
    hotfix_min_version: str | None,
) -> list[str]:
    """Return the list of branches to collect dependencies for.

    Always includes ``"main"``.  Also discovers ``hotfix/*`` branches and keeps
    only the latest one per major version, subject to ``hotfix_min_version``.

    Args:
        dep_collector: A DependencyCollector instance (holds the GitHub client).
        project_name: Repository name within the configured org.
        hotfix_min_version: Minimum version string for hotfix branches (e.g.
            ``"3.0.0"``).  Hotfix branches whose base version is older than
            this are excluded.  Pass ``None`` to include all hotfix branches.

    Returns:
        Sorted list of branch names starting with ``"main"``.

    """
    from packaging.version import InvalidVersion, Version

    branches = ["main"]
    try:
        repo = dep_collector.gh.get_repo(f"{dep_collector.org}/{project_name}")
        all_branches = [b.name for b in repo.get_branches()]
        hotfix_branches = [b for b in all_branches if b.startswith("hotfix/")]

        # Keep the latest hotfix branch per major version.
        latest_per_major: dict[int, tuple[Version, str]] = {}
        for branch_name in hotfix_branches:
            ver_str = branch_name.split("/", 1)[1]
            try:
                ver = Version(ver_str)
            except InvalidVersion:
                continue
            if hotfix_min_version:
                try:
                    if ver < Version(hotfix_min_version):
                        continue
                except InvalidVersion:
                    logger.debug(
                        "Could not compare hotfix minimum version %r",
                        hotfix_min_version,
                        exc_info=True,
                    )
            major = ver.major
            if major not in latest_per_major or ver > latest_per_major[major][0]:
                latest_per_major[major] = (ver, branch_name)

        branches += sorted(b for _, b in latest_per_major.values())
    except Exception:  # noqa: BLE001 - one project's branch listing must not abort the run
        logger.warning("Could not list branches for %s", project_name, exc_info=True)
    return branches


def _check_initial_rate_limit(collector: GitHubCollector) -> None:
    """Log the starting API quota and refuse to start with an exhausted one."""
    rate_limit = collector.check_rate_limit()
    core_rem = int(rate_limit.get("core_remaining", 5000))
    core_lim = int(rate_limit.get("core_limit", 5000))
    core_res = rate_limit.get("core_reset")
    gql_rem = int(rate_limit.get("graphql_remaining", 5000))
    gql_lim = int(rate_limit.get("graphql_limit", 5000))
    gql_res = rate_limit.get("graphql_reset")

    logger.info(
        "GitHub API quota: REST %d/%d (resets %s), GraphQL %d/%d (resets %s)",
        core_rem,
        core_lim,
        core_res,
        gql_rem,
        gql_lim,
        gql_res,
    )
    collector.wait_for_rate_limit(resource="core")
    collector.wait_for_rate_limit(resource="graphql")


async def _log_rate_limit_after_project(
    collector: GitHubCollector,
    project_name: str,
) -> None:
    """Log the remaining API quota and wait it out if it is running low."""
    try:
        rate_limit = await _retry_github(
            lambda: asyncio.to_thread(collector.check_rate_limit),
            f"check_rate_limit after {project_name}",
        )
    except GithubException as exc:
        logger.warning(
            "Could not check GitHub rate limit after %s: %s",
            project_name,
            _summarize_exception(exc),
        )
        return

    core_rem = int(rate_limit.get("core_remaining", 5000))
    core_lim = int(rate_limit.get("core_limit", 5000))
    gql_rem = int(rate_limit.get("graphql_remaining", 5000))
    gql_lim = int(rate_limit.get("graphql_limit", 5000))

    logger.info(
        "GitHub API quota after %s: REST %d/%d, GraphQL %d/%d",
        project_name,
        core_rem,
        core_lim,
        gql_rem,
        gql_lim,
    )
    await asyncio.to_thread(collector.wait_for_rate_limit, resource="core")
    await asyncio.to_thread(collector.wait_for_rate_limit, resource="graphql")


async def _collect_project_dependencies(
    settings: Settings,
    config: object,
    project_name: str,
    project_id: int,
    session: object,
) -> bool:
    """Collect one project's dependencies, independent of the refresh schedule.

    Returns True when the phase completed, False when it failed.
    """
    dep_collector = DependencyCollector(
        token=settings.github_token,
        org="canonical",
        craft_libraries=config.craft_libraries,
    )
    try:
        dep_started_at = time.monotonic()
        branches = _get_dep_branches(
            dep_collector,
            project_name,
            config.hotfix_min_versions.get(project_name),
        )
        dependency_count = await dep_collector.collect_dependencies(
            project_name,
            project_id,
            branches,
            session,
        )
        logger.info(
            "  canonical/%s: dependencies collected (%d dependencies) in %s",
            project_name,
            dependency_count,
            _format_duration(time.monotonic() - dep_started_at),
        )
    except RateLimitError:
        raise
    except Exception:  # noqa: BLE001 - per-project isolation; other projects still collect
        logger.warning(
            "Failed to collect dependencies for %s",
            project_name,
            exc_info=True,
        )
        return False
    else:
        return True


async def _collect_project_releases(
    collector: GitHubCollector,
    project_name: str,
    project_id: int,
    session: object,
) -> bool:
    """Collect one project's releases, independent of the refresh schedule.

    Returns True when the phase completed, False when it failed.
    """
    try:
        releases_started_at = time.monotonic()
        release_count = await _retry_github(
            lambda _pn=project_name, _pid=project_id, _s=session: (
                collector.collect_releases(
                    _pn,
                    _pid,
                    _s,
                )
            ),
            f"collect_releases({project_name})",
        )
        logger.info(
            "  canonical/%s: releases collected (%d branches) in %s",
            project_name,
            release_count,
            _format_duration(time.monotonic() - releases_started_at),
        )
    except RateLimitError:
        raise
    except Exception:  # noqa: BLE001 - per-project isolation; other projects still collect
        logger.warning(
            "Failed to collect releases for %s",
            project_name,
            exc_info=True,
        )
        return False
    else:
        return True


async def _collect_project_ci(
    ci_collector: "CIFailureCollector",
    config: object,
    project_name: str,
    project_id: int,
    session: object,
) -> bool:
    """Collect one project's CI failure data, independent of the refresh schedule.

    Returns True when the phase completed, False when it failed.

    Excluded repos skip collection entirely rather than recording an empty
    pass, mirroring how hide-prs/hide-releases are plain display filters but
    this is a collection-time skip -- there is nothing to backfill later for
    an excluded repo.
    """
    ci_config = getattr(config, "ci", None)
    exclude_repos = getattr(ci_config, "exclude_repos", [])
    include_fork_prs = getattr(ci_config, "include_fork_prs", [])
    if project_name in exclude_repos:
        return True
    try:
        ci_started_at = time.monotonic()
        failure_count = await _retry_github(
            lambda _pn=project_name, _pid=project_id, _s=session: ci_collector.collect(
                _pn,
                _pid,
                _s,
                include_fork_prs=_pn in include_fork_prs,
            ),
            f"collect_ci_failures({project_name})",
        )
        logger.info(
            "  canonical/%s: CI failures collected (%d) in %s",
            project_name,
            failure_count,
            _format_duration(time.monotonic() - ci_started_at),
        )
    except RateLimitError:
        raise
    except Exception:  # noqa: BLE001 - per-project isolation; other projects still collect
        logger.warning(
            "Failed to collect CI failures for %s",
            project_name,
            exc_info=True,
        )
        return False
    else:
        return True


async def _run_phase_when_due(
    session: object,
    project_id: int,
    project_name: str,
    watermark_source: str,
    interval_hours: int,
    force: bool,
    phase_name: str,
    run: Callable[[], Awaitable[bool]],
) -> None:
    """Run an auxiliary collection phase when its watermark interval elapsed.

    Dependencies, releases, and CI failures change slowly relative to open
    issues, so the frequent open pass skips these phases until
    ``interval_hours`` have passed since the phase last succeeded for the
    project. ``force`` bypasses the gate: full refreshes always collect every
    phase.

    ``run`` must return True when the phase completed; only then is the phase
    watermark advanced, so a failed phase is retried on the next pass.
    """
    last = await _get_collection_watermark(session, project_id, watermark_source)
    if (
        not force
        and last is not None
        and datetime.now(UTC) - last < timedelta(hours=interval_hours)
    ):
        logger.debug(
            "  canonical/%s: %s not due (last collected %s)",
            project_name,
            phase_name,
            last.isoformat(),
        )
        return
    if not await run():
        # A failed phase can leave this shared session's transaction aborted
        # (e.g. a DataError on one oversized row); without a rollback, every
        # later phase on the session fails with InFailedSQLTransactionError.
        await session.rollback()
        return
    await _upsert_collection_watermark(session, project_id, watermark_source)


async def _collect_open_issues(
    collector: GitHubCollector,
    config: object,
    session: object,
    session_factory: object,
    project_name: str,
    project_id: int,
    stats: CollectionStats,
    bots: set[str],
    limit: int,
    collection_run_id: int | None,
) -> None:
    """Run the open-issue pass for one project.

    The open-issue watermark is advanced only once the whole pass — issue
    collection and snapshot generation — has succeeded.
    """
    try:
        open_started_at = time.monotonic()
        open_collection_started_at = datetime.now(UTC)
        open_watermark = await _get_collection_watermark(
            session, project_id, "github_issues_open"
        )
        open_collected = await _retry_github(
            lambda _pn=project_name, _pid=project_id, _s=session, _w=open_watermark: (
                collector.collect_issues(
                    _pn,
                    _pid,
                    _s,
                    limit=limit,
                    state="open",
                    since=_w,
                    collection_run_id=collection_run_id,
                )
            ),
            f"collect_issues(open, {project_name})",
        )
        stats.issues_collected += open_collected
        logger.info(
            "  canonical/%s: open issues collected (%d) in %s",
            project_name,
            open_collected,
            _format_duration(time.monotonic() - open_started_at),
        )
        await _upsert_collection_watermark(
            session,
            project_id,
            "github_issues_open",
            open_collection_started_at,
        )

        snapshot_started_at = time.monotonic()
        await generate_snapshot(
            project_id,
            session,
            set(config.maintainers),
            bots=bots,
            filtered_issue_ids=set(config.filtered_issues.get(project_name, []))
            or None,
        )
        logger.info(
            "  Generated snapshot for %s in %s",
            project_name,
            _format_duration(time.monotonic() - snapshot_started_at),
        )
        async with session_factory() as ok_session:
            await record_open_poll_success(
                project_id,
                "github",
                ok_session,
                issues_collected=open_collected,
            )
    except RateLimitError:
        raise
    except Exception as exc:
        logger.exception("Failed to collect open GitHub issues for %s", project_name)
        # _collect_one reuses this session afterwards; an aborted transaction
        # here would poison its next query.
        await session.rollback()
        error_summary = _summarize_exception(exc)
        stats.errors.append({"project": project_name, "error": error_summary})
        async with session_factory() as err_session:
            await record_refresh_error(
                project_id,
                "github",
                error_summary,
                err_session,
                kind="open_poll",
            )


async def _is_full_pass_due(
    session: object,
    project_name: str,
    project_id: int,
    project_started_at: float,
    mode: str,
    force_schedule: bool,
) -> bool:
    """Return whether the schedule-gated full pass should run for this project."""
    result = await session.execute(
        select(RefreshSchedule.next_refresh_at).where(
            RefreshSchedule.project_id == project_id,
            RefreshSchedule.source == "github",
        )
    )
    next_refresh = result.scalar_one_or_none()

    if mode == "full" and not force_schedule and not is_due_for_refresh(next_refresh):
        logger.info("Skipping %s (not due for full refresh)", project_name)
        logger.info(
            "Completed GitHub data for %s in %s (full refresh skipped)",
            project_name,
            _format_duration(time.monotonic() - project_started_at),
        )
        return False
    return True


async def _collect_all_issues(
    collector: GitHubCollector,
    settings: Settings,
    config: object,
    session: object,
    session_factory: object,
    project_name: str,
    project_id: int,
    project_started_at: float,
    stats: CollectionStats,
    bots: set[str],
    limit: int,
    collection_run_id: int | None,
    full_refresh: bool,
) -> None:
    """Run the open-plus-closed pass for one project.

    The ``github`` watermark and the refresh schedule are advanced only once
    issue collection and snapshot generation have both succeeded.
    """
    watermark = (
        None
        if full_refresh
        else await _get_collection_watermark(session, project_id, "github")
    )
    is_full = full_refresh or (watermark is None)
    if full_refresh:
        logger.info("  canonical/%s: full collection requested", project_name)
    elif watermark is not None:
        logger.info(
            "  canonical/%s: incremental collection since %s",
            project_name,
            watermark.isoformat(),
        )
    else:
        logger.info(
            "  canonical/%s: full collection (no watermark found)",
            project_name,
        )

    try:
        issues_started_at = time.monotonic()
        issues_collected = await _retry_github(
            lambda _pn=project_name, _pid=project_id, _s=session, _w=watermark, _f=is_full: (
                collector.collect_issues(
                    _pn,
                    _pid,
                    _s,
                    limit=limit,
                    refresh_age_days=settings.refresh_age_days,
                    since=_w,
                    collection_run_id=collection_run_id,
                    state="full" if _f else "all",
                )
            ),
            f"collect_issues({'full' if is_full else 'all'}, {project_name})",
        )
        stats.issues_collected += issues_collected
        logger.info(
            "  canonical/%s: issues collection completed in %s (%d issues collected)",
            project_name,
            _format_duration(time.monotonic() - issues_started_at),
            issues_collected,
        )

        snapshot_started_at = time.monotonic()
        await generate_snapshot(
            project_id,
            session,
            set(config.maintainers),
            bots=bots,
            filtered_issue_ids=set(config.filtered_issues.get(project_name, []))
            or None,
        )
        logger.info(
            "  Generated snapshot for %s in %s",
            project_name,
            _format_duration(time.monotonic() - snapshot_started_at),
        )

        await update_refresh_schedule(
            project_id,
            "github",
            config.refresh_interval_days,
            session,
            duration_seconds=time.monotonic() - project_started_at,
            issues_collected=issues_collected,
        )
        await _upsert_collection_watermark(session, project_id, "github")
        logger.info(
            "Completed GitHub data for %s in %s",
            project_name,
            _format_duration(time.monotonic() - project_started_at),
        )
    except RateLimitError:
        raise
    except Exception as exc:
        logger.exception("Failed to collect GitHub data for %s", project_name)
        # _collect_one reuses this session afterwards; an aborted transaction
        # here would poison its next query.
        await session.rollback()
        error_summary = _summarize_exception(exc)
        stats.errors.append({"project": project_name, "error": error_summary})
        async with session_factory() as err_session:
            await record_refresh_error(project_id, "github", error_summary, err_session)


async def _collect_github(
    settings: Settings,
    config: object,
    session_factory: object,
    limit: int = 0,
    projects: list[str] | None = None,
    run_started_at: float | None = None,
    full_refresh: bool = False,
    force_schedule: bool = False,
    collection_run_id: int | None = None,
    mode: str = "open",
) -> CollectionStats:
    """Run GitHub data collection for all projects.

    Args:
        settings: Application settings.
        config: Dashboard configuration.
        session_factory: Async session factory.
        limit: Max issues per repository (0 = all).
        projects: Project names to collect; None means all configured.
        run_started_at: Monotonic start time for elapsed logging.
        full_refresh: If True, ignore watermarks for closed-issue pass.
        force_schedule: If True, ignore per-project schedule for closed pass.
        collection_run_id: ID of the active collection run.
        mode: Collection mode — "open" collects open issues for every project
            on every run (no schedule gate), with the dependencies/releases/CI
            phases gated on their own per-phase watermark intervals; "full"
            collects all issues (open + closed) per the per-project refresh
            schedule; "all" forces a full collection for every project
            regardless of schedule.

    """
    collector = GitHubCollector(
        token=settings.github_token,
        org="canonical",
        maintainers=config.maintainers,
    )
    ci_collector = CIFailureCollector(token=settings.github_token, org="canonical")
    stats = CollectionStats()
    bots = set(getattr(config, "bots", []))
    await asyncio.to_thread(_check_initial_rate_limit, collector)

    project_list = projects if projects else config.craft_projects
    concurrency = max(1, settings.collect_project_concurrency)
    semaphore = asyncio.Semaphore(concurrency)
    # Set on the first RateLimitError: tasks that have not started a project
    # yet skip it, so a halt never starts new work.
    halt = asyncio.Event()

    async def _collect_one(i: int, project_name: str) -> None:
        """Collect one project, bounded by the project semaphore."""
        async with semaphore:
            if halt.is_set():
                return
            try:
                async with session_factory() as session:
                    category = (
                        "application"
                        if project_name in config.craft_applications
                        else (
                            "library"
                            if project_name in config.craft_libraries
                            else "other"
                        )
                    )
                    project_id = await _get_or_create_project(
                        session, project_name, category, i
                    )
                    stats.projects_processed.add(project_name)
                    project_started_at = time.monotonic()
                    elapsed = ""
                    if run_started_at is not None:
                        elapsed = f" (elapsed: {_format_duration(time.monotonic() - run_started_at)})"

                    logger.info(
                        "Collecting GitHub data for %s%s", project_name, elapsed
                    )

                    # Dependencies, releases, and CI change slowly relative to
                    # open issues; gate them on per-phase watermarks
                    # ("github:deps"/"github:releases"/"github:ci") so the
                    # frequent pass mostly fetches issues. Full refreshes
                    # (rotation, --mode all) always collect every phase.
                    force_phases = full_refresh or mode == "all"
                    await _run_phase_when_due(
                        session,
                        project_id,
                        project_name,
                        "github:deps",
                        settings.collect_dependencies_interval_hours,
                        force_phases,
                        "dependencies",
                        lambda _pn=project_name, _pid=project_id, _s=session: (
                            _collect_project_dependencies(
                                settings, config, _pn, _pid, _s
                            )
                        ),
                    )
                    await _run_phase_when_due(
                        session,
                        project_id,
                        project_name,
                        "github:releases",
                        settings.collect_releases_interval_hours,
                        force_phases,
                        "releases",
                        lambda _pn=project_name, _pid=project_id, _s=session: (
                            _collect_project_releases(collector, _pn, _pid, _s)
                        ),
                    )
                    await _run_phase_when_due(
                        session,
                        project_id,
                        project_name,
                        "github:ci",
                        settings.collect_ci_interval_hours,
                        force_phases,
                        "CI failures",
                        lambda _pn=project_name, _pid=project_id, _s=session: (
                            _collect_project_ci(ci_collector, config, _pn, _pid, _s)
                        ),
                    )

                    # Phase A — open issues, in every mode but "full". "open"
                    # stops here; "all" continues into the full pass below.
                    if mode != "full":
                        await _collect_open_issues(
                            collector,
                            config,
                            session,
                            session_factory,
                            project_name,
                            project_id,
                            stats,
                            bots,
                            limit,
                            collection_run_id,
                        )
                        if mode == "open":
                            logger.info(
                                "Completed GitHub open-issue collection for %s in %s",
                                project_name,
                                _format_duration(time.monotonic() - project_started_at),
                            )
                            await _log_rate_limit_after_project(collector, project_name)
                            await asyncio.sleep(1)
                            return

                    # Phase B — open plus closed, gated by the refresh schedule
                    # in "full" mode and forced in "all" mode.
                    if not await _is_full_pass_due(
                        session,
                        project_name,
                        project_id,
                        project_started_at,
                        mode,
                        force_schedule,
                    ):
                        return

                    await _collect_all_issues(
                        collector,
                        settings,
                        config,
                        session,
                        session_factory,
                        project_name,
                        project_id,
                        project_started_at,
                        stats,
                        bots,
                        limit,
                        collection_run_id,
                        full_refresh,
                    )

                    await _log_rate_limit_after_project(collector, project_name)

                    # Avoid GitHub secondary rate limits between repos
                    await asyncio.sleep(1)
            except RateLimitError:
                halt.set()
                raise

    # Projects run concurrently (bounded by the semaphore); the sync
    # PyGithub/GraphQL page fetches run in worker threads inside the
    # collectors, so the event loop stays responsive while HTTP is in flight.
    tasks = [
        asyncio.create_task(_collect_one(i, project_name))
        for i, project_name in enumerate(project_list)
    ]
    try:
        await asyncio.gather(*tasks)
    except RateLimitError as exc:
        logger.warning(
            "GitHub rate limit exhausted: %s; stopping collection pass",
            exc,
        )
        stats.errors.append({"source": "github", "error": str(exc)})
    finally:
        # Drain remaining tasks: un-started ones bail on the halt flag; cancel
        # anything still in flight. Cancelling finished tasks is a no-op.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return stats
