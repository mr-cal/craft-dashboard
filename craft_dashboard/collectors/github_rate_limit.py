"""GitHub API rate-limit budget checks and wait policy.

Split out of ``github.py`` so the quota I/O (``check_rate_limit``) and the
sleep-or-raise decision (``wait_for_rate_limit``) are separately testable
from the collection pass that consumes them.
"""

import logging
import time
from datetime import UTC, datetime
from typing import Literal, TypedDict, cast

from github import Github

from craft_dashboard.collectors import RateLimitError

logger = logging.getLogger(__name__)

_MAX_RATE_LIMIT_SLEEP_SECONDS = 180


class RateLimitStatus(TypedDict):
    """Snapshot of both REST (core) and GraphQL API rate-limit budgets."""

    core_remaining: int
    core_limit: int
    core_reset: datetime | None
    graphql_remaining: int
    graphql_limit: int
    graphql_reset: datetime | None


def check_rate_limit(gh: Github) -> RateLimitStatus:
    """Check GitHub REST (core) and GraphQL API rate limit status."""
    # get_rate_limit is deprecated and just forwards here.
    overview = gh.current_rate_limits.update()
    core = overview.resources.core
    gql_remaining = int(overview.resources.graphql.remaining)
    gql_limit = int(overview.resources.graphql.limit)
    gql_reset = cast(datetime | None, overview.resources.graphql.reset)

    # REST /rate_limit endpoint often lags behind actual GraphQL quota.
    # Query GraphQL rateLimit directly to obtain authoritative remaining/reset values.
    if hasattr(gh, "requester") and hasattr(gh.requester, "graphql_query"):
        try:
            _headers, res = gh.requester.graphql_query(
                "query { rateLimit { limit remaining resetAt } }", {}
            )
            if isinstance(res, dict):
                rl_data = res.get("data", {})
                if isinstance(rl_data, dict):
                    rl_block = rl_data.get("rateLimit", {})
                    if isinstance(rl_block, dict):
                        if "remaining" in rl_block and isinstance(
                            rl_block["remaining"], int
                        ):
                            gql_remaining = rl_block["remaining"]
                        if "limit" in rl_block and isinstance(rl_block["limit"], int):
                            gql_limit = rl_block["limit"]
                        if rl_block.get("resetAt") and isinstance(
                            rl_block["resetAt"], str
                        ):
                            gql_reset = datetime.fromisoformat(
                                rl_block["resetAt"].replace("Z", "+00:00")
                            )
        except Exception as exc:  # noqa: BLE001 - fallback to REST overview or headers on any GraphQL error
            headers = getattr(exc, "headers", None)
            if isinstance(headers, dict):
                raw_rem = headers.get("x-ratelimit-remaining")
                if isinstance(raw_rem, str | int) and str(raw_rem).isdigit():
                    gql_remaining = int(raw_rem)
                raw_lim = headers.get("x-ratelimit-limit")
                if isinstance(raw_lim, str | int) and str(raw_lim).isdigit():
                    gql_limit = int(raw_lim)
                raw_reset = headers.get("x-ratelimit-reset")
                if isinstance(raw_reset, str | int) and str(raw_reset).isdigit():
                    gql_reset = datetime.fromtimestamp(int(raw_reset), tz=UTC)

    return {
        "core_remaining": int(core.remaining),
        "core_limit": int(core.limit),
        "core_reset": cast(datetime | None, core.reset),
        "graphql_remaining": gql_remaining,
        "graphql_limit": gql_limit,
        "graphql_reset": gql_reset,
    }


def wait_for_rate_limit(
    quota: RateLimitStatus,
    resource: Literal["core", "graphql"] = "core",
    threshold: int | None = None,
) -> None:
    """Sleep until the given resource's rate limit resets, if nearly exhausted.

    Args:
        quota: The budget snapshot to act on (see ``check_rate_limit``).
        resource: Which budget to check — "core" for REST calls (e.g.
            repo.compare()), "graphql" for GraphQL queries.
        threshold: Sleep if remaining requests fall at or below this value.
            Defaults to 100 for core and 20 for graphql.

    """
    effective_threshold = (
        threshold if threshold is not None else (100 if resource == "core" else 20)
    )
    if resource == "core":
        remaining = quota["core_remaining"]
        limit = quota["core_limit"]
        reset_at = quota["core_reset"]
    else:
        remaining = quota["graphql_remaining"]
        limit = quota["graphql_limit"]
        reset_at = quota["graphql_reset"]

    if remaining >= effective_threshold:
        return

    if reset_at is None:
        raise RateLimitError(resource=resource, remaining=remaining, limit=limit)

    reset_time = reset_at.replace(tzinfo=UTC) if reset_at.tzinfo is None else reset_at
    sleep_seconds = max(0, int((reset_time - datetime.now(UTC)).total_seconds()))
    if sleep_seconds == 0:
        return

    if sleep_seconds > _MAX_RATE_LIMIT_SLEEP_SECONDS:
        raise RateLimitError(
            resource=resource,
            remaining=remaining,
            limit=limit,
            reset_at=reset_time,
        )

    logger.warning(
        "GitHub %s rate limit low (%d/%d remaining); sleeping for %ds until %s",
        resource,
        remaining,
        limit,
        sleep_seconds,
        reset_time.isoformat(),
    )
    time.sleep(sleep_seconds)
