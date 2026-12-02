"""Match the ordered scheduler index to the existing dispatch eligibility predicate."""

from alembic import op
from sqlalchemy import text

revision = "20261203_0144"
down_revision = "20261127_0143"
branch_labels = None
depends_on = None


def _replace_index(predicate: str) -> None:
    op.drop_index("idx_node_runs_queued_order", table_name="node_runs")
    op.create_index(
        "idx_node_runs_queued_order",
        "node_runs",
        ["created_at", "id"],
        postgresql_where=text(predicate),
        sqlite_where=text(predicate),
    )


def upgrade() -> None:
    # 0092 expanded queued_node_run_contexts without updating the 0088 index.
    # The due-time test stays in the query: now() cannot be an immutable index predicate.
    _replace_index("status = 'queued' OR (status = 'cancel_requested' AND started_at IS NULL)")


def downgrade() -> None:
    _replace_index("status = 'queued'")
