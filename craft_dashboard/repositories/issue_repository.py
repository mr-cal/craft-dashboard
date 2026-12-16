"""Issue repository queries."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Integer as SAInteger
from sqlalchemy import and_, bindparam, case, cast, func, or_, select
from sqlalchemy import text as sa_text

from craft_dashboard.models.issue import Issue
from craft_dashboard.models.issue_activity import IssueActivity
from craft_dashboard.models.issue_link import IssueLink
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project
from craft_dashboard.models.views import IssueFilters, IssueQueryResult, IssueView
from craft_dashboard.repositories.issue_filters import build_excluded_issues_condition

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select
    from sqlalchemy.sql.elements import ColumnElement

_SCORE_SORT_FIELDS = {
    "actionability",
    "impact",
    "complexity",
    "quick_win",
    "confidence",
}
_VALID_SORT_FIELDS = _SCORE_SORT_FIELDS | {
    "age",
    "updated",
    "title",
    "author",
    "number",
}

# Upper bound on how many issues a single page may materialize. `items_per_page`
# of 0 means "all", which without a cap lets one request load every matching
# issue into memory and render it. Use the CSV export for genuinely unbounded
# result sets.
MAX_ITEMS_PER_PAGE = 2000


def _numeric_external_id(dialect_name: str) -> ColumnElement[Any]:
    """Return an ordering expression that sorts ``external_id`` numerically.

    ``external_id`` is a free-form string: GitHub uses issue numbers, but
    Launchpad and forum sources can supply non-numeric identifiers. Casting the
    column unconditionally makes PostgreSQL raise ``invalid input syntax for
    integer`` and fail the whole request, so non-numeric values are nulled out
    and sorted last instead.
    """
    if dialect_name == "postgresql":
        is_numeric = Issue.external_id.op("~")("^[0-9]+$")
    else:
        # SQLite (used by the test suite) has no regex operator, but GLOB can
        # assert that the value contains no non-digit character.
        is_numeric = Issue.external_id.op("NOT GLOB")("*[^0-9]*") & (
            Issue.external_id != ""
        )
    return case((is_numeric, cast(Issue.external_id, SAInteger)), else_=None)


# Bookkeeping model_name values written by the eval worker claim/release
# flow (see routes/eval_api.py). These aren't real evaluations and should
# never surface as evaluation history or as the "current" evaluation.
_PENDING_MODEL_NAME = "pending"
_RELEASED_MODEL_PREFIX = "released:"


def _compute_age_days(created_at: datetime | None) -> int | None:
    """Compute days since creation, or None if unknown."""
    if created_at is None:
        return None
    now = datetime.now(tz=UTC)
    created = (
        created_at.replace(tzinfo=UTC) if created_at.tzinfo is None else created_at
    )
    return (now - created).days


def _apply_author_role_filter(query: Select, author_role: str) -> Select:
    """Apply author role filtering to the query."""
    if not author_role:
        return query

    role_list = [r.strip() for r in author_role.split(",") if r.strip()]
    role_conditions = []
    for role in role_list:
        if role == "maintainer":
            role_conditions.append(
                (Issue.author_is_maintainer.is_(True))
                & (Issue.author_is_bot.is_(False))
            )
        elif role == "contributor":
            role_conditions.append(
                (Issue.author_is_maintainer.is_(False))
                & (Issue.author_is_bot.is_(False))
            )
        elif role == "bot":
            role_conditions.append(Issue.author_is_bot.is_(True))
    if len(role_conditions) == 1:
        query = query.where(role_conditions[0])
    elif role_conditions:
        query = query.where(or_(*role_conditions))
    return query


def _to_int_score(val: float | None) -> int | None:
    """Coerce a score value to an integer, or None."""
    if val is None:
        return None
    try:
        return int(round(val))
    except (ValueError, TypeError):
        return None


def _normalize_scores(
    scores: dict[str, float | None] | None,
) -> dict[str, float | None]:
    """Normalize score values (e.g. coerce quick_win to integer)."""
    if not scores:
        return {}
    normalized = dict(scores)
    if "quick_win" in normalized and normalized["quick_win"] is not None:
        int_val = _to_int_score(normalized["quick_win"])
        if int_val is not None:
            normalized["quick_win"] = int_val
    return normalized


def _serialize_evaluation(evaluation: LLMEvaluation) -> dict[str, Any]:
    """Serialize an evaluation for template rendering."""
    return {
        "id": evaluation.id,
        "summary": evaluation.summary,
        "suggested_action": evaluation.suggested_action,
        "suggested_action_reason": evaluation.suggested_action_reason,
        "scores": _normalize_scores(evaluation.scores),
        "evaluated_at": evaluation.evaluated_at,
        "model_name": evaluation.model_name,
        "tokens_used": evaluation.tokens_used,
        "prompt_tokens": evaluation.prompt_tokens,
        "completion_tokens": evaluation.completion_tokens,
        "llm_backend": evaluation.llm_backend,
        "latest": evaluation.latest,
        "has_embedding": evaluation.summary_embedding is not None,
        "eval_type": evaluation.eval_type,
        "eval_version": evaluation.eval_version,
        "issue_data_hash": evaluation.issue_data_hash,
        "evidence_generation": evaluation.evidence_generation,
        "evaluated_by": evaluation.evaluated_by,
    }


def _apply_common_filters(
    query: Select,
    filters: IssueFilters,
    *,
    filtered_issues: dict[str, list[str]],
) -> Select:
    """Apply the state/project/source/type/action/author-role/llm-status filters.

    Shared between IssueRepository.search() and semantic_search() so semantic
    results always respect the same active filters as literal results (e.g.
    "state=open" must exclude closed issues from both). Does NOT apply the
    literal free-text search condition itself, since semantic search uses
    embedding similarity instead of ILIKE matching for that.

    Requires that Issue and Project are already joined in the calling query,
    and that LLMEvaluation is outer-joined if filters.action or
    filters.llm_status may be used.
    """
    excl = build_excluded_issues_condition(filtered_issues)
    if excl is not None:
        query = query.where(excl)

    if filters.state:
        state_list = [s.strip() for s in filters.state.split(",") if s.strip()]
        if len(state_list) == 1:
            query = query.where(Issue.state == state_list[0])
        elif state_list:
            query = query.where(Issue.state.in_(state_list))

    if filters.project:
        project_list = [p.strip() for p in filters.project.split(",") if p.strip()]
        if len(project_list) == 1:
            query = query.where(Project.name == project_list[0])
        else:
            query = query.where(Project.name.in_(project_list))
    if filters.source:
        query = query.where(Issue.source == filters.source)
    if filters.issue_type:
        type_list = [t.strip() for t in filters.issue_type.split(",") if t.strip()]
        if len(type_list) == 1:
            query = query.where(Issue.issue_type == type_list[0])
        elif type_list:
            query = query.where(Issue.issue_type.in_(type_list))
    if filters.action:
        action_list = [a.strip() for a in filters.action.split(",") if a.strip()]
        if len(action_list) == 1:
            query = query.where(LLMEvaluation.suggested_action == action_list[0])
        elif action_list:
            query = query.where(LLMEvaluation.suggested_action.in_(action_list))
    query = _apply_author_role_filter(query, filters.author_role)

    if filters.llm_status == "no_llm":
        query = query.where(LLMEvaluation.id.is_(None))
    elif filters.llm_status == "partial_llm":
        query = query.where(
            LLMEvaluation.id.is_not(None)
            & (
                LLMEvaluation.summary.is_(None)
                | (LLMEvaluation.summary == "")
                | (
                    (Issue.state == "open")
                    & (
                        LLMEvaluation.suggested_action.is_(None)
                        | (LLMEvaluation.suggested_action == "")
                        | LLMEvaluation.scores.is_(None)
                    )
                )
            )
        )

    return query


def _has_related_links_expr() -> ColumnElement[bool]:
    """Return a correlated boolean for current-evaluation related work."""
    return (
        select(IssueLink.id)
        .where(IssueLink.llm_evaluation_id == LLMEvaluation.id)
        .exists()
    )


def build_literal_match_condition(
    filters: IssueFilters,
) -> ColumnElement[bool] | None:
    """Return the literal-search match condition, or None when there is no query.

    Shared by IssueRepository.search() (which matches on it) and
    semantic_search() (which negates it), so the semantic tier never repeats
    an issue the literal search already returned. Literal matching is
    intentionally narrow — title, project, and issue number — because ILIKE
    against long free text is noisy and buries exact matches (e.g. "2078"
    should surface issue #2078 first, not issues whose body mentions "2078").
    """
    if not filters.search:
        return None
    token_conditions: list[ColumnElement[bool]] = []
    for token in filters.search.strip().split():
        clean = token.lstrip("#")
        conditions: list[ColumnElement[bool]] = [
            Issue.title.ilike(f"%{token}%"),
            Project.name.ilike(f"%{token}%"),
        ]
        if clean.isdigit():
            conditions.append(Issue.external_id == clean)
        token_conditions.append(or_(*conditions))
    return and_(*token_conditions)


class IssueRepository:
    """Repository for issue-related read queries."""

    def __init__(
        self,
        session: AsyncSession,
        filtered_issues: dict[str, list[str]] | None = None,
    ) -> None:
        self.session = session
        self.filtered_issues = filtered_issues or {}

    async def get_issue_detail(
        self, project_name: str, external_id: str
    ) -> dict[str, Any] | None:
        """Get a single issue with its evaluation history."""
        if external_id in self.filtered_issues.get(project_name, []):
            return None
        issue_row = (
            await self.session.execute(
                select(
                    Issue,
                    Project.name.label("project_name"),
                    LLMEvaluation.summary,
                    LLMEvaluation.suggested_action,
                    LLMEvaluation.suggested_action_reason,
                    LLMEvaluation.scores,
                    _has_related_links_expr().label("has_related_links"),
                )
                .join(Project, Issue.project_id == Project.id)
                .outerjoin(
                    LLMEvaluation,
                    (LLMEvaluation.issue_id == Issue.id) & LLMEvaluation.latest,
                )
                .where(Project.name == project_name)
                .where(Issue.external_id == external_id)
            )
        ).first()
        if issue_row is None:
            return None

        issue = issue_row[0]
        evaluations = list(
            (
                await self.session.execute(
                    select(LLMEvaluation)
                    .where(LLMEvaluation.issue_id == issue.id)
                    .where(LLMEvaluation.model_name != _PENDING_MODEL_NAME)
                    .where(~LLMEvaluation.model_name.like(f"{_RELEASED_MODEL_PREFIX}%"))
                    .order_by(LLMEvaluation.evaluated_at.desc())
                )
            ).scalars()
        )
        return {
            "id": issue.id,
            "project_name": issue_row.project_name,
            "source": issue.source,
            "external_id": issue.external_id,
            "title": issue.title,
            "body": issue.body,
            "state": issue.state,
            "author": issue.author,
            "labels": list(issue.labels or []),
            "comments": list(issue.comments or []),
            "metadata_": issue.metadata_ or {},
            "content_hash": issue.content_hash,
            "evidence_generation": issue.evidence_generation,
            "issue_type": issue.issue_type,
            "is_pr": issue.is_pr,
            "created_at": issue.created_at,
            "updated_at": issue.updated_at,
            "closed_at": issue.closed_at,
            "url": issue.url,
            "summary": issue_row.summary,
            "suggested_action": issue_row.suggested_action,
            "suggested_action_reason": issue_row.suggested_action_reason,
            "scores": issue_row.scores or {},
            "evaluation_history": [
                _serialize_evaluation(evaluation) for evaluation in evaluations
            ],
        }

    async def get_issue_activity_history(
        self, project_name: str, issue_number: str
    ) -> list[dict[str, Any]]:
        """Return the change/refresh history for a single issue or PR.

        Newest first. Returns an empty list if the project doesn't exist,
        *issue_number* isn't a valid integer, or no activity has been
        recorded yet (e.g. the issue hasn't changed since it was first
        collected).
        """
        try:
            number = int(issue_number)
        except (TypeError, ValueError):
            return []

        rows = (
            await self.session.execute(
                select(IssueActivity)
                .join(Project, Project.id == IssueActivity.project_id)
                .where(Project.name == project_name)
                .where(IssueActivity.issue_number == number)
                .order_by(IssueActivity.occurred_at.desc())
            )
        ).scalars()
        return [
            {
                "change_type": activity.change_type,
                "title": activity.title,
                "occurred_at": activity.occurred_at,
            }
            for activity in rows
        ]

    async def search(self, filters: IssueFilters) -> IssueQueryResult:
        """Query issues with filters."""
        query = (
            select(
                Issue,
                Project.name.label("project_name"),
                LLMEvaluation.summary,
                LLMEvaluation.suggested_action,
                LLMEvaluation.suggested_action_reason,
                LLMEvaluation.scores,
                _has_related_links_expr().label("has_related_links"),
            )
            .join(Project, Issue.project_id == Project.id)
            .outerjoin(
                LLMEvaluation,
                (LLMEvaluation.issue_id == Issue.id) & LLMEvaluation.latest,
            )
        )

        query = _apply_common_filters(
            query, filters, filtered_issues=self.filtered_issues
        )

        literal_cond = build_literal_match_condition(filters)
        if literal_cond is not None:
            query = query.where(literal_cond)

        count_query = select(func.count()).select_from(query.subquery())
        total = await self.session.scalar(count_query) or 0
        # `items_per_page <= 0` means "All" in the UI. Honour it as a single
        # page, but still cap the SQL so one request cannot materialize the
        # entire issue table.
        unbounded = filters.items_per_page <= 0
        if unbounded:
            total_pages = 1
            page = 1
        else:
            total_pages = max(
                1, (total + filters.items_per_page - 1) // filters.items_per_page
            )
            page = min(filters.page, total_pages)

        sort_field = filters.sort_by.lstrip("-")
        sort_desc = filters.sort_by.startswith("-")

        if sort_field not in _VALID_SORT_FIELDS:
            sort_field = "impact"
            sort_desc = False

        # Every sort ends with Issue.id so OFFSET/LIMIT pagination is stable:
        # without a unique tiebreaker, Postgres may order tied rows (e.g. the
        # whole unevaluated cohort at score 0) differently per query, which
        # duplicates rows across pages or skips them entirely.
        if sort_field == "age":
            col = Issue.created_at
            query = query.order_by(col.asc() if not sort_desc else col.desc(), Issue.id)
        elif sort_field == "updated":
            col = Issue.updated_at
            query = query.order_by(col.desc() if not sort_desc else col.asc(), Issue.id)
        elif sort_field == "title":
            col = Issue.title
            query = query.order_by(col.asc() if not sort_desc else col.desc(), Issue.id)
        elif sort_field == "author":
            col = Issue.author
            query = query.order_by(col.asc() if not sort_desc else col.desc(), Issue.id)
        elif sort_field == "number":
            bind = self.session.bind
            if bind is None:  # sessions are constructed bound
                raise RuntimeError("IssueRepository requires a bound session")
            numeric_id = _numeric_external_id(bind.dialect.name)
            if sort_desc:
                query = query.order_by(
                    Project.name.desc(), numeric_id.desc().nulls_last(), Issue.id
                )
            else:
                query = query.order_by(
                    Project.name.asc(), numeric_id.asc().nulls_last(), Issue.id
                )
        elif sort_field in _SCORE_SORT_FIELDS:
            score_order = func.coalesce(LLMEvaluation.scores[sort_field].as_float(), 0)
            query = query.order_by(
                score_order.asc() if sort_desc else score_order.desc(), Issue.id
            )

        if unbounded:
            query = query.limit(MAX_ITEMS_PER_PAGE)
        else:
            offset = (page - 1) * filters.items_per_page
            query = query.offset(offset).limit(filters.items_per_page)

        result = await self.session.execute(query)

        issues = []
        for row in result:
            issue = row[0]
            scores = _normalize_scores(row.scores)
            has_related_links = bool(row[6])
            issues.append(
                IssueView(
                    id=issue.id,
                    project_name=row.project_name,
                    source=issue.source,
                    external_id=issue.external_id,
                    title=issue.title,
                    author=issue.author,
                    issue_type=issue.issue_type,
                    state=issue.state,
                    url=issue.url,
                    summary=row.summary,
                    suggested_action=row.suggested_action,
                    suggested_action_reason=row.suggested_action_reason,
                    scores=scores,
                    age_days=_compute_age_days(issue.created_at),
                    labels=list(issue.labels or []),
                    created_at=issue.created_at,
                    updated_at=issue.updated_at,
                    closed_at=issue.closed_at,
                    author_is_maintainer=issue.author_is_maintainer,
                    author_is_bot=issue.author_is_bot,
                    actionability=scores.get("actionability"),
                    complexity=scores.get("complexity"),
                    impact=scores.get("impact"),
                    quick_win=_to_int_score(scores.get("quick_win")),
                    confidence=scores.get("confidence"),
                    has_related_links=has_related_links,
                )
            )

        return IssueQueryResult(
            issues=issues,
            total_count=total,
            total_pages=total_pages,
            page=page,
        )

    async def find_similar_issues(
        self,
        *,
        issue_id: int,
        top_n: int = 10,
        similarity_threshold: float = 0.70,
    ) -> list[dict[str, Any]]:
        """Return up to top_n issues most similar to issue_id by cosine similarity.

        Uses pgvector's <=> (cosine distance) operator via the HNSW index on
        llm_evaluations.summary_embedding. Returns [] when the issue has no
        embedding (e.g. all SQLite test fixtures, or issues not yet evaluated
        with an embedding model).
        """
        embedding_row = await self.session.execute(
            select(LLMEvaluation.summary_embedding)
            .where(LLMEvaluation.issue_id == issue_id)
            .where(LLMEvaluation.latest)
        )
        embedding = embedding_row.scalar_one_or_none()
        if embedding is None:
            return []

        distance_threshold = 1.0 - similarity_threshold

        sql = sa_text("""
            SELECT
                i.id          AS id,
                i.external_id AS external_id,
                i.title       AS title,
                i.url         AS url,
                i.state       AS state,
                p.name        AS project_name,
                e.summary     AS summary,
                (e.summary_embedding <=> CAST(:embedding AS vector)) AS distance
            FROM llm_evaluations e
            JOIN issues i ON i.id = e.issue_id
            JOIN projects p ON p.id = i.project_id
            WHERE e.latest = true
              AND e.summary_embedding IS NOT NULL
              AND e.issue_id != :issue_id
              AND (e.summary_embedding <=> CAST(:embedding AS vector)) < :distance_threshold
            ORDER BY distance
            LIMIT :limit
        """)

        result = await self.session.execute(
            sql,
            {
                "embedding": str(list(embedding)),
                "issue_id": issue_id,
                "distance_threshold": distance_threshold,
                "limit": top_n,
            },
        )

        return [
            {
                "id": row.id,
                "external_id": row.external_id,
                "title": row.title,
                "url": row.url,
                "state": row.state,
                "project_name": row.project_name,
                "summary": row.summary,
                "similarity": round(1.0 - row.distance, 3),
            }
            for row in result
        ]

    async def find_related_by_summary_embedding(
        self,
        *,
        query_embedding: list[float],
        exclude_issue_id: int | None = None,
        top_n: int = 10,
        similarity_threshold: float = 0.70,
    ) -> list[dict[str, Any]]:
        """Return issues whose latest summary embedding is closest to a query."""
        distance_threshold = 1.0 - similarity_threshold
        sql_text = """
            SELECT
                i.id          AS id,
                i.external_id AS external_id,
                i.title       AS title,
                i.url         AS url,
                i.state       AS state,
                p.name        AS project_name,
                e.summary     AS summary,
                (e.summary_embedding <=> CAST(:embedding AS vector)) AS distance
            FROM llm_evaluations e
            JOIN issues i ON i.id = e.issue_id
            JOIN projects p ON p.id = i.project_id
            WHERE e.latest = true
              AND e.summary_embedding IS NOT NULL
              AND (
                CAST(:exclude_id AS INTEGER) IS NULL
                OR e.issue_id != CAST(:exclude_id AS INTEGER)
              )
              AND (e.summary_embedding <=> CAST(:embedding AS vector)) < :distance_threshold
        """
        params: dict[str, Any] = {
            "embedding": str(list(query_embedding)),
            "exclude_id": exclude_issue_id,
            "distance_threshold": distance_threshold,
            "limit": top_n,
        }
        bind_params = []
        filtered_clauses: list[str] = []
        for index, (project_name, ids) in enumerate(self.filtered_issues.items()):
            if not ids:
                continue
            project_param = f"filtered_project_{index}"
            ids_param = f"filtered_ids_{index}"
            filtered_clauses.append(
                f"(p.name = :{project_param} AND i.external_id IN :{ids_param})"
            )
            params[project_param] = project_name
            params[ids_param] = ids
            bind_params.append(bindparam(ids_param, expanding=True))
        if filtered_clauses:
            sql_text += (
                "\n              AND NOT (" + " OR ".join(filtered_clauses) + ")"
            )
        sql_text += (
            "\n            ORDER BY distance\n            LIMIT :limit\n        "
        )

        sql = sa_text(sql_text)
        if bind_params:
            sql = sql.bindparams(*bind_params)

        result = await self.session.execute(sql, params)
        return [
            {
                "id": row.id,
                "external_id": row.external_id,
                "title": row.title,
                "url": row.url,
                "state": row.state,
                "project_name": row.project_name,
                "summary": row.summary,
                "similarity": round(1.0 - row.distance, 3),
            }
            for row in result
        ]

    async def semantic_search(
        self,
        *,
        query_embedding: list[float],
        filters: IssueFilters,
        exclude_issue_ids: set[int] | None = None,
        limit: int = 25,
        similarity_threshold: float = 0.70,
    ) -> list[IssueView]:
        """Return issues ranked by cosine similarity to query_embedding.

        Uses pgvector's cosine_distance() operator via the HNSW index on
        issues.search_embedding, mirroring the existing find_similar_issues()
        query pattern. Returns [] when there are no matches above the
        threshold.

        When filters.search is set, the literal-search match condition is
        negated so the returned tier holds only issues the literal search did
        not already return. The merged [literal ++ semantic] list can then be
        paginated as one sequence with no issue appearing on two pages.
        exclude_issue_ids remains for callers that need to drop specific
        issues for other reasons.

        Applies the same active filters (state, project, source, type,
        action, author_role, llm_status, filtered_issues) as
        IssueRepository.search(), so semantic results never leak issues that
        the user has explicitly filtered out (e.g. closed issues while
        filtering state=open).
        """
        distance_threshold = 1.0 - similarity_threshold
        exclude_ids = exclude_issue_ids or set()
        distance = Issue.search_embedding.cosine_distance(query_embedding)

        query = (
            select(
                Issue,
                Project.name.label("project_name"),
                LLMEvaluation.summary,
                LLMEvaluation.suggested_action,
                LLMEvaluation.suggested_action_reason,
                LLMEvaluation.scores,
                distance.label("distance"),
                _has_related_links_expr().label("has_related_links"),
            )
            .join(Project, Issue.project_id == Project.id)
            .outerjoin(
                LLMEvaluation,
                (LLMEvaluation.issue_id == Issue.id) & LLMEvaluation.latest,
            )
            .where(Issue.search_embedding.is_not(None))
            .where(distance < distance_threshold)
        )
        if exclude_ids:
            query = query.where(Issue.id.notin_(exclude_ids))

        query = _apply_common_filters(
            query, filters, filtered_issues=self.filtered_issues
        )
        # Exclude literal matches so the semantic tier holds only issues the
        # literal search did not already return. That lets the merged
        # [literal ++ semantic] list be paginated as one sequence without an
        # issue appearing on two pages.
        literal_cond = build_literal_match_condition(filters)
        if literal_cond is not None:
            query = query.where(~literal_cond)
        query = query.order_by(distance.asc()).limit(limit)

        result = await self.session.execute(query)

        issues = []
        for row in result:
            issue = row[0]
            scores = _normalize_scores(row.scores)
            has_related_links = bool(getattr(row, "has_related_links", False))
            issues.append(
                IssueView(
                    id=issue.id,
                    project_name=row.project_name,
                    source=issue.source,
                    external_id=issue.external_id,
                    title=issue.title,
                    author=issue.author,
                    issue_type=issue.issue_type,
                    state=issue.state,
                    url=issue.url,
                    summary=row.summary,
                    suggested_action=row.suggested_action,
                    suggested_action_reason=row.suggested_action_reason,
                    scores=scores,
                    age_days=_compute_age_days(issue.created_at),
                    labels=list(issue.labels or []),
                    created_at=issue.created_at,
                    updated_at=issue.updated_at,
                    closed_at=issue.closed_at,
                    author_is_maintainer=issue.author_is_maintainer,
                    author_is_bot=issue.author_is_bot,
                    actionability=scores.get("actionability"),
                    complexity=scores.get("complexity"),
                    confidence=scores.get("confidence"),
                    impact=scores.get("impact"),
                    quick_win=_to_int_score(scores.get("quick_win")),
                    has_related_links=has_related_links,
                )
            )
        return issues

    async def get_project_names(self) -> list[str]:
        """Get non-aggregate project names with issues, ordered by display_order."""
        rows = await self.session.execute(
            select(Project.name, Project.display_order)
            .join(Issue, Issue.project_id == Project.id)
            .where(Project.category != "aggregate")
            .distinct()
            .order_by(Project.display_order, Project.name)
        )
        return [row.name for row in rows]
