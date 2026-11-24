"""Persist promoted v2 checkpoint positions and durable signal outcomes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261125_0136"
down_revision = "20261124_0135"
branch_labels = None
depends_on = None


def _recovery_scan(*, v2: bool) -> None:
    control_join = (
        "LEFT JOIN director_runtime_controls rc ON rc.turn_id = dt.id AND rc.project_id = p.id"
        if v2 else ""
    )
    v2_expired = (
        """OR (
            dt.turn_kind = 'agent' AND dt.status = 'thinking'
            AND dt.state_schema_version = 'director-agent-v2'
            AND (rc.lease_expires_at IS NULL OR rc.lease_expires_at <= now())
        )""" if v2 else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION app.recoverable_director_turn_contexts(
          p_limit integer, p_stale_before timestamptz
        )
        RETURNS TABLE(turn_id uuid, owner_user_id uuid, workspace_id uuid, project_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
        AS $$
          SELECT dt.id, w.owner_user_id, w.id, p.id
          FROM director_turns dt
          JOIN projects p ON p.id = dt.project_id
          JOIN workspaces w ON w.id = p.workspace_id
          {control_join}
          WHERE dt.status IN ('queued', 'thinking', 'awaiting_user', 'awaiting_execution')
            AND (
              (dt.deadline IS NOT NULL AND dt.deadline <= now())
              OR (
                dt.status = 'thinking' AND dt.transport_status = 'submission_started'
                AND dt.updated_at < p_stale_before
              )
              OR (
                dt.turn_kind = 'agent' AND dt.status = 'thinking'
                AND dt.agent_lease_expires_at IS NOT NULL AND dt.agent_lease_expires_at <= now()
              )
              {v2_expired}
            )
          ORDER BY dt.updated_at, dt.id
          LIMIT GREATEST(p_limit, 0)
        $$
    """)


def upgrade() -> None:
    op.add_column("director_runtime_controls", sa.Column("checkpoint_ref", JSONB, nullable=True))
    op.create_check_constraint("ck_director_runtime_checkpoint_ref", "director_runtime_controls", """
        checkpoint_ref IS NULL OR (
            jsonb_typeof(checkpoint_ref) = 'object'
            AND checkpoint_ref->>'thread_id' =
                'dramaforge:' || project_id || ':' || turn_id || ':' || runtime_execution_id ||
                ':epoch:' || (checkpoint_ref->>'lease_epoch')
            AND length(checkpoint_ref->>'thread_id') <= 240
            AND length(checkpoint_ref->>'checkpoint_ns') <= 120
            AND length(checkpoint_ref->>'checkpoint_id') BETWEEN 1 AND 200
            AND (checkpoint_ref->>'state_hash') ~ '^[a-f0-9]{64}$'
            AND checkpoint_ref->>'engine_version' = engine_version
            AND checkpoint_ref->>'state_schema_version' = state_schema_version
            AND state_schema_version IN ('director-agent-v2', 'director-runtime-state-v2')
            AND jsonb_typeof(checkpoint_ref->'lease_epoch') = 'number'
            AND (checkpoint_ref->>'lease_epoch') ~ '^[1-9][0-9]*$'
            AND jsonb_typeof(checkpoint_ref->'runtime_revision') = 'number'
            AND (checkpoint_ref->>'runtime_revision') ~ '^[1-9][0-9]*$'
        ) IS TRUE
    """)
    table = "director_runtime_signal_claims"
    op.add_column(table, sa.Column("request_hash", sa.CHAR(64), nullable=True))
    op.add_column(table, sa.Column("outcome", sa.String(16), nullable=True))
    op.add_column(table, sa.Column("applied_runtime_revision", sa.Integer(), nullable=True))
    op.add_column(table, sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint("ck_director_runtime_signal_outcome", table, """
        (
            (outcome IS NULL AND settled_at IS NULL AND applied_runtime_revision IS NULL) OR
            (outcome = 'applied' AND settled_at IS NOT NULL AND applied_runtime_revision > 0) OR
            (outcome = 'obsolete' AND settled_at IS NOT NULL AND
                (applied_runtime_revision IS NULL OR applied_runtime_revision > 0))
        ) IS TRUE
    """)
    op.execute("GRANT SELECT (turn_id, project_id, lease_expires_at) "
               "ON director_runtime_controls TO dramaforge_worker_resolver")
    _recovery_scan(v2=True)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM director_runtime_controls
              WHERE state_schema_version IN ('director-agent-v2', 'director-runtime-state-v2'))
          THEN
            RAISE EXCEPTION 'DIRECTOR_RUNTIME_V2_REQUIRES_ARCHIVE_BEFORE_DOWNGRADE';
          END IF;
        END
        $$
    """)
    _recovery_scan(v2=False)
    op.execute("REVOKE SELECT (turn_id, project_id, lease_expires_at) "
               "ON director_runtime_controls FROM dramaforge_worker_resolver")
    table = "director_runtime_signal_claims"
    op.drop_constraint("ck_director_runtime_signal_outcome", table, type_="check")
    for name in ("settled_at", "applied_runtime_revision", "outcome", "request_hash"):
        op.drop_column(table, name)
    op.drop_constraint(
        "ck_director_runtime_checkpoint_ref", "director_runtime_controls", type_="check",
    )
    op.drop_column("director_runtime_controls", "checkpoint_ref")
