"""Store Director tool contracts and exact request fragments without repeated bodies."""

import sqlalchemy as sa
from alembic import op

revision = "0007_director_request_journal"
down_revision = "0006_director_memory_promotions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "director_tool_contracts",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.CHAR(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("project_id", "digest"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
    )
    op.create_table(
        "director_request_fragments",
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("digest", sa.CHAR(64), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("turn_id", "project_id", "digest"),
        sa.ForeignKeyConstraint(
            ["turn_id", "project_id"], ["director_turns.id", "director_turns.project_id"],
            ondelete="CASCADE", name="fk_director_request_fragment_turn_scope",
        ),
    )


def downgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Director request evidence must be checked before downgrading")
    connection = op.get_bind()
    if connection.scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM director_request_fragments)
            OR EXISTS (SELECT 1 FROM director_tool_contracts)
    """)):
        raise RuntimeError("Restore a verified backup before removing Director request evidence")
    op.drop_table("director_request_fragments")
    op.drop_table("director_tool_contracts")
