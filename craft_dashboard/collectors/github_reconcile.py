"""Reconciliation of the stored open-issue set against GitHub's open set.

The open collection pass fetches only recently-updated items, so every older
open item looks "dropped" each pass and is re-queried here; that re-check is
what delivers the 10-minute open→closed/merged transition detection. Split
out of ``github.py`` so the pass orchestrator stays focused on fetching and
staging items.
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from craft_dashboard.collectors import github_issue_store as store
from craft_dashboard.collectors.github_graphql import fetch_issue_states
from craft_dashboard.llm.content_hash import compute_content_hash

if TYPE_CHECKING:
    from github.Requester import Requester
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Consecutive reconcile passes a number can be NOT_FOUND before the stored row
# is closed as deleted/transferred. Three passes ≈ 30 minutes of open passes.
_NOT_FOUND_CLOSE_THRESHOLD = 3


async def reconcile_dropped_open_items(
    requester: "Requester",
    org: str,
    repo_name: str,
    session: "AsyncSession",
    project_id: int,
    seen_open_external_ids: set[str],
    collection_run_id: int | None,
) -> int:
    """Close out issues that are stored as open but are gone from GitHub's open set.

    Args:
        requester: ``Github.requester`` — the authenticated GraphQL client.
        org: GitHub organization name.
        repo_name: Repository name (without org prefix).
        session: An async SQLAlchemy session.
        project_id: The database ID of the project.
        seen_open_external_ids: External IDs observed in this pass.
        collection_run_id: ID of the current collection run.

    Returns:
        The number of issues reconciled to a closed or merged state.

    """
    db_open_ids = await store.fetch_open_external_ids(session, project_id)
    missing_ids = db_open_ids - seen_open_external_ids
    if not missing_ids:
        return 0

    missing_numbers = [int(eid) for eid in missing_ids if eid.isdigit()]
    logger.info(
        "  %s/%s: reconciling %d dropped open items: %s",
        org,
        repo_name,
        len(missing_numbers),
        missing_numbers,
    )
    reconciled = await asyncio.to_thread(
        fetch_issue_states, requester, org, repo_name, missing_numbers
    )
    now_utc = datetime.now(UTC)
    count = 0
    for num, status in reconciled.items():
        raw_state = status["state"]
        if raw_state == "open":
            continue
        # Trust the raw state over merged_at: a field-level partial error
        # can null mergedAt while GitHub still reports MERGED, and the
        # old bool(merged_at) check wrote that as closed-unmerged.
        is_merged = raw_state == "merged"
        # mark_issue_closed requires a non-optional closed_at, so a
        # response with both timestamps nulled still has to produce one.
        closed_at = status["merged_at"] or status["closed_at"] or now_utc
        new_state = "merged" if is_merged else "closed"
        new_change_type = "merged" if is_merged else "closed"
        # Look up current issue fields to recompute content_hash and title for activity
        issue_row = await store.fetch_issue_content(session, project_id, str(num))
        curr_title = issue_row[0] if issue_row and issue_row[0] else ""
        new_content_hash = (
            compute_content_hash(
                curr_title,
                issue_row[1] if issue_row else None,
                new_state,
                issue_row[2] or [] if issue_row else [],
                comments=issue_row[3] or [] if issue_row else [],
                pr_details=issue_row[4] if issue_row else None,
            )
            if issue_row
            else None
        )
        await store.mark_issue_closed(
            session,
            project_id=project_id,
            external_id=str(num),
            state=new_state,
            closed_at=closed_at,
            content_hash=new_content_hash,
            last_fetched_at=now_utc,
            collection_run_id=collection_run_id,
        )
        # Record activity entry for issue closure/merge
        store.stage_issue_activity(
            session,
            project_id=project_id,
            issue_number=num,
            change_type=new_change_type,
            title=curr_title[:200],
            occurred_at=closed_at,
            collection_run_id=collection_run_id,
        )
        count += 1

    # Numbers GitHub cannot resolve at all (deleted, or transferred away):
    # bounded lifecycle so they stop looping through reconcile forever.
    # An unresolved alias is an alias-level NOT_FOUND — a live item's
    # alias resolves even when individual fields are nulled by a partial
    # error — so misses are consecutive by construction and need no
    # reset when the item happens to resolve.
    for num in missing_numbers:
        if num in reconciled:
            continue
        count += await reconcile_not_found(
            session, project_id, num, now_utc, collection_run_id
        )
    return count


async def reconcile_not_found(
    session: "AsyncSession",
    project_id: int,
    num: int,
    now_utc: datetime,
    collection_run_id: int | None,
) -> int:
    """Track a number GitHub cannot resolve; close it after N misses.

    Returns 1 when the row was closed this pass, else 0.
    """
    issue_row = await store.fetch_issue_content(session, project_id, str(num))
    if issue_row is None:
        return 0
    metadata = dict(issue_row[4] or {})
    miss_count = int(metadata.get("reconcile_not_found_count", 0)) + 1
    if miss_count < _NOT_FOUND_CLOSE_THRESHOLD:
        metadata["reconcile_not_found_count"] = miss_count
        await store.update_issue_metadata(
            session,
            project_id=project_id,
            external_id=str(num),
            metadata=metadata,
        )
        return 0
    # Threshold reached: treat the item as gone. Close it at its last
    # known activity so the time series stays truthful (no fake spike),
    # and drop the counter — the row leaves the open set for good.
    curr_title = issue_row[0] if issue_row[0] else ""
    closed_at = issue_row[5] or now_utc
    metadata.pop("reconcile_not_found_count", None)
    new_content_hash = compute_content_hash(
        curr_title,
        issue_row[1],
        "closed",
        issue_row[2] or [],
        comments=issue_row[3] or [],
        pr_details=issue_row[4],
    )
    await store.mark_issue_closed(
        session,
        project_id=project_id,
        external_id=str(num),
        state="closed",
        closed_at=closed_at,
        content_hash=new_content_hash,
        last_fetched_at=now_utc,
        collection_run_id=collection_run_id,
    )
    await store.update_issue_metadata(
        session,
        project_id=project_id,
        external_id=str(num),
        metadata=metadata,
    )
    store.stage_issue_activity(
        session,
        project_id=project_id,
        issue_number=num,
        change_type="closed",
        title=curr_title[:200],
        occurred_at=closed_at,
        collection_run_id=collection_run_id,
    )
    return 1
