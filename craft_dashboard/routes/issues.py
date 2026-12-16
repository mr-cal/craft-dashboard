"""Issue and PR triage routes."""

import logging
import math
from dataclasses import asdict
from enum import StrEnum
from typing import TYPE_CHECKING, Any, TypedDict, cast

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException

from craft_dashboard.dependencies import get_config, get_db_session
from craft_dashboard.llm.client import OPENROUTER_BASE_URL
from craft_dashboard.llm.embeddings import EmbeddingClient
from craft_dashboard.llm.evaluator import (
    _compute_content_hash,
    current_version_for_item,
)
from craft_dashboard.models.views import IssueFilters, IssueView
from craft_dashboard.project_names import (
    is_launchpad_db_name,
    is_launchpad_slug,
    launchpad_base_name,
    launchpad_db_name,
)
from craft_dashboard.rate_limit import limiter, local_aware_limit
from craft_dashboard.repositories.issue_link_repository import IssueLinkRepository
from craft_dashboard.repositories.issue_repository import (
    MAX_ITEMS_PER_PAGE,
    IssueRepository,
)

if TYPE_CHECKING:
    from fastapi.templating import Jinja2Templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/issues", tags=["Issues"])

VALID_PER_PAGE = {100, 250, 1000}
PER_PAGE_ALL = 0  # sentinel for "show all"
DEFAULT_PER_PAGE = 100

# Export-sized pages: MAX_ITEMS_PER_PAGE is the repository's hard cap, so a
# single export page can cover every closed PR of any tracked project.
EXPORT_VALID_PER_PAGE = VALID_PER_PAGE | {MAX_ITEMS_PER_PAGE}

# Semantic search only ever fires on explicit submit (Enter/search button,
# not live-as-you-type), but it still calls an external OpenRouter embedding
# API per search, so it's rate-limited separately from the rest of the
# (free, local) issue list/table endpoints. Mirrors the local/external split
# used for the eval worker's endpoints in eval_api.py.
SEMANTIC_SEARCH_QUERY_MAX_LENGTH = 200


_semantic_search_rate_limit = local_aware_limit("1000/minute", "20/minute")


def _semantic_search_cost(request: Request) -> int:
    """Return the rate-limit "cost" of a request to a shared issues endpoint.

    slowapi's ``exempt_when`` callable takes no arguments, so it can't see
    the request's query params. Using ``cost`` instead (which *does* receive
    the request) lets us only count against the limit when the request
    actually carries a non-empty ``search`` query param (i.e. will trigger a
    semantic-search embedding call); plain filter/sort/pagination requests
    to the same endpoint cost 0 and never count against the limit.
    """
    return 1 if request.query_params.get("search", "").strip() else 0


ALL_SCORES = {
    "impact": "Impact",
    "complexity": "Complexity",
    "actionability": "Actionability",
    "quick_win": "Quick Win",
    "confidence": "Confidence",
}
# Scores where a higher value is better (green) rather than worse (red)
INVERTED_SCORES: frozenset[str] = frozenset({"impact", "actionability", "quick_win"})
DEFAULT_SCORES = "impact,actionability,quick_win"


class IssueTemplateContext(TypedDict):
    """Template context used by issue list and partial responses."""

    issues: list[IssueView]
    project_names: list[str]
    filter_project: str
    filter_source: str
    filter_state: str
    filter_type: str
    filter_action: str
    filter_author_role: str
    filter_search: str
    sort_by: str
    page: int
    total_pages: int
    per_page: int
    filter_scores: str
    active_scores: list[str]
    all_scores: dict[str, str]
    inverted_scores: frozenset[str]
    filter_llm_status: str
    total_count: int


def _normalize_per_page(per_page: int) -> int:
    """Normalize requested page size to supported values."""
    if per_page in VALID_PER_PAGE or per_page == PER_PAGE_ALL:
        return per_page
    return DEFAULT_PER_PAGE


def _parse_per_page(value: str) -> int:
    """Parse per_page query string, returning DEFAULT_PER_PAGE for invalid values."""
    if not value:
        return DEFAULT_PER_PAGE
    try:
        return int(value)
    except ValueError:
        return DEFAULT_PER_PAGE


def _normalize_project_param(project: str) -> str:
    """Map URL slug back to the database project name."""
    if is_launchpad_slug(project):
        return launchpad_db_name(project)
    return project


