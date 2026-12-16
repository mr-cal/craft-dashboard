"""Property/invariant tests for the snapshot counters.

Exact-value tests pin specific payloads; these tests generate random
issue sets and assert the structural rules that must hold for *any*
input: non-negative counts, series identities recomputed independently
from the input, median bounds, and the backfill/live equivalence the
unified counting machinery exists to guarantee. Invariants survive
algorithm changes that exact-value pinning would break.

Generated data is consistent by construction (created ≤ today, closed
never before creation, ``state`` matches ``closed_at``) so the two
counting paths see the same reality — the equivalence under test is
current-state counting vs. point-in-time date reconstruction, not data
repair.
"""

from datetime import UTC, date, datetime, time, timedelta

from craft_dashboard.collectors.snapshots import compute_snapshot_counts
from hypothesis import given, settings
from hypothesis import strategies as st
from scripts.backfill_snapshots import compute_snapshot_for_date

from tests.factories import make_snapshot_issue

_TODAY = date(2024, 6, 15)
_AUTHORS = ["alice", "bob", "carol", "dave"]


@st.composite
def _scenario(draw):
    """Draw a random issue set plus a consistent author config.

    Returns ``(issues, maintainers, bots)`` where *issues* are plain
    specs (dicts) for the live counter; tests derive the ORM rows for
    the backfill path from the same specs.
    """
    maintainers = frozenset(
        draw(st.lists(st.sampled_from(_AUTHORS), max_size=2, unique=True))
    )
    bot_pool = [a for a in _AUTHORS if a not in maintainers]
    bots = frozenset(draw(st.lists(st.sampled_from(bot_pool), max_size=2, unique=True)))

    issues: list[dict] = []
    for _ in range(draw(st.integers(min_value=0, max_value=12))):
        issue_type = draw(st.sampled_from(["issue", "pull_request"]))
        created_days_ago = draw(st.integers(min_value=0, max_value=400))
        states = (
            ["open", "closed", "merged"]
            if issue_type == "pull_request"
            else [
                "open",
                "closed",
            ]
        )
        state = draw(st.sampled_from(states))
        closed_days_ago = (
            None
            if state == "open"
            # Closed on or before today, never before creation.
            else draw(st.integers(min_value=0, max_value=created_days_ago))
        )
        author = draw(st.sampled_from(_AUTHORS))
        # Times of day vary: the calendar-day median rule is what keeps
        # afternoon creations a full day old.
        created_at = datetime.combine(
            _TODAY - timedelta(days=created_days_ago),
            time(
                hour=draw(st.integers(min_value=0, max_value=23)),
                minute=draw(st.integers(min_value=0, max_value=59)),
            ),
            tzinfo=UTC,
        )
        closed_at = (
            None
            if closed_days_ago is None
            else datetime.combine(
                _TODAY - timedelta(days=closed_days_ago), time(12), tzinfo=UTC
            )
        )
        issues.append(
            {
                "issue_type": issue_type,
                "state": state,
                "author": author,
                "author_is_bot": draw(st.booleans()),
                "labels": ["bug"] if draw(st.booleans()) else [],
                "created_at": created_at,
                "closed_at": closed_at,
            }
        )
    return issues, maintainers, bots


def _live_counts(issues: list[dict], maintainers, bots) -> dict:
    return compute_snapshot_counts(issues, maintainers, today=_TODAY, bots=bots)


def _backfill_counts(issues: list[dict], maintainers, bots) -> dict:
    # The persisted author flags must reflect the same classification
    # inputs the live path derives from config, so both paths see the
    # same reality.
    rows = [
        make_snapshot_issue(
            external_id=f"prop-{i}",
            issue_type=spec["issue_type"],
            state=spec["state"],
            author=spec["author"],
            author_is_bot=spec["author_is_bot"] or spec["author"] in bots,
            labels=spec["labels"],
            created_at=spec["created_at"],
            closed_at=spec["closed_at"],
            author_is_maintainer=spec["author"] in maintainers,
        )
        for i, spec in enumerate(issues)
    ]
    return compute_snapshot_for_date(rows, _TODAY, maintainers, bots)


