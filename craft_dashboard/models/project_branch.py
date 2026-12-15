"""Registry of tracked branches observed on GitHub.

The releases pass lists GitHub's branches on every run; this table records
which of the tracked branches (main + hotfix/*) were actually seen.
Collection only upserts rows, so without this registry a branch deleted on
GitHub would keep living in Release and Dependency rows forever, and the
dependency collector would keep fetching from it.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from craft_dashboard.models.base import Base


class ProjectBranch(Base):
    """One tracked branch (main or hotfix/*) for a project.

    ``is_active`` reflects the branch's presence on GitHub as of the last
    releases pass. Views treat a *missing* registry row as active: until the
    first pass after deploy has spoken, absence of information must not hide
    existing data.
    """

    __tablename__ = "project_branches"
    __table_args__ = (UniqueConstraint("project_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("projects.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def __repr__(self) -> str:
        """Return a string representation."""
        return (
            f"<ProjectBranch(project_id={self.project_id}, name={self.name!r}, "
            f"is_active={self.is_active})>"
        )
