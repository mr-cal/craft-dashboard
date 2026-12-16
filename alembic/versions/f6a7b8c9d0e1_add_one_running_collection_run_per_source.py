"""add one-running-collection-run-per-source guard

Revision ID: f6a7b8c9d0e1
Revises: e7a1c5d9b3f2
Create Date: 2026-12-16 00:00:00.000000

The per-source concurrency guard was check-then-create: a cron invocation and
an admin-triggered refresh could both observe the source free and each create
a "running" CollectionRun, then race the watermark advance. A unique partial
index on (source) WHERE status='running' makes the database reject the second
concurrent run, closing the race atomically.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f6a7b8c9d0e1"
down_revision: str | None = "e7a1c5d9b3f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Clear abandoned "running" rows (crashed or deploy-interrupted runs that
    # never reached cleanup) so the unique index below can be created. Uses
    # the same 6-hour staleness cutoff the concurrency guard applies.
    op.execute(
        "UPDATE collection_runs SET status = 'failed' "
        "WHERE status = 'running' AND started_at < now() - interval '6 hours'"
    )
    op.create_index(
        "uq_collection_runs_one_running_per_source",
        "collection_runs",
        ["source"],
        unique=True,
        postgresql_where="status = 'running'",
    )


def downgrade() -> None:
    op.drop_index(
        "uq_collection_runs_one_running_per_source", table_name="collection_runs"
    )
