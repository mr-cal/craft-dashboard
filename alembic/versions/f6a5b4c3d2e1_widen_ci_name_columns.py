"""widen ci_workflow_runs.workflow_name and ci_job_failures.job_name to text

Workflow and job names arrive from GitHub unbounded: dependabot "Graph
Update" workflow names embed the full list of touched paths and exceed
varchar(255), aborting the whole CI phase with StringDataRightTruncationError
before any run row for the project could be stored.

Revision ID: f6a5b4c3d2e1
Revises: b7c9d2e4f6a8
Create Date: 2026-12-14 00:00:00.000000

"""

from collections.abc import Sequence

revision: str = "f6a5b4c3d2e1"
down_revision: str | None = "b7c9d2e4f6a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    import sqlalchemy as sa
    from alembic import op

    # varchar -> text is binary-coercible: metadata-only change, no rewrite,
    # existing indexes (both columns are indexed) are preserved.
    op.alter_column(
        "ci_workflow_runs",
        "workflow_name",
        existing_type=sa.String(length=255),
        type_=sa.Text(),
        existing_nullable=False,
    )
    op.alter_column(
        "ci_job_failures",
        "job_name",
        existing_type=sa.String(length=255),
        type_=sa.Text(),
        existing_nullable=False,
    )


def downgrade() -> None:
    import sqlalchemy as sa
    from alembic import op

    # Fails if any stored name already exceeds 255 characters.
    op.alter_column(
        "ci_job_failures",
        "job_name",
        existing_type=sa.Text(),
        type_=sa.String(length=255),
        existing_nullable=False,
    )
    op.alter_column(
        "ci_workflow_runs",
        "workflow_name",
        existing_type=sa.Text(),
        type_=sa.String(length=255),
        existing_nullable=False,
    )
