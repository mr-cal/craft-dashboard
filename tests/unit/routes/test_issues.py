"""Tests for the issue triage routes."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from craft_dashboard.app import create_app
from craft_dashboard.dependencies import get_db_session
from craft_dashboard.models.views import IssueFilters, IssueQueryResult, IssueView
from craft_dashboard.repositories.issue_repository import IssueRepository
from craft_dashboard.routes.issues import (
    ALL_SCORES,
    DEFAULT_SCORES,
    INVERTED_SCORES,
    _build_issue_context,
    _build_original_issue_url,
    _run_semantic_search,
    _semantic_search_cost,
)
from fastapi.testclient import TestClient


class _IssueSession:
    async def execute(self, _query):
        return [SimpleNamespace(name="snapcraft")]


async def _override_issue_db_session():
    yield _IssueSession()


EMPTY_QUERY_RESULT = IssueQueryResult(issues=[], total_count=0, total_pages=1, page=1)


def test_impact_and_quick_win_are_in_all_scores() -> None:
    assert "impact" in ALL_SCORES
    assert "quick_win" in ALL_SCORES


def test_impact_and_quick_win_are_inverted() -> None:
    assert "impact" in INVERTED_SCORES
    assert "quick_win" in INVERTED_SCORES


class TestIssueContext:
    """Tests for the shared issue template context builder."""

    async def test_build_issue_context_returns_shared_template_context(self) -> None:
        """The shared helper builds the full template context in one place."""
        filters = IssueFilters(
            project="snapcraft",
            source="github",
            state="open",
            issue_type="issue",
            action="needs_review",
            author_role="maintainer",
            sort_by="title",
            page=2,
            search="core24",
            items_per_page=4,
            llm_status="partial_llm",
        )
        result = IssueQueryResult(issues=[], total_count=12, total_pages=3, page=2)

        with (
            patch.object(IssueRepository, "search", AsyncMock(return_value=result)),
            patch.object(
                IssueRepository,
                "get_project_names",
                AsyncMock(return_value=["snapcraft", "charmcraft"]),
            ),
        ):
            context = await _build_issue_context(
                _IssueSession(),
                filters=filters,
                scores="bogus",
            )

        assert context == {
            "issues": [],
            "project_names": ["snapcraft", "charmcraft"],
            "filter_project": "snapcraft",
            "filter_source": "github",
            "filter_state": "open",
            "filter_type": "issue",
            "filter_action": "needs_review",
            "filter_author_role": "maintainer",
            "filter_search": "core24",
            "sort_by": "title",
            "page": 2,
            "total_pages": 3,
            "per_page": 4,
            "filter_scores": "bogus",
            "active_scores": DEFAULT_SCORES.split(","),
            "all_scores": ALL_SCORES,
            "inverted_scores": INVERTED_SCORES,
            "filter_llm_status": "partial_llm",
            "total_count": 12,
        }


class TestBuildIssueContextTwoTierPagination:
    """The merged [literal ++ semantic] list is paginated as one sequence.

    Regression: semantic results were appended only on page 1 and truncated
    to the page size, so when literal matches filled page 1 the semantic tier
    was unreachable on every later page, while total_count was inflated on
    every page. The tier now appears on the page that owns it.
    """

    @staticmethod
    def _issue(id_: int) -> IssueView:
        return IssueView(
            id=id_,
            project_name="snapcraft",
            source="github",
            external_id=str(id_),
            title=f"issue {id_}",
            author="bob",
            issue_type="issue",
            state="open",
            url="",
            summary=None,
            suggested_action=None,
            suggested_action_reason=None,
            scores={},
            age_days=1,
        )

    async def test_semantic_tier_appears_on_the_page_that_owns_it(self) -> None:
        # 25 literal matches (3 pages of 10) plus a 5-issue semantic tier.
        # The tier owns merged indices 25-29, i.e. page 3.
        filters = IssueFilters(search="foo", page=3, items_per_page=10)
        search_result = IssueQueryResult(
            issues=[self._issue(i) for i in range(21, 26)],
            total_count=25,
            total_pages=3,
            page=3,
        )
        tier = [self._issue(i) for i in range(101, 106)]

        with (
            patch.object(
                IssueRepository, "search", AsyncMock(return_value=search_result)
            ),
            patch.object(
                IssueRepository, "get_project_names", AsyncMock(return_value=[])
            ),
            patch(
                "craft_dashboard.routes.issues._run_semantic_search",
                AsyncMock(return_value=tier),
            ),
        ):
            context = await _build_issue_context(
                _IssueSession(), filters=filters, scores=""
            )

        # Honest total (25 literal + 5 semantic); page 3 carries the tier.
        assert context["total_count"] == 30
        assert context["total_pages"] == 3
        assert context["page"] == 3
        assert [i.id for i in context["issues"]] == [
            21,
            22,
            23,
            24,
            25,
            101,
            102,
            103,
            104,
            105,
        ]

    async def test_page_one_is_pure_literals_when_the_tier_owns_a_later_page(
        self,
    ) -> None:
        filters = IssueFilters(search="foo", page=1, items_per_page=10)
        search_result = IssueQueryResult(
            issues=[self._issue(i) for i in range(1, 11)],
            total_count=25,
            total_pages=3,
            page=1,
        )
        tier = [self._issue(i) for i in range(101, 106)]

        with (
            patch.object(
                IssueRepository, "search", AsyncMock(return_value=search_result)
            ),
            patch.object(
                IssueRepository, "get_project_names", AsyncMock(return_value=[])
            ),
            patch(
                "craft_dashboard.routes.issues._run_semantic_search",
                AsyncMock(return_value=tier),
            ),
        ):
            context = await _build_issue_context(
                _IssueSession(), filters=filters, scores=""
            )

        # Page 1 is full of literals; the tier lives on page 3, so page 1
        # shows literals only — but the total is still honest.
        assert context["total_count"] == 30
        assert [i.id for i in context["issues"]] == list(range(1, 11))


class TestIssueList:
    """Tests for the issue list route."""

    def test_issues_page_returns_html(self) -> None:
        """GET /issues returns HTML."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]

    def test_issues_page_has_filters(self) -> None:
        """Issues page includes filter controls."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert "hx-get" in response.text or "filter" in response.text.lower()

    def test_issues_page_uses_shared_context_builder(self) -> None:
        """The full page route delegates context building to the shared helper."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        context = {
            "issues": [],
            "project_names": ["snapcraft"],
            "filter_project": "snapcraft",
            "filter_source": "github",
            "filter_state": "open",
            "filter_type": "issue",
            "filter_action": "needs_review",
            "filter_author_role": "maintainer",
            "filter_search": "core24",
            "sort_by": "title",
            "page": 2,
            "total_pages": 3,
            "per_page": 250,
            "filter_scores": "readiness",
            "active_scores": ["readiness"],
            "all_scores": ALL_SCORES,
            "filter_llm_status": "partial_llm",
            "total_count": 12,
        }

        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context),
        ) as build_context:
            with TestClient(app) as client:
                response = client.get(
                    "/issues?project=snapcraft&source=github&type=issue"
                    "&action=needs_review&author_role=maintainer&sort=title"
                    "&page=2&search=core24&per_page=250&scores=readiness"
                    "&llm_status=partial_llm"
                )

        assert response.status_code == 200
        build_context.assert_awaited_once()
        kwargs = build_context.await_args.kwargs
        assert kwargs["scores"] == "readiness"
        assert kwargs["filters"] == IssueFilters(
            project="snapcraft",
            source="github",
            state="open",
            issue_type="issue",
            action="needs_review",
            author_role="maintainer",
            sort_by="title",
            page=2,
            search="core24",
            items_per_page=250,
            llm_status="partial_llm",
        )

    def test_issues_page_includes_htmx_loading_indicator(self) -> None:
        """Issues page includes an HTMX loading indicator for table refreshes."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert 'id="loading-indicator"' in response.text
        assert "Loading..." in response.text

        hx_get_count = len(re.findall(r'\bhx-get="', response.text))
        hx_indicator_count = response.text.count('hx-indicator="#loading-indicator"')

        assert hx_get_count > 0
        assert hx_indicator_count == hx_get_count

    def test_issues_page_includes_dark_mode_toggle_and_bootstrap_script(self) -> None:
        """Issues page includes theme controls and early bootstrap logic."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert 'id="theme-toggle"' in response.text
        assert "localStorage.getItem(storageKey)" in response.text
        assert "prefers-color-scheme: dark" in response.text
        assert 'classList.toggle("is-dark"' in response.text
        assert 'style="margin-left: auto;"' in response.text
        assert 'id="nav-system-status"' not in response.text

    def test_issues_page_includes_reusable_toast_system(self) -> None:
        """Issues page includes the shared toast container and trigger hooks."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert 'id="toast-container"' in response.text
        assert "showToast(message, type)" in response.text
        assert 'addEventListener("toast"' in response.text
        assert "htmx:responseError" in response.text

    def test_issues_page_includes_combined_column_visibility_picker(self) -> None:
        """Issues page combines score columns into the column visibility picker."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get("/issues")

        assert response.status_code == 200
        assert ">Columns<" in response.text
        assert ">Scores<" not in response.text
        assert 'id="columns-hidden"' in response.text
        assert 'name="scores" id="scores-hidden"' in response.text
        assert 'value="actionability"' in response.text
        assert 'value="complexity"' in response.text
        assert 'value="impact"' in response.text
        assert 'value="confidence"' in response.text
        assert 'src="/static/js/issue-columns.js"' in response.text
        assert 'data-col="issue"' in response.text
        assert 'data-col="summary"' in response.text


