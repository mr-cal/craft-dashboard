#!/usr/bin/env python3
"""One-off repair for issue/PR states mislabeled by the reconcile pass.

The reconcile path used to write ``state="closed"`` for PRs GitHub reported
as merged whenever a partial GraphQL error nulled ``mergedAt`` (the raw state
was flattened before the caller saw it). Those rows are permanently wrong:
``last_fetched_at`` was set to the merge instant, so the ``updated_at`` skip
never re-fetches them. This script re-verifies the affected populations
against GitHub and flips them:

- stored **open** items whose GitHub state is merged/closed → transition,
- stored **open** items GitHub cannot resolve (deleted/transferred) → close
  at the row's last known activity,
- stored **closed** PRs GitHub says are merged → rewrite to ``merged``.

Every state flip recomputes ``content_hash`` (so the eval queue re-evaluates
the row) and stages an ``IssueActivity`` row so the detail page's update
history tells the true story.

Report-only by default: an accidental run changes nothing. Writes require
``--apply``.

Usage (on the VPS, inside the app container):
    python3 scripts/repair_github_states.py            # report only
    python3 scripts/repair_github_states.py --apply    # write changes
    python3 scripts/repair_github_states.py --apply --project charmcraft
"""

import argparse
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from github.Requester import Requester
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from craft_dashboard.collectors.github_graphql import fetch_issue_states
from craft_dashboard.llm.content_hash import compute_content_hash
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.project import Project
from craft_dashboard.settings import Settings

#: Pause between repos so the GraphQL budget drains gradually; _graphql_query
#: already sleeps until reset on a 403, this is just politeness.
_REPO_PAUSE_SECONDS = 1.0

#: Metadata key the reconcile's bounded NOT_FOUND lifecycle writes.
_NOT_FOUND_COUNT_KEY = "reconcile_not_found_count"


@dataclass
class RepairPlan:
    """One planned state flip for a stored issue row."""

    issue: Issue
    action: str  # "transition" | "close_not_found" | "mark_merged"
    new_state: str
    closed_at: datetime
    change_type: str


def plan_open_item(issue: Issue, status: dict[str, Any] | None) -> RepairPlan | None:
    """Plan the repair for a stored-open item given GitHub's verdict.

    ``status`` is None when GitHub could not resolve the number at all
    (deleted or transferred away): close the row at its last known activity
    so the time series stays truthful.
    """
    if status is None:
        return RepairPlan(
            issue=issue,
            action="close_not_found",
            new_state="closed",
            closed_at=issue.updated_at or datetime.now(UTC),
            change_type="closed",
        )
    github_state = status.get("state")
    if github_state not in ("merged", "closed"):
        return None
    closed_at = (
        status.get("merged_at")
        or status.get("closed_at")
        or issue.updated_at
        or datetime.now(UTC)
    )
    return RepairPlan(
        issue=issue,
        action="transition",
        new_state=github_state,
        closed_at=closed_at,
        change_type=github_state,
    )


def plan_closed_pr(issue: Issue, status: dict[str, Any] | None) -> RepairPlan | None:
    """Plan the repair for a stored-closed PR given GitHub's verdict.

    Only a merged verdict flips the row; closed-unmerged and unresolvable
    rows are left alone (the latter are counted by the caller).
    """
    if not status or status.get("state") != "merged":
        return None
    closed_at = issue.closed_at or status.get("merged_at") or datetime.now(UTC)
    return RepairPlan(
        issue=issue,
        action="mark_merged",
        new_state="merged",
        closed_at=closed_at,
        change_type="merged",
    )


def apply_plan(session: Session, plan: RepairPlan, now: datetime) -> None:
    """Write one planned flip: row update + activity entry."""
    issue = plan.issue
    metadata = dict(issue.metadata_ or {})
    metadata.pop(_NOT_FOUND_COUNT_KEY, None)
    content_hash = compute_content_hash(
        issue.title,
        issue.body,
        plan.new_state,
        issue.labels or [],
        comments=issue.comments or [],
        pr_details=issue.metadata_,
    )
    session.execute(
        update(Issue)
        .where(Issue.id == issue.id)
        .values(
            state=plan.new_state,
            closed_at=plan.closed_at,
            content_hash=content_hash,
            metadata_=metadata,
            last_fetched_at=now,
        )
    )
    session.add(
        IssueActivity(
            project_id=issue.project_id,
            issue_number=int(issue.external_id),
            change_type=plan.change_type,
            title=(issue.title or "")[:200],
            occurred_at=plan.closed_at,
        )
    )


@dataclass
class RepoReport:
    """Per-repo tally of what was checked and what changes."""

    project_name: str
    open_checked: int = 0
    transitions: int = 0
    not_found_closed: int = 0
    closed_prs_checked: int = 0
    mark_merged: int = 0
    closed_not_found: int = 0


