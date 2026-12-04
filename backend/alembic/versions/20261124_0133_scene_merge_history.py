"""Retain the immutable pre-merge snapshots within the original project."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261124_0133"
down_revision = "20261124_0132"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scene_merge_history",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("episode_id", sa.Uuid(), nullable=False),
        sa.Column("kept_scene_id", sa.Uuid(), nullable=False),
        sa.Column("absorbed_scene_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("preview_fingerprint", sa.CHAR(64), nullable=False),
        sa.Column("before", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "ix_scene_merge_history_episode",
        "scene_merge_history",
        ["project_id", "episode_id", "created_at"],
    )
    op.execute("ALTER TABLE scene_merge_history ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE scene_merge_history FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY scene_merge_history_scope ON scene_merge_history "
        "USING (project_id = app.current_project_id()) WITH CHECK (project_id = app.current_project_id())"
    )
    op.execute("REVOKE ALL ON scene_merge_history FROM PUBLIC,dramaforge_app")
    op.execute("GRANT SELECT,INSERT ON scene_merge_history TO dramaforge_app")


def downgrade() -> None:
    # A populated archive is the only record of absorbed scenes.
    op.execute("LOCK TABLE scene_merge_history IN ACCESS EXCLUSIVE MODE")
    op.execute("SET LOCAL row_security = off")
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM scene_merge_history)")):
        raise RuntimeError("SCENE_MERGE_HISTORY_NOT_EMPTY")
    op.drop_table("scene_merge_history")
