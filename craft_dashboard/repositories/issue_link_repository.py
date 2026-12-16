"""Repository for IssueLink: structured issue-to-issue relationships."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_link import LINK_KINDS, IssueLink
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project
from craft_dashboard.project_names import is_launchpad_slug, launchpad_db_name

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_MIN_LAUNCHPAD_BUG_ID = 100_000


class IssueLinkRepository:
    """Read/write access to issue_links."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_from_duplicate_check(
        self,
        *,
        from_issue_id: int,
        llm_evaluation_id: int,
        duplicate_result: dict[str, Any],
    ) -> IssueLink | None:
        """Persist a confirmed DuplicateDetector.check_duplicates() finding.

        Args:
            from_issue_id: DB id of the issue that was checked.
            llm_evaluation_id: The evaluation that produced this finding.
            duplicate_result: The dict returned by
                ``DuplicateDetector.check_duplicates()``. If it lacks a
                ``duplicate_of_issue_id`` key (no confirmed duplicate), no
                row is written and ``None`` is returned.

        Returns:
            The created (and flushed, but not committed) IssueLink, or None
            if duplicate_result carries no confirmed duplicate.

        """
        if "duplicate_of_issue_id" not in duplicate_result:
            return None
        if duplicate_result["duplicate_of_issue_id"] == from_issue_id:
            logger.warning(
                "Skipping self-referential duplicate_of entry for issue %d",
                from_issue_id,
            )
            return None

        to_ref = (
            f"{duplicate_result['duplicate_of_project_name']}"
            f"#{duplicate_result['duplicate_of_external_id']}"
        )
        link = IssueLink(
            from_issue_id=from_issue_id,
            llm_evaluation_id=llm_evaluation_id,
            to_issue_id=duplicate_result["duplicate_of_issue_id"],
            to_ref=to_ref,
            kind="duplicate_of",
            confidence=duplicate_result.get("confidence", 0),
            note=duplicate_result.get("reason") or None,
            source="duplicate_detector",
        )
        self.session.add(link)
        await self.session.flush()
        return link

    async def create_from_related_work(
        self,
        *,
        from_issue_id: int,
        llm_evaluation_id: int,
        related_work: list[dict[str, Any]],
    ) -> list[IssueLink]:
        """Persist an evaluator's related_work findings as IssueLink rows.

        Entries with a ``kind`` outside ``LINK_KINDS`` are skipped (with a
        warning) rather than passed through to the DB: the LLM occasionally
        hallucinates a plausible-sounding but unsupported value (e.g.
        ``superseded_by`` before it was added to the enum), and letting the
        DB's CHECK constraint be the only guard means a single bad entry
        raises an unhandled IntegrityError that discards the *entire*
        evaluation submission, not just the offending link.
        """
        links: list[IssueLink] = []
        for entry in related_work:
            kind = entry.get("kind", "related_to")
            if kind not in LINK_KINDS:
                logger.warning(
                    "Skipping related_work entry for issue %d with unknown kind %r "
                    "(evaluation %d, ref=%r)",
                    from_issue_id,
                    kind,
                    llm_evaluation_id,
                    entry.get("ref"),
                )
                continue
            ref = str(entry.get("ref", "")).strip()
            to_issue_id, canonical_ref = await self._resolve_ref(ref)
            if to_issue_id is not None and to_issue_id == from_issue_id:
                logger.warning(
                    "Skipping self-referential related_work entry for issue %d (ref=%r)",
                    from_issue_id,
                    ref,
                )
                continue
            stored_ref = (
                canonical_ref
                if (
                    to_issue_id
                    and " (launchpad)" in canonical_ref
                    and "launchpad" not in ref
                )
                else ref
            )
            link = IssueLink(
                from_issue_id=from_issue_id,
                llm_evaluation_id=llm_evaluation_id,
                to_issue_id=to_issue_id,
                to_ref=stored_ref,
                kind=kind,
                confidence=entry.get("confidence", 0),
                note=entry.get("note") or None,
                source="evaluator",
            )
            self.session.add(link)
            links.append(link)

        if links:
            await self.session.flush()
        return links

    async def _resolve_ref(self, ref: str) -> tuple[int | None, str]:
        """Resolve a project-qualified issue ref to (issue_id, canonical_ref).

        Handles aliases such as 'snapcraft-launchpad' and falls back to check
        the '(launchpad)' variant if a Launchpad bug is referenced without the
        explicit Launchpad suffix (and vice-versa).
        """
        if "#" not in ref:
            return None, ref
        prefix, _, external_id = ref.rpartition("#")
        if not prefix or not external_id:
            return None, ref
        project_name = prefix.rsplit("/", 1)[-1].strip()
        if is_launchpad_slug(project_name):
            project_name = launchpad_db_name(project_name)

        query = (
            select(Issue.id, Project.name)
            .join(Project, Issue.project_id == Project.id)
            .where(Project.name == project_name, Issue.external_id == external_id)
        )
        row = (await self.session.execute(query)).one_or_none()

        if row is None:
            alt_name = (
                project_name.removesuffix(" (launchpad)").strip()
                if project_name.endswith(" (launchpad)")
                else f"{project_name} (launchpad)"
            )
            alt_query = (
                select(Issue.id, Project.name)
                .join(Project, Issue.project_id == Project.id)
                .where(Project.name == alt_name, Issue.external_id == external_id)
            )
            row = (await self.session.execute(alt_query)).one_or_none()

        if row is not None:
            return row[0], f"{row[1]}#{external_id}"

        if (
            project_name == "snapcraft"
            and external_id.isdigit()
            and int(external_id) >= _MIN_LAUNCHPAD_BUG_ID
        ):
            return None, f"snapcraft (launchpad)#{external_id}"

        return None, f"{project_name}#{external_id}"

    async def _resolve_ref_to_issue_id(self, ref: str) -> int | None:
        """Resolve a project-qualified issue ref to an existing DB issue id."""
        issue_id, _ = await self._resolve_ref(ref)
        return issue_id

    async def get_latest_links_for_issue(self, issue_id: int) -> list[IssueLink]:
        """Return links produced by *issue_id*'s current (latest) evaluation only.

        Prior evaluations' links are retained in the table for history/audit
        but are never returned here, mirroring the existing ``latest`` flag
        convention on ``LLMEvaluation``.
        """
        query = (
            select(IssueLink)
            .options(selectinload(IssueLink.to_issue).selectinload(Issue.project))
            .join(LLMEvaluation, IssueLink.llm_evaluation_id == LLMEvaluation.id)
            .where(IssueLink.from_issue_id == issue_id)
            .where(LLMEvaluation.latest)
            .order_by(IssueLink.confidence.desc())
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def reconcile_unresolved_links(self) -> int:
        """Reconcile existing IssueLink rows where to_issue_id IS NULL.

        Finds all unlinked rows, attempts to resolve their to_ref against
        the issues table, and updates to_issue_id for any newly discovered matches.

        Returns:
            The number of links successfully reconciled.

        """
        query = select(IssueLink).where(IssueLink.to_issue_id.is_(None))
        result = await self.session.execute(query)
        unlinked = list(result.scalars().all())
        reconciled = 0
        for link in unlinked:
            resolved_id, canonical_ref = await self._resolve_ref(link.to_ref)
            if resolved_id is not None:
                link.to_issue_id = resolved_id
                link.to_ref = canonical_ref
                reconciled += 1
            elif canonical_ref != link.to_ref:
                link.to_ref = canonical_ref
        if reconciled:
            await self.session.flush()
        return reconciled