def repair_project(
    session: Session,
    project: Project,
    requester: Requester,
    *,
    apply: bool,
) -> RepoReport:
    """Verify one project's open items and closed PRs against GitHub.

    Builds repair plans from ``fetch_issue_states`` verdicts and either
    applies them (``apply=True``) or only reports. Commits per repo.
    """
    report = RepoReport(project_name=project.name)
    now = datetime.now(UTC)
    org = getattr(project, "github_org", None) or "canonical"

    open_issues = list(
        session.scalars(
            select(Issue).where(
                Issue.project_id == project.id,
                Issue.source == "github",
                Issue.state == "open",
            )
        )
    )
    open_numbers = [
        int(issue.external_id) for issue in open_issues if issue.external_id.isdigit()
    ]
    report.open_checked = len(open_numbers)
    open_states = (
        fetch_issue_states(requester, org, project.name, open_numbers)
        if open_numbers
        else {}
    )

    closed_prs = list(
        session.scalars(
            select(Issue).where(
                Issue.project_id == project.id,
                Issue.source == "github",
                Issue.state == "closed",
                Issue.issue_type == "pull_request",
            )
        )
    )
    closed_numbers = [
        int(issue.external_id) for issue in closed_prs if issue.external_id.isdigit()
    ]
    report.closed_prs_checked = len(closed_numbers)
    closed_states = (
        fetch_issue_states(requester, org, project.name, closed_numbers)
        if closed_numbers
        else {}
    )

    plans: list[RepairPlan] = []
    for issue in open_issues:
        if not issue.external_id.isdigit():
            continue
        status = open_states.get(int(issue.external_id))
        plan = plan_open_item(issue, status)
        if plan is None:
            continue
        plans.append(plan)
        if plan.action == "close_not_found":
            report.not_found_closed += 1
        else:
            report.transitions += 1
    for issue in closed_prs:
        if not issue.external_id.isdigit():
            continue
        status = closed_states.get(int(issue.external_id))
        if status is None:
            report.closed_not_found += 1
            continue
        plan = plan_closed_pr(issue, status)
        if plan is None:
            continue
        plans.append(plan)
        report.mark_merged += 1

    if apply and plans:
        for plan in plans:
            apply_plan(session, plan, now)
        session.commit()
    return report


def main() -> None:
    """Run the repair script."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the repairs (default: report only, change nothing).",
    )
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="Only repair this project (repeatable). Default: all GitHub projects.",
    )
    args = parser.parse_args()

    # Change to app directory so Settings finds the .env file.
    import os

    app_dir = Path(__file__).parent.parent
    os.chdir(app_dir)

    settings = Settings()
    if not settings.github_token:
        print("ERROR: no github_token configured; cannot verify against GitHub.")
        sys.exit(1)

    from github import Github

    requester = Github(settings.github_token).requester

    # Convert async URL to sync URL for synchronous SQLAlchemy. The driver is
    # named explicitly: since SQLAlchemy 2.1 a bare postgresql:// resolves to
    # psycopg (v3), which the image does not ship.
    sync_db_url = settings.database_url.replace(
        "postgresql+asyncpg://", "postgresql+psycopg2://"
    )
    engine = create_engine(sync_db_url, echo=False)

    mode = "APPLY (writing changes)" if args.apply else "REPORT-ONLY (no changes)"
    print(f"Repair mode: {mode}")

    with Session(engine) as session:
        projects = list(
            session.scalars(select(Project).order_by(Project.display_order))
        )
        if args.project:
            wanted = set(args.project)
            projects = [p for p in projects if p.name in wanted]

        totals = RepoReport(project_name="TOTAL")
        for project in projects:
            report = repair_project(session, project, requester, apply=args.apply)
            if report.open_checked or report.closed_prs_checked:
                print(
                    f"{project.name}: open={report.open_checked} "
                    f"transitions={report.transitions} "
                    f"not_found_closed={report.not_found_closed} "
                    f"closed_prs={report.closed_prs_checked} "
                    f"mark_merged={report.mark_merged} "
                    f"closed_not_found={report.closed_not_found}"
                )
            for field in (
                "open_checked",
                "transitions",
                "not_found_closed",
                "closed_prs_checked",
                "mark_merged",
                "closed_not_found",
            ):
                setattr(totals, field, getattr(totals, field) + getattr(report, field))
            time.sleep(_REPO_PAUSE_SECONDS)

        print("")
        print(
            f"TOTAL: checked open={totals.open_checked} "
            f"closed_prs={totals.closed_prs_checked} | "
            f"transitions={totals.transitions} "
            f"not_found_closed={totals.not_found_closed} "
            f"mark_merged={totals.mark_merged} "
            f"closed_not_found={totals.closed_not_found}"
        )
        if not args.apply:
            print("Report-only run — re-run with --apply to write these changes.")
        else:
            print("✓ Repairs applied.")


if __name__ == "__main__":
    main()
