"""Token-usage queries for the admin dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from craft_dashboard.models.llm_evaluation import LLMEvaluation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from craft_dashboard.services.admin_types import TokenStats


class TokenAdminMixin:
    """LLM token usage statistics for the admin dashboard."""

    if TYPE_CHECKING:
        session: AsyncSession

    async def get_token_stats(self, days: int | None = None) -> TokenStats:
        """Get token usage statistics, optionally filtered to last N days."""
        query = select(
            func.count(LLMEvaluation.id).label("evaluations"),
            func.sum(LLMEvaluation.tokens_used).label("tokens"),
            func.sum(LLMEvaluation.prompt_tokens).label("prompt_tokens"),
            func.sum(LLMEvaluation.completion_tokens).label("completion_tokens"),
            func.sum(LLMEvaluation.embedding_tokens).label("embedding_tokens"),
        )
        if days is not None:
            query = query.where(
                LLMEvaluation.evaluated_at >= datetime.now(UTC) - timedelta(days=days)
            )

        row = (await self.session.execute(query)).one()
        return {
            "evaluations": row.evaluations or 0,
            "tokens": row.tokens or 0,
            "prompt_tokens": row.prompt_tokens or 0,
            "completion_tokens": row.completion_tokens or 0,
            "embedding_tokens": row.embedding_tokens or 0,
        }

    async def get_lifetime_token_stats(self) -> TokenStats:
        """Get lifetime token usage statistics."""
        return await self.get_token_stats()

    async def get_seven_day_token_stats(self) -> TokenStats:
        """Get token usage for the last 7 days."""
        return await self.get_token_stats(days=7)
