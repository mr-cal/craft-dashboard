"""Admin service queries."""

from __future__ import annotations

from typing import TYPE_CHECKING

from craft_dashboard.services.admin_collection import CollectionAdminMixin
from craft_dashboard.services.admin_commits import CommitScanAdminMixin
from craft_dashboard.services.admin_evaluations import EvaluationAdminMixin
from craft_dashboard.services.admin_tokens import TokenAdminMixin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class AdminService(
    TokenAdminMixin,
    CollectionAdminMixin,
    EvaluationAdminMixin,
    CommitScanAdminMixin,
):
    """Service for admin dashboard data access.

    One mixin module per admin concern (token usage, collection health,
    LLM evaluations, commit scans); each owns its queries and imports its
    payload types from ``admin_types``. The mixins compose here so callers
    keep a single ``AdminService(session)`` dependency.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
