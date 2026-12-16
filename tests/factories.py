"""Shared factories for test models."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

from craft_dashboard.llm.content_hash import compute_content_hash
from craft_dashboard.models.eval_token import EvalApiToken
from craft_dashboard.models.issue import Issue
from craft_dashboard.models.llm_evaluation import LLMEvaluation
from craft_dashboard.models.project import Project


def make_project(
    *,
    name: str = "snapcraft",
    category: str = "application",
    github_org: str = "canonical",
    display_order: int = 1,
    **kwargs: Any,
) -> Project:
    """Build a Project model with sensible defaults for tests."""
    return Project(
        name=name,
        category=category,
        github_org=github_org,
        display_order=display_order,
        **kwargs,
    )


def make_issue(
    *,
    project_id: int = 1,
    source: str = "github",
    external_id: str = "1",
    issue_type: str = "issue",
    title: str = "Test issue",
    body: str = "Test body",
    state: str = "open",
    author: str = "test-user",
    author_is_maintainer: bool = False,
    author_is_bot: bool = False,
    labels: list[str] | None = None,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    url: str = "",
    comments: list[dict[str, Any]] | None = None,
    metadata_: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Issue:
    """Build an Issue model with defaults shared across tests."""
    now = datetime.now(tz=UTC)
    resolved_labels = [] if labels is None else labels
    resolved_comments = [] if comments is None else comments
    resolved_metadata = {} if metadata_ is None else metadata_
    kwargs.setdefault(
        "content_hash",
        compute_content_hash(
            title,
            body,
            state,
            resolved_labels,
            resolved_comments,
            pr_details=resolved_metadata or None,
        ),
    )
    return Issue(
        project_id=project_id,
        source=source,
        external_id=external_id,
        issue_type=issue_type,
        title=title,
        body=body,
        state=state,
        author=author,
        author_is_maintainer=author_is_maintainer,
        author_is_bot=author_is_bot,
        labels=resolved_labels,
        created_at=created_at or now - timedelta(days=10),
        updated_at=updated_at or now,
        url=url or f"https://github.com/canonical/test/issues/{external_id}",
        metadata_=resolved_metadata,
        comments=resolved_comments,
        last_fetched_at=now,
        **kwargs,
    )


def make_issue_dict(
    *,
    issue_type: str = "issue",
    state: str = "open",
    author: str = "user1",
    author_is_bot: bool = False,
    labels: list[str] | None = None,
    created_at: datetime | None = None,
    closed_at: datetime | None = None,
    **kwargs: Any,
) -> dict:
    """Build an issue payload in the shape the snapshot counters read.

    Single source for the dict shape ``compute_snapshot_counts`` and
    ``_filter_issues_for_date`` consume: created_at/closed_at as
    datetimes (the counters derive calendar-day ages and same-day events
    from them), the persisted state, and the author-classification
    inputs. Tests that need a fixed reference date compute the
    datetimes themselves so the fixtures stay deterministic.
    """
    return {
        "issue_type": issue_type,
        "state": state,
        "author": author,
        "author_is_bot": author_is_bot,
        "labels": [] if labels is None else labels,
        "created_at": created_at,
        "closed_at": closed_at,
        **kwargs,
    }


def make_snapshot_issue(
    *,
    project_id: int = 1,
    source: str = "github",
    external_id: str = "1",
    issue_type: str = "issue",
    state: str = "open",
    author: str = "test-author",
    author_is_bot: bool = False,
    labels: list[str] | None = None,
    created_at: datetime | None = None,
    closed_at: datetime | None = None,
    **kwargs: Any,
) -> Issue:
    """Build an ORM Issue carrying the columns the backfill reads.

    Mirrors :func:`make_issue_dict`'s fields in the row shape
    ``scripts/backfill_snapshots.py`` selects (attribute access on its
    narrow projection), so script tests and counter tests cannot drift
    on which fields author classification depends on. ``created_at``
    defaults to now-minus-30d like :func:`make_issue`; snapshot tests
    pass deterministic dates.
    """
    now = datetime.now(tz=UTC)
    return Issue(
        project_id=project_id,
        source=source,
        external_id=external_id,
        issue_type=issue_type,
        title="test",
        state=state,
        author=author,
        author_is_bot=author_is_bot,
        labels=[] if labels is None else labels,
        created_at=created_at or now - timedelta(days=30),
        closed_at=closed_at,
        last_fetched_at=now,
        **kwargs,
    )


def make_evaluation(
    *,
    issue_id: int = 1,
    model_name: str = "test-model",
    summary: str = "Test summary",
    suggested_action: str | None = "needs_triage",
    scores: dict[str, Any] | None = None,
    suggested_action_reason: str | None = "Test reason",
    tokens_used: int = 10,
    prompt_tokens: int = 6,
    completion_tokens: int = 4,
    llm_backend: str = "test-backend",
    evaluated_at: datetime | None = None,
    issue_data_hash: str | None = None,
    eval_type: str | None = None,
    latest: bool = True,
    **kwargs: Any,
) -> LLMEvaluation:
    """Build an LLMEvaluation model with defaults shared across tests."""
    now = datetime.now(tz=UTC)
    scores_dict = {} if scores is None else scores
    if eval_type is None:
        eval_type = (
            "summary" if (suggested_action is None and not scores_dict) else "scoring"
        )
    return LLMEvaluation(
        issue_id=issue_id,
        model_name=model_name,
        summary=summary,
        suggested_action=suggested_action,
        suggested_action_reason=suggested_action_reason,
        scores=scores_dict,
        tokens_used=tokens_used,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        llm_backend=llm_backend,
        evaluated_at=evaluated_at or now,
        issue_data_hash=issue_data_hash or f"hash-{issue_id}",
        eval_type=eval_type,
        latest=latest,
        **kwargs,
    )


def make_eval_token(
    *,
    token_id: str = "test-token",
    name: str = "Test Token",
    raw_token: str = "test-eval-token",
    permissions: list[str] | None = None,
    is_active: bool = True,
    **kwargs: Any,
) -> EvalApiToken:
    """Build an EvalApiToken model with sensible defaults for tests."""
    resolved_id = kwargs.pop("id", token_id)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    token_prefix = f"{raw_token[:8]}..."
    perms = ["eval:write", "eval:admin"] if permissions is None else permissions
    return EvalApiToken(
        id=resolved_id,
        name=name,
        token_hash=token_hash,
        token_prefix=token_prefix,
        permissions=perms,
        is_active=is_active,
        **kwargs,
    )
