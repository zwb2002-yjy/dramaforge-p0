"""Require settlement of legacy Director work before replacing the runtime."""

from alembic import op

revision = "0008_director_runtime_cutover"
down_revision = "0007_director_request_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE director_turns IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        DO $$
        DECLARE unfinished bigint;
        BEGIN
            SELECT count(*) INTO unfinished
            FROM director_turns
            WHERE status IN ('queued', 'thinking', 'awaiting_user', 'awaiting_execution')
              AND (engine_version LIKE 'langgraph:%' OR state_schema_version IN (
                  'director-agent-v1', 'director-agent-v2',
                  'director-runtime-state-v1', 'director-runtime-state-v2'
              ));
            IF unfinished > 0 THEN
                RAISE EXCEPTION 'Settle % unfinished legacy Director turns before upgrading',
                    unfinished;
            END IF;
        END $$
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE director_turns IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM director_turns WHERE state_schema_version IN (
                'director-agent-loop-v1', 'director-workflow-steps-v1'
            )) THEN
                RAISE EXCEPTION 'Restore a verified backup before reverting the Director runtime';
            END IF;
        END $$
    """)