def _is_legacy_launchpad_project(project: str) -> bool:
    """Return True if project represents the un-slugified Launchpad name."""
    cleaned = (
        project.replace("%20", " ").replace("%28", "(").replace("%29", ")").strip()
    )
    return is_launchpad_db_name(cleaned)


def _normalize_project_filter(project_param: str) -> str:
    """Normalize project query filter so slug or DB name can be used."""
    if not project_param:
        return ""
    parts = [p.strip() for p in project_param.split(",")]
    normalized = [launchpad_db_name(p) if is_launchpad_slug(p) else p for p in parts]
    return ",".join(normalized)


def _build_issue_filters(
    *,
    project: str,
    source: str,
    state: str,
    issue_type: str,
    action: str,
    author_role: str,
    sort: str,
    page: int,
    search: str,
    per_page: int,
    llm_status: str,
) -> IssueFilters:
    """Build normalized issue filters from route query parameters.

    ``per_page`` must already be normalized by the caller (the export route
    allows larger page sizes than the issue list, so the shared list-page
    valid set must not re-clamp it here).
    """
    return IssueFilters(
        project=_normalize_project_filter(project),
        source=source,
        state=state,
        issue_type=issue_type,
        action=action,
        author_role=author_role,
        sort_by=sort,
        page=page,
        search=search,
        items_per_page=per_page,
        llm_status=llm_status,
    )


async def _run_semantic_search(
    session: AsyncSession,
    *,
    filters: IssueFilters,
    embedding_api_key: str,
    embedding_model: str,
    top_n: int,
    similarity_threshold: float,
    filtered_issues: dict[str, list[str]] | None = None,
) -> list[IssueView]:
    """Return the semantic-only tier for the query.

    semantic_search negates the literal-match condition, so these are issues
    the literal search did not already return — the merged [literal ++
    semantic] list can then be paginated as one sequence with no issue
    appearing on two pages. Truncated/invalid queries are handled by the
    caller (query length is capped before this is called). Any embedding/
    query failure is logged and treated as "no semantic results" rather than
    failing the whole page, so a flaky OpenRouter call never breaks basic
    issue-list browsing.
    """
    query = filters.search.strip()
    if not query or not embedding_api_key:
        return []

    embed_client = EmbeddingClient(
        base_url=OPENROUTER_BASE_URL,
        model=embedding_model,
        api_key=embedding_api_key,
        ca_cert="",
    )
    try:
        query_embedding = await embed_client.embed(query, dimensions=1024)
    except Exception:
        logger.warning("Semantic search embedding failed for query", exc_info=True)
        return []
    finally:
        await embed_client.close()

    repo = IssueRepository(session, filtered_issues=filtered_issues)
    try:
        return await repo.semantic_search(
            query_embedding=query_embedding,
            filters=filters,
            limit=top_n,
            similarity_threshold=similarity_threshold,
        )
    except Exception:
        logger.warning("Semantic search query failed", exc_info=True)
        return []


