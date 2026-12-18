"""Store explicit user promotions of scoped memory notes to project rules."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006_director_memory_promotions"
down_revision = "0005_director_task_root"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "director_threads",
        sa.Column(
            "memory_promotions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("director_threads", "memory_promotions")
