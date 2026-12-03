"""Serve the Director diagnostic page read from one Shot-scoped ordered index."""

from alembic import op

revision = "20261203_0145"
down_revision = "20261203_0144"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # trace_query filters one Shot's runs by input_snapshot->>'shot_id' and pages
    # them newest-first. Without a supporting index both the filter and the
    # ordered page load scan the project's accumulated run history. Plain
    # transactional build (no CONCURRENTLY), no row or execution-identity rewrite.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_node_runs_shot_created
        ON public.node_runs (
            project_id,
            ((input_snapshot ->> 'shot_id')),
            created_at DESC,
            id DESC
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.idx_node_runs_shot_created")