async def _build_issue_context(
    session: AsyncSession,
    *,
    filters: IssueFilters,
    scores: str,
    filtered_issues: dict[str, list[str]] | None = None,
    embedding_api_key: str = "",
    semantic_search_embedding_model: str = "",
    semantic_search_top_n: int = 10,
    semantic_search_similarity_threshold: float = 0.70,
) -> IssueTemplateContext:
    """Build the template context for issue list rendering.

    When filters.search is set, literal (title/project/number) matches and
    semantically-similar matches are merged into a single ranked list:
    literal matches first (exact/near-exact matches a user is looking for),
    followed by any additional issues found only via semantic search,
    appended below with no score blending (ILIKE match and cosine distance
    aren't on comparable scales). Rendered as one seamless list with no
    divider between the two, since to the user this is just "search
    results".
    """
    repo = IssueRepository(session, filtered_issues=filtered_issues)
    result = await repo.search(filters)
    project_names = await repo.get_project_names()

    items_per_page = filters.items_per_page
    literal_total = result.total_count

    if filters.search.strip():
        # The semantic tier is the top-N issues similar to the query that the
        # literal search did not return (semantic_search negates the literal
        # match). It is fetched whenever a query is present because its size
        # feeds total_count/total_pages, which must stay consistent across
        # pages. The merged [literal ++ semantic] list is paginated as one
        # sequence: literal matches first, then the semantic tier.
        semantic_tier = await _run_semantic_search(
            session,
            filters=filters,
            embedding_api_key=embedding_api_key,
            embedding_model=semantic_search_embedding_model,
            top_n=semantic_search_top_n,
            similarity_threshold=semantic_search_similarity_threshold,
            filtered_issues=filtered_issues,
        )
        total_count = literal_total + len(semantic_tier)
        if items_per_page > 0:
            total_pages = max(1, math.ceil(total_count / items_per_page))
            current_page = min(filters.page, total_pages)
        else:
            total_pages = 1
            current_page = 1

        if items_per_page <= 0:
            # Unbounded: every literal match, then the whole semantic tier.
            combined_issues = [*result.issues, *semantic_tier]
        else:
            # The semantic tier occupies merged indices
            # [literal_total, total_count); slice this page out of it.
            page_start = (current_page - 1) * items_per_page
            page_end = page_start + items_per_page
            # repo.search returns the literal page clamped to the literal
            # pages; on a pure-semantic page those clamped literals do not
            # belong here.
            literal_slice = result.issues if page_start < literal_total else []
            sem_lo = max(page_start, literal_total) - literal_total
            sem_hi = min(page_end, total_count) - literal_total
            semantic_slice = semantic_tier[sem_lo:sem_hi] if sem_hi > sem_lo else []
            combined_issues = [*literal_slice, *semantic_slice]
    else:
        combined_issues = result.issues
        total_count = literal_total
        total_pages = result.total_pages
        current_page = result.page

    normalized_scores = scores.strip()
    active_scores: list[str] = [
        score_name.strip()
        for score_name in scores.split(",")
        if score_name.strip() in ALL_SCORES
    ]
    if not normalized_scores:
        active_scores = []
    elif not active_scores:
        active_scores = cast(list[str], DEFAULT_SCORES.split(","))

    context: IssueTemplateContext = {
        "issues": combined_issues,
        "project_names": project_names,
        "filter_project": filters.project,
        "filter_source": filters.source,
        "filter_state": filters.state,
        "filter_type": filters.issue_type,
        "filter_action": filters.action,
        "filter_author_role": filters.author_role,
        "filter_search": filters.search,
        "sort_by": filters.sort_by,
        "page": current_page,
        "total_pages": total_pages,
        "per_page": filters.items_per_page,
        "filter_scores": scores,
        "active_scores": active_scores,
        "all_scores": ALL_SCORES,
        "inverted_scores": INVERTED_SCORES,
        "filter_llm_status": filters.llm_status,
        "total_count": total_count,
    }
    return context


class IssueSort(StrEnum):
    """Valid sort fields for the issue list."""

    impact = "impact"
    complexity = "complexity"
    actionability = "actionability"
    quick_win = "quick_win"
    confidence = "confidence"
    age = "age"
    updated = "updated"
    title = "title"
    author = "author"
    number = "number"


def _build_original_issue_url(issue: dict[str, Any]) -> str:
    """Build the upstream issue URL from issue data."""
    if issue.get("url"):
        return issue["url"]
    if issue.get("source") == "launchpad":
        lp_name = launchpad_base_name(issue["project_name"])
        return f"https://bugs.launchpad.net/{lp_name}/+bug/{issue['external_id']}"
    path_segment = (
        "pull"
        if issue.get("issue_type") == "pull_request" or issue.get("is_pr")
        else "issues"
    )
    return (
        f"https://github.com/canonical/{issue['project_name']}/{path_segment}/"
        f"{issue['external_id']}"
    )