class TestIssueTablePartial:
    """Tests for the issue table partial route."""

    def test_issue_table_shows_closed_and_unevaluated_states(self) -> None:
        """Closed rows render state plus dash badges, while open unevaluated rows use question marks."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        now = datetime.now(tz=UTC)
        context = {
            "issues": [
                IssueView(
                    id=1,
                    project_name="snapcraft",
                    source="github",
                    external_id="10",
                    title="Closed regression",
                    author="alice",
                    issue_type="issue",
                    state="closed",
                    url="https://example.test/issues/10",
                    summary="Fixed by the packaging refresh and closed after verification.",
                    suggested_action=None,
                    suggested_action_reason=None,
                    scores={},
                    age_days=12,
                    created_at=now,
                    updated_at=now,
                ),
                IssueView(
                    id=2,
                    project_name="snapcraft",
                    source="github",
                    external_id="11",
                    title="Open unevaluated issue",
                    author="bob",
                    issue_type="issue",
                    state="open",
                    url="https://example.test/issues/11",
                    summary=None,
                    suggested_action=None,
                    suggested_action_reason=None,
                    scores={},
                    age_days=2,
                    created_at=now,
                    updated_at=now,
                ),
            ],
            "project_names": ["snapcraft"],
            "filter_project": "",
            "filter_source": "",
            "filter_state": "open",
            "filter_type": "",
            "filter_action": "",
            "filter_author_role": "",
            "filter_search": "",
            "sort_by": "number",
            "page": 1,
            "total_pages": 1,
            "per_page": 100,
            "filter_scores": "impact,actionability",
            "active_scores": ["impact", "actionability"],
            "all_scores": ALL_SCORES,
            "filter_llm_status": "",
            "total_count": 2,
        }

        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context),
        ):
            with TestClient(app) as client:
                response = client.get("/issues/table")

        assert response.status_code == 200
        assert (
            '#10</a>\n          <br><span style="color:var(--app-text-muted);font-size:0.8em;">closed</span>'
            in response.text
        )
        assert (
            response.text.count(
                'class="score-badge" style="background: var(--app-chip-background);'
                ' color: var(--app-chip-text);">-</span>'
            )
            >= 2
        )
        assert (
            response.text.count(
                'class="score-badge" style="background: var(--app-chip-background);'
                ' color: var(--app-chip-text);">?</span>'
            )
            >= 2
        )

    def test_issue_table_sort_indicators_direction(self) -> None:
        """Score columns default to descending (arrow down), text columns default to ascending."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        base_context = {
            "issues": [],
            "project_names": ["snapcraft"],
            "filter_project": "",
            "filter_source": "",
            "filter_state": "open",
            "filter_type": "",
            "filter_action": "",
            "filter_author_role": "",
            "filter_search": "",
            "page": 1,
            "total_pages": 1,
            "per_page": 100,
            "filter_scores": "impact",
            "active_scores": ["impact"],
            "all_scores": ALL_SCORES,
            "filter_llm_status": "",
            "total_count": 0,
        }

        # 1. Sorted by impact (default descending)
        context_impact = dict(base_context, sort_by="impact")
        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context_impact),
        ):
            with TestClient(app) as client:
                resp = client.get("/issues/table")
        assert 'data-col="impact"' in resp.text
        assert (
            'data-col="impact" data-tooltip="Value/severity of fixing or merging (0=none, 100=critical/huge)" tabindex="0"\n            aria-sort="descending"'
            in resp.text
        )
        assert 'hx-vals=\'{"sort": "-impact"}\'' in resp.text

        # 2. Sorted by -impact (inverted to ascending)
        context_impact_asc = dict(base_context, sort_by="-impact")
        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context_impact_asc),
        ):
            with TestClient(app) as client:
                resp = client.get("/issues/table")
        assert (
            'data-col="impact" data-tooltip="Value/severity of fixing or merging (0=none, 100=critical/huge)" tabindex="0"\n            aria-sort="ascending"'
            in resp.text
        )
        assert 'hx-vals=\'{"sort": "impact"}\'' in resp.text

        # 3. Sorted by title (default ascending)
        context_title = dict(base_context, sort_by="title")
        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context_title),
        ):
            with TestClient(app) as client:
                resp = client.get("/issues/table")
        assert 'data-col="title" \n            aria-sort="ascending"' in resp.text
        assert 'hx-vals=\'{"sort": "-title"}\'' in resp.text

    def test_issue_table_partial_uses_shared_context_builder(self) -> None:
        """The table partial route delegates context building to the shared helper."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        context = {
            "issues": [],
            "project_names": ["snapcraft"],
            "filter_project": "snapcraft",
            "filter_source": "github",
            "filter_state": "open",
            "filter_type": "issue",
            "filter_action": "needs_review",
            "filter_author_role": "maintainer",
            "filter_search": "core24",
            "sort_by": "title",
            "page": 2,
            "total_pages": 3,
            "per_page": 250,
            "filter_scores": "readiness",
            "active_scores": ["readiness"],
            "all_scores": ALL_SCORES,
            "filter_llm_status": "partial_llm",
            "total_count": 12,
        }

        with patch(
            "craft_dashboard.routes.issues._build_issue_context",
            AsyncMock(return_value=context),
        ) as build_context:
            with TestClient(app) as client:
                response = client.get(
                    "/issues/table?project=snapcraft&source=github&type=issue"
                    "&action=needs_review&author_role=maintainer&sort=title"
                    "&page=2&search=core24&per_page=250&scores=readiness"
                    "&llm_status=partial_llm"
                )

        assert response.status_code == 200
        build_context.assert_awaited_once()
        kwargs = build_context.await_args.kwargs
        assert kwargs["scores"] == "readiness"
        assert kwargs["filters"] == IssueFilters(
            project="snapcraft",
            source="github",
            state="open",
            issue_type="issue",
            action="needs_review",
            author_role="maintainer",
            sort_by="title",
            page=2,
            search="core24",
            items_per_page=250,
            llm_status="partial_llm",
        )


class TestSemanticSearchQueryCap:
    """Tests for the semantic search query length cap and rate-limit cost."""

    def test_search_query_over_max_length_returns_422(self) -> None:
        """A search query longer than the configured cap is rejected."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        too_long = "a" * 201

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get(f"/issues?search={too_long}")

        assert response.status_code == 422

    def test_table_partial_search_query_over_max_length_returns_422(self) -> None:
        """The /issues/table partial enforces the same search query length cap."""
        app = create_app()
        app.dependency_overrides[get_db_session] = _override_issue_db_session
        too_long = "a" * 201

        with (
            patch.object(IssueRepository, "search", return_value=EMPTY_QUERY_RESULT),
            patch.object(
                IssueRepository, "get_project_names", return_value=["snapcraft"]
            ),
        ):
            with TestClient(app) as client:
                response = client.get(f"/issues/table?search={too_long}")

        assert response.status_code == 422


