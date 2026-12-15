"""add project_branches registry for GitHub branch reconciliation

The releases pass lists GitHub's branches on every run. Recording which
tracked branches (main + hotfix/*) were seen lets views and the dependency
collector stop treating branches deleted on GitHub as if they still exist;
the reconciliation also deletes Dependency rows for vanished branches.

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-15 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a7b8"
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "project_branches",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "name"),
    )
    op.create_index(
        "ix_project_branches_project_id", "project_branches", ["project_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_project_branches_project_id", table_name="project_branches")
    op.drop_table("project_branches")
