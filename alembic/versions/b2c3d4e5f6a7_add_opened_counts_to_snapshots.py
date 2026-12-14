"""add opened_* per-day counts to snapshots

Mirrors the closed_* family: items created on the snapshot date, split by
author group, so the trends page can chart issues opened and closed per
week side by side.

Revision ID: b2c3d4e5f6a7
Revises: f6a5b4c3d2e1
Create Date: 2026-12-14 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a7"
down_revision: str | None = "f6a5b4c3d2e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "snapshots",
        sa.Column("opened_issues", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column("opened_prs", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "opened_issues_external", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "opened_issues_internal", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "opened_prs_external", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "opened_prs_internal", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column(
            "opened_issues_bots", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "snapshots",
        sa.Column("opened_prs_bots", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("snapshots", "opened_prs_bots")
    op.drop_column("snapshots", "opened_issues_bots")
    op.drop_column("snapshots", "opened_prs_internal")
    op.drop_column("snapshots", "opened_prs_external")
    op.drop_column("snapshots", "opened_issues_internal")
    op.drop_column("snapshots", "opened_issues_external")
    op.drop_column("snapshots", "opened_prs")
    op.drop_column("snapshots", "opened_issues")