@settings(deadline=None)
@given(_scenario())
def test_backfill_and_live_paths_agree_on_random_data(
    scenario,
) -> None:
    """Point-in-time reconstruction must equal current-state counting.

    The crown-jewel invariant: the backfill script and the live counter
    share one machinery, so for consistent data dated today they must
    produce identical payloads. This is the drift class that put a
    one-day discontinuity in the trends chart.
    """
    issues, maintainers, bots = scenario
    assert _backfill_counts(issues, maintainers, bots) == _live_counts(
        issues, maintainers, bots
    )


@settings(deadline=None)
@given(_scenario())
def test_all_counts_are_non_negative(scenario) -> None:
    issues, maintainers, bots = scenario
    counts = _live_counts(issues, maintainers, bots)
    assert all(value >= 0 for value in counts.values())


@settings(deadline=None)
@given(_scenario())
def test_series_identities_recomputed_from_input(scenario) -> None:
    """Open/closed/opened/merged series must match independent recount."""
    issues, maintainers, bots = scenario
    counts = _live_counts(issues, maintainers, bots)

    assert counts["open_issues"] == sum(
        1 for i in issues if i["state"] == "open" and i["issue_type"] == "issue"
    )
    assert counts["open_prs"] == sum(
        1 for i in issues if i["state"] == "open" and i["issue_type"] == "pull_request"
    )
    assert counts["closed_issues"] == sum(
        1
        for i in issues
        if i["issue_type"] == "issue"
        and i["state"] in ("closed", "merged")
        and i["closed_at"].date() == _TODAY
    )
    assert counts["opened_issues"] == sum(
        1
        for i in issues
        if i["issue_type"] == "issue" and i["created_at"].date() == _TODAY
    )
    assert counts["opened_prs"] == sum(
        1
        for i in issues
        if i["issue_type"] == "pull_request" and i["created_at"].date() == _TODAY
    )
    assert counts["merged_prs"] == sum(
        1
        for i in issues
        if i["issue_type"] == "pull_request"
        and i["state"] == "merged"
        and i["closed_at"].date() == _TODAY
    )
    assert counts["open_bugs"] == sum(
        1
        for i in issues
        if i["state"] == "open" and i["issue_type"] == "issue" and "bug" in i["labels"]
    )


@settings(deadline=None)
@given(_scenario())
def test_author_group_splits_never_exceed_their_totals(scenario) -> None:
    """external + internal + bots >= total; each group <= total.

    A maintainer who is also a bot lands in two groups, so the split is
    an inequality — but a group ever exceeding its total, or a negative
    remainder, means a counting bug.
    """
    issues, maintainers, bots = scenario
    counts = _live_counts(issues, maintainers, bots)
    for total_key, group_keys in [
        (
            "open_issues",
            ("open_issues_external", "open_issues_internal", "open_issues_bots"),
        ),
        (
            "closed_prs",
            ("closed_prs_external", "closed_prs_internal", "closed_prs_bots"),
        ),
        (
            "opened_issues",
            ("opened_issues_external", "opened_issues_internal", "opened_issues_bots"),
        ),
    ]:
        total = counts[total_key]
        groups = [counts[k] for k in group_keys]
        assert sum(groups) >= total
        assert all(g <= total for g in groups)


@settings(deadline=None)
@given(_scenario())
def test_medians_are_bounded_integers(scenario) -> None:
    """Median ages are integers within [0, max open-item age].

    Any bucket's median cannot exceed the oldest open item's age, and an
    empty bucket is 0 — catching sign errors and unit drift without
    pinning exact values.
    """
    issues, maintainers, bots = scenario
    counts = _live_counts(issues, maintainers, bots)
    open_ages = [
        (_TODAY - i["created_at"].date()).days for i in issues if i["state"] == "open"
    ]
    max_age = max(open_ages) if open_ages else 0
    for key, value in counts.items():
        if key.startswith(("median", "nm_median")):
            assert isinstance(value, int)
            assert 0 <= value <= max_age
