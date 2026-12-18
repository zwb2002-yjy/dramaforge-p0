"""Retain the active task's original Director user message."""

import sqlalchemy as sa
from alembic import op

revision = "0005_director_task_root"
down_revision = "0004_director_personal_skill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("director_turns", sa.Column("task_root_message_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_director_turn_task_root_message", "director_turns", "director_messages",
        ["task_root_message_id"], ["id"], ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_director_turn_task_root_message", "director_turns", type_="foreignkey",
    )
    op.drop_column("director_turns", "task_root_message_id")
