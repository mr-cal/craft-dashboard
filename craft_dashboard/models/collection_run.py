"""Collection run health model."""

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, DateTime, Float, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from craft_dashboard.models.base import Base

if TYPE_CHECKING:
    from craft_dashboard.models.issue import Issue


class CollectionRunStatus(StrEnum):
    """Lifecycle states of a :class:`CollectionRun`.

    A StrEnum, so members are their stored string values: the ``status``
    column stays a plain ``String`` and every existing ``== "running"``-style
    comparison keeps working, while the Python side gets one checked source
    for the state machine instead of string literals scattered across the
    collector, the app startup hook, and the admin service.
    """

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class CollectionRun(Base):
    """Tracks a single collection run for a source."""

    __tablename__ = "collection_runs"

    # At most one "running" row per source: the database-level guard that
    # closes the check-then-create race between concurrent collection
    # invocations (e.g. a cron pass and an admin-triggered refresh). See
    # alembic revision f6a7b8c9d0e1.
    __table_args__ = (
        Index(
            "uq_collection_runs_one_running_per_source",
            "source",
            unique=True,
            postgresql_where=text("status = 'running'"),
            sqlite_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    projects_processed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    issues_collected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    errors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    duration_seconds: Mapped[float | None] = mapped_column(Float)

    # Relationships
    issues: Mapped[list["Issue"]] = relationship(back_populates="collection_run")
