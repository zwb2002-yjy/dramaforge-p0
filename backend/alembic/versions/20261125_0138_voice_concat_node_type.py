"""Allow PostgreSQL to persist the existing local voice-concat node."""

from alembic import op

revision = "20261125_0138"
down_revision = "20261125_0137"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE node_type ADD VALUE IF NOT EXISTS 'voice_concat' AFTER 'voice'")


def downgrade() -> None:
    op.execute("LOCK TABLE graph_versions, graph_nodes IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM graph_nodes WHERE node_type::text = 'voice_concat'
            ) OR EXISTS (
                SELECT 1 FROM graph_versions
                WHERE jsonb_path_exists(
                    definition::jsonb, '$.nodes[*] ? (@.type == "voice_concat")'
                )
            ) THEN
                RAISE EXCEPTION '0138 downgrade blocked: voice_concat is in use';
            END IF;
        END
        $$;
    """)
    op.execute("ALTER TYPE node_type RENAME TO node_type_with_voice_concat")
    op.execute(
        "CREATE TYPE node_type AS ENUM ("
        "'prompt_compose', 'keyframe', 'identity_review', 'video', 'video_review', "
        "'voice', 'subtitle', 'composite', 'continuity_review', 'export')"
    )
    op.execute(
        "ALTER TABLE graph_nodes ALTER COLUMN node_type TYPE node_type "
        "USING node_type::text::node_type"
    )
    op.execute("DROP TYPE node_type_with_voice_concat")
