"""Persist explicit versions of actor-scoped creative preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0004_director_personal_skill"
down_revision = "0003_director_interjections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "director_personal_skill_revisions",
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source_thread_id", sa.Uuid(), nullable=True),
        sa.Column("source_preference_id", sa.CHAR(64), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("project_id", "actor_id", "version"),
        sa.CheckConstraint("version > 0", name="ck_director_personal_skill_version"),
        sa.CheckConstraint(
            "(source_thread_id IS NULL) = (source_preference_id IS NULL)",
            name="ck_director_personal_skill_source",
        ),
    )


def downgrade() -> None:
    op.drop_table("director_personal_skill_revisions")
