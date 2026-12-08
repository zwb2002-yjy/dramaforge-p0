"""Persist Director interjections and the current turn's acceptance gate."""

import sqlalchemy as sa
from alembic import op

revision = "0003_director_interjections"
down_revision = "0002_director_history_search"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("director_turns", sa.Column("interjections_closed_at", sa.DateTime(timezone=True)))
    op.create_table(
        "director_interjections",
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("request_key", sa.String(160), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("turn_id", "sequence"),
        sa.ForeignKeyConstraint(
            ["turn_id", "project_id"], ["director_turns.id", "director_turns.project_id"],
            ondelete="CASCADE", name="fk_director_interjection_turn_scope",
        ),
        sa.ForeignKeyConstraint(["message_id"], ["director_messages.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("turn_id", "request_key", name="uq_director_interjection_request"),
        sa.UniqueConstraint("message_id", name="uq_director_interjection_message"),
        sa.CheckConstraint("sequence > 0", name="ck_director_interjection_sequence"),
    )


def downgrade() -> None:
    op.drop_table("director_interjections")
    op.drop_column("director_turns", "interjections_closed_at")