class TestSemanticSearchRateLimitCost:
    """Tests for the rate-limit cost function used by the search endpoints."""

    def test_cost_is_zero_without_search_query(self) -> None:
        """Requests without a search query cost nothing against the rate limit."""
        request = SimpleNamespace(query_params={})
        assert _semantic_search_cost(request) == 0

    def test_cost_is_zero_for_blank_search_query(self) -> None:
        """A blank/whitespace-only search query also costs nothing."""
        request = SimpleNamespace(query_params={"search": "   "})
        assert _semantic_search_cost(request) == 0

    def test_cost_is_one_with_search_query(self) -> None:
        """A non-empty search query costs 1 against the rate limit."""
        request = SimpleNamespace(query_params={"search": "core24"})
        assert _semantic_search_cost(request) == 1


class TestRunSemanticSearch:
    """Tests for the _run_semantic_search helper."""

    async def _run(self, **overrides):
        filters = IssueFilters(search="core24")
        kwargs = {
            "session": _IssueSession(),
            "filters": filters,
            "embedding_api_key": "test-key",
            "embedding_model": "openai/text-embedding-3-small",
            "top_n": 10,
            "similarity_threshold": 0.7,
        }
        kwargs.update(overrides)
        return await _run_semantic_search(**kwargs)

    async def test_returns_empty_without_search_query(self) -> None:
        """No search text means no semantic search is attempted."""
        result = await self._run(filters=IssueFilters(search="   "))
        assert result == []

    async def test_returns_empty_without_api_key(self) -> None:
        """No embedding API key means no semantic search is attempted."""
        result = await self._run(embedding_api_key="")
        assert result == []

    async def test_returns_empty_and_logs_on_embed_failure(self) -> None:
        """An embedding failure is swallowed and treated as no results."""
        with patch("craft_dashboard.routes.issues.EmbeddingClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.embed.side_effect = RuntimeError("boom")
            mock_client_cls.return_value = mock_client

            result = await self._run()

        assert result == []
        mock_client.close.assert_awaited_once()

    async def test_returns_empty_and_logs_on_query_failure(self) -> None:
        """A repository query failure is swallowed and treated as no results."""
        with (
            patch("craft_dashboard.routes.issues.EmbeddingClient") as mock_client_cls,
            patch.object(
                IssueRepository,
                "semantic_search",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
        ):
            mock_client = AsyncMock()
            mock_client.embed.return_value = [0.1] * 1024
            mock_client_cls.return_value = mock_client

            result = await self._run()

        assert result == []

    async def test_returns_repository_results_on_success(self) -> None:
        """A successful embed + query returns the repository's semantic matches."""
        expected = [
            IssueView(
                id=99,
                project_name="snapcraft",
                source="github",
                external_id="42",
                title="Related issue",
                author="bob",
                issue_type="issue",
                state="open",
                url="https://example.test/issues/42",
                summary=None,
                suggested_action=None,
                suggested_action_reason=None,
                scores={},
                age_days=1,
            )
        ]
        with (
            patch("craft_dashboard.routes.issues.EmbeddingClient") as mock_client_cls,
            patch.object(
                IssueRepository,
                "semantic_search",
                AsyncMock(return_value=expected),
            ) as mock_search,
        ):
            mock_client = AsyncMock()
            mock_client.embed.return_value = [0.1] * 1024
            mock_client_cls.return_value = mock_client

            result = await self._run()

        assert result == expected
        mock_search.assert_awaited_once()
        mock_client.close.assert_awaited_once()


class TestBuildOriginalIssueUrl:
    """Tests for _build_original_issue_url."""

    def test_uses_stored_url_if_present(self) -> None:
        issue = {
            "source": "github",
            "project_name": "craft-providers",
            "external_id": "42",
            "url": "https://github.com/custom-org/craft-providers/pull/42",
            "issue_type": "pull_request",
        }
        assert (
            _build_original_issue_url(issue)
            == "https://github.com/custom-org/craft-providers/pull/42"
        )

    def test_builds_launchpad_url(self) -> None:
        issue = {
            "source": "launchpad",
            "project_name": "snapcraft (launchpad)",
            "external_id": "1876370",
            "url": None,
            "issue_type": "issue",
        }
        assert (
            _build_original_issue_url(issue)
            == "https://bugs.launchpad.net/snapcraft/+bug/1876370"
        )

    def test_builds_pull_request_url_for_prs(self) -> None:
        issue = {
            "source": "github",
            "project_name": "snapcraft",
            "external_id": "100",
            "url": None,
            "issue_type": "pull_request",
            "is_pr": True,
        }
        assert (
            _build_original_issue_url(issue)
            == "https://github.com/canonical/snapcraft/pull/100"
        )

    def test_builds_issue_url_for_issues(self) -> None:
        issue = {
            "source": "github",
            "project_name": "snapcraft",
            "external_id": "101",
            "url": None,
            "issue_type": "issue",
            "is_pr": False,
        }
        assert (
            _build_original_issue_url(issue)
            == "https://github.com/canonical/snapcraft/issues/101"
        )