@router.get("", response_class=HTMLResponse)
@limiter.limit(_semantic_search_rate_limit, cost=_semantic_search_cost)
async def issue_list(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    project: str = Query("", alias="project"),
    source: str = Query("", alias="source"),
    state: str = Query("open", alias="state"),
    issue_type: str = Query("", alias="type"),
    action: str = Query("", alias="action"),
    author_role: str = Query("", alias="author_role"),
    sort: str = Query("impact", alias="sort"),
    page: int = Query(1, ge=1),
    search: str = Query(
        "", alias="search", max_length=SEMANTIC_SEARCH_QUERY_MAX_LENGTH
    ),
    per_page: str = Query("", alias="per_page"),
    scores: str = Query(DEFAULT_SCORES, alias="scores"),
    llm_status: str = Query("", alias="llm_status"),
) -> HTMLResponse:
    """Render the issue triage list page."""
    templates: Jinja2Templates = request.app.state.templates
    settings = request.app.state.settings
    effective_per_page = _normalize_per_page(_parse_per_page(per_page))

    filters = IssueFilters(
        project=_normalize_project_filter(project),
        source=source,
        state=state,
        issue_type=issue_type,
        action=action,
        author_role=author_role,
        sort_by=sort,
        page=page,
        search=search,
        items_per_page=effective_per_page,
        llm_status=llm_status,
    )
    context = await _build_issue_context(
        session,
        filters=filters,
        scores=scores,
        filtered_issues=get_config(request).filtered_issues,
        embedding_api_key=settings.embedding_api_key,
        semantic_search_embedding_model=settings.semantic_search_embedding_model,
        semantic_search_top_n=settings.semantic_search_top_n,
        semantic_search_similarity_threshold=settings.semantic_search_similarity_threshold,
    )

    return templates.TemplateResponse(
        request,
        "issues/list.html",
        dict(context),
    )


@router.get("/table", response_class=HTMLResponse)
@limiter.limit(_semantic_search_rate_limit, cost=_semantic_search_cost)
async def issue_table_partial(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    project: str = Query("", alias="project"),
    source: str = Query("", alias="source"),
    state: str = Query("open", alias="state"),
    issue_type: str = Query("", alias="type"),
    action: str = Query("", alias="action"),
    author_role: str = Query("", alias="author_role"),
    sort: str = Query("impact", alias="sort"),
    page: int = Query(1, ge=1),
    search: str = Query(
        "", alias="search", max_length=SEMANTIC_SEARCH_QUERY_MAX_LENGTH
    ),
    per_page: str = Query("", alias="per_page"),
    scores: str = Query(DEFAULT_SCORES, alias="scores"),
    llm_status: str = Query("", alias="llm_status"),
) -> HTMLResponse:
    """Return just the issue table partial (for HTMX swapping)."""
    templates: Jinja2Templates = request.app.state.templates
    settings = request.app.state.settings
    effective_per_page = _normalize_per_page(_parse_per_page(per_page))

    filters = IssueFilters(
        project=_normalize_project_filter(project),
        source=source,
        state=state,
        issue_type=issue_type,
        action=action,
        author_role=author_role,
        sort_by=sort,
        page=page,
        search=search,
        items_per_page=effective_per_page,
        llm_status=llm_status,
    )
    context = await _build_issue_context(
        session,
        filters=filters,
        scores=scores,
        filtered_issues=get_config(request).filtered_issues,
        embedding_api_key=settings.embedding_api_key,
        semantic_search_embedding_model=settings.semantic_search_embedding_model,
        semantic_search_top_n=settings.semantic_search_top_n,
        semantic_search_similarity_threshold=settings.semantic_search_similarity_threshold,
    )

    return templates.TemplateResponse(
        request,
        "issues/partials/issue_table.html",
        dict(context),
    )


