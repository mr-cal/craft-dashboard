"""add merged pr snapshot counts

Revision ID: e7a1c5d9b3f2
Revises: c3d4e5f6a7b8
Create Date: 2026-12-15 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a1c5d9b3f2"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Merged PR counts: the subset of closed_prs whose state is "merged".
    # closed_* keeps counting merged and closed-unmerged together, so the
    # trend charts' meaning never shifts. scripts/backfill_snapshots.py
    # populates these for historical dates after the migration.
    op.add_column(
        "snapshots",
        sa.Column("merged_prs", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "merged_prs_external", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "merged_prs_internal", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "merged_prs_bots", sa.Integer(), nullable=False, server_default="0"
        ),
    )


def downgrade() -> None:
    op.drop_column("snapshots", "merged_prs_bots")
    op.drop_column("snapshots", "merged_prs_internal")
    op.drop_column("snapshots", "merged_prs_external")
    op.drop_column("snapshots", "merged_prs")
