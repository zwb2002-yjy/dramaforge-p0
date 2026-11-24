"""Bounded ownership discovery for local render interruption and legacy export reconciliation."""

from alembic import op

revision = "20261124_0132"
down_revision = "20261123_0131"
branch_labels = None
depends_on = None

_FN = "app.local_render_recovery_contexts(integer)"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION app.local_render_recovery_contexts(p_limit integer)
        RETURNS TABLE(node_run_id uuid) LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp AS $$
          SELECT n.id FROM public.node_runs n JOIN public.graph_nodes g ON g.id=n.graph_node_id
          WHERE g.node_key IN ('final_film_assembly','edit_session_render') AND (
             (n.status IN ('running','cancel_requested') AND n.result_artifact_id IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM public.provider_operations o WHERE o.node_run_id=n.id AND
                (o.actual_provider IS DISTINCT FROM 'local_ffmpeg' OR o.provider_operation_id IS NOT NULL
                 OR o.operation_kind NOT IN ('final_film.compose','edit_session.compose')))

              AND coalesce(n.started_at,n.created_at)<now()-interval '31 minutes')
             OR (n.status IN ('failed','cancelled') AND EXISTS(
                 SELECT 1 FROM public.exports e WHERE e.render_node_run_id=n.id
                   AND e.project_id=n.project_id AND e.result_artifact_id IS NULL
                   AND e.status NOT IN ('failed','cancelled')))
          ) ORDER BY n.updated_at,n.id LIMIT least(greatest(p_limit,0),50)
        $$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {_FN} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FN} TO dramaforge,dramaforge_app")
    _upload_scan(
        "o.operation_kind IN ('final_film.compose','edit_session.compose') "
        "AND o.actual_provider='local_ffmpeg' AND o.provider_operation_id IS NULL"
    )


def _upload_scan(predicate: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION app.final_film_upload_contexts(p_limit integer)
        RETURNS TABLE(node_run_id uuid)
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
          SELECT o.node_run_id FROM public.provider_operations o WHERE {predicate}
            AND jsonb_array_length(COALESCE(o.request_summary->'upload_objects','[]'::jsonb))>0
            AND (o.status IN ('succeeded','failed','cancelled') OR (o.status='submission_started'
                 AND o.submitted_at<now()-interval '31 minutes'))
          ORDER BY o.updated_at,o.created_at,o.id LIMIT least(greatest(p_limit,0),50)
        $$""")


def downgrade() -> None:
    _upload_scan("o.operation_kind='final_film.compose'")
    op.execute(f"DROP FUNCTION {_FN}")