@router.get("/{project}/{number}", response_class=HTMLResponse)
async def issue_detail(
    request: Request,
    project: str,
    number: str,
    session: AsyncSession = Depends(get_db_session),
) -> Response:
    """Render the issue detail page with evaluation history and related issues."""
    if _is_legacy_launchpad_project(project):
        redirect_url = f"/issues/snapcraft-launchpad/{number}"
        if request.url.query:
            redirect_url += f"?{request.url.query}"
        return RedirectResponse(url=redirect_url, status_code=308)

    db_project = _normalize_project_param(project)
    templates: Jinja2Templates = request.app.state.templates
    settings = request.app.state.settings
    repo = IssueRepository(session, filtered_issues=get_config(request).filtered_issues)
    issue = await repo.get_issue_detail(db_project, number)
    if issue is None:
        raise HTTPException(status_code=404, detail="Issue not found")

    evaluation_history = cast(list[dict[str, Any]], issue["evaluation_history"])
    current_evaluation = evaluation_history[0] if evaluation_history else None

    activity_history = await repo.get_issue_activity_history(db_project, number)
    link_repo = IssueLinkRepository(session)
    related_links = await link_repo.get_latest_links_for_issue(issue["id"])

    has_embedding = bool(current_evaluation and current_evaluation.get("has_embedding"))

    is_outdated = False
    if current_evaluation:
        eval_type = current_evaluation.get("eval_type") or (
            "summary"
            if not current_evaluation.get("suggested_action")
            and not current_evaluation.get("scores")
            else "scoring"
        )
        eval_ver = current_evaluation.get("eval_version")
        is_open = issue["state"] == "open"
        is_pr = bool(issue.get("is_pr") or issue.get("issue_type") == "pull_request")
        expected_ver = current_version_for_item(state=issue["state"], is_pr=is_pr)
        matching_type = (is_open and eval_type == "scoring") or (
            not is_open and eval_type == "summary"
        )
        version_outdated = eval_ver is None or eval_ver != expected_ver
        if (
            version_outdated
            or not matching_type
            or (
                is_open
                and current_evaluation.get("evidence_generation")
                != issue.get("evidence_generation")
            )
        ):
            is_outdated = True
        else:
            stored_hash = current_evaluation.get("issue_data_hash")
            if stored_hash:
                current_hash = issue.get("content_hash") or _compute_content_hash(
                    issue["title"],
                    issue.get("body"),
                    issue["state"],
                    issue.get("labels") or [],
                    issue.get("comments") or [],
                    pr_details=issue.get("metadata_") or None,
                )
                if stored_hash != current_hash:
                    is_outdated = True

    related_issues: list[dict[str, Any]] = []
    try:
        related_issues = await repo.find_similar_issues(
            issue_id=issue["id"],
            top_n=settings.related_issues_top_n,
            similarity_threshold=settings.related_issues_similarity_threshold,
        )
    except Exception:
        logger.warning(
            "find_similar_issues failed for issue %s", issue["id"], exc_info=True
        )

    return templates.TemplateResponse(
        request,
        "issues/detail.html",
        {
            "issue": issue,
            "current_evaluation": current_evaluation,
            "evaluation_history": evaluation_history,
            "activity_history": activity_history,
            "original_issue_url": _build_original_issue_url(issue),
            "related_issues": related_issues,
            "related_links": related_links,
            "has_embedding": has_embedding,
            "is_outdated": is_outdated,
        },
    )


def _normalize_export_per_page(value: str) -> int:
    """Parse an export per_page value; empty or invalid means "All".

    The export historically ignored per_page entirely (always unbounded), so
    anything unparseable falls back to that behavior rather than to the
    issue-list default.
    """
    if not value:
        return PER_PAGE_ALL
    try:
        parsed = int(value)
    except ValueError:
        return PER_PAGE_ALL
    if parsed in EXPORT_VALID_PER_PAGE or parsed == PER_PAGE_ALL:
        return parsed
    return PER_PAGE_ALL


@router.get("/export")
async def issue_export(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    project: str = Query("", alias="project"),
    source: str = Query("", alias="source"),
    state: str = Query("open", alias="state"),
    issue_type: str = Query("", alias="type"),
    action: str = Query("", alias="action"),
    author_role: str = Query("", alias="author_role"),
    sort: str = Query("impact", alias="sort"),
    page: int = Query(1, ge=1),
    search: str = Query("", alias="search"),
    per_page: str = Query("", alias="per_page"),
    scores: str = Query(DEFAULT_SCORES, alias="scores"),
    llm_status: str = Query("", alias="llm_status"),
) -> JSONResponse:
    """Export all matching issues as JSON.

    Without per_page this stays unbounded (capped server-side at
    MAX_ITEMS_PER_PAGE rows, unchanged). With per_page the response is that
    page of a bounded pagination, so large result sets can be walked with
    page=1,2,.... X-Total-Count always carries the full match count either
    way, so unbounded responses' truncation is detectable.
    """
    del scores

    filters = _build_issue_filters(
        project=project,
        source=source,
        state=state,
        issue_type=issue_type,
        action=action,
        author_role=author_role,
        sort=sort,
        page=page,
        search=search,
        per_page=_normalize_export_per_page(per_page),
        llm_status=llm_status,
    )
    repo = IssueRepository(session, filtered_issues=get_config(request).filtered_issues)
    result = await repo.search(filters)
    payload = jsonable_encoder([asdict(issue) for issue in result.issues])

    return JSONResponse(
        payload,
        headers={
            "Content-Disposition": 'attachment; filename="issues-export.json"',
            "X-Total-Count": str(result.total_count),
        },
    )
