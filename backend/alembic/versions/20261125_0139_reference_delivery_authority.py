"""Require the original destination and current policy at token redemption."""

from alembic import op

revision = "20261125_0139"
down_revision = "20261125_0138"
branch_labels = None
depends_on = None

_FUNCTION = "app.artifact_reference_for_token(text)"
_PREVIOUS = "app.pre0139_artifact_reference_for_token(text)"
_ROLES = "dramaforge,dramaforge_app"

_READ = """
CREATE FUNCTION app.artifact_reference_for_token(p_token_hash text)
RETURNS TABLE(artifact_id uuid, project_id uuid, object_key text, mime_type varchar,
              content_hash varchar, expires_at timestamptz, publication_id uuid,
              publication_item_id uuid, public_asset_link_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
    WITH authorized AS MATERIALIZED (
        SELECT t.artifact_id
        FROM public.artifact_reference_tokens t
        JOIN public.projects p ON p.id=t.project_id AND p.workspace_id=t.workspace_id
        JOIN public.artifacts a ON a.id=t.artifact_id AND a.project_id=p.id
        JOIN public.node_runs n ON n.id=t.created_by_run_id AND n.project_id=p.id
        JOIN public.provider_operations o ON o.node_run_id=n.id AND o.attempt_no=n.attempt_no
        JOIN public.provider_model_bindings b ON b.id=o.model_binding_id
            AND b.workspace_id=p.workspace_id AND b.enabled
        JOIN public.provider_connections c ON c.id=b.connection_id AND c.id=o.connection_id
            AND c.workspace_id=p.workspace_id AND c.enabled
        JOIN public.provider_connection_revisions r ON r.id=o.provider_connection_revision_id
            AND r.connection_id=c.id
        JOIN public.provider_destination_revisions d ON d.workspace_id=p.workspace_id
            AND d.binding_ref=b.id::text
            AND d.id::text=t.egress_admission->>'destination_revision_id'
        LEFT JOIN public.project_egress_policy_heads h ON h.project_id=p.id
        LEFT JOIN public.project_egress_policy_revisions s ON s.id=h.current_revision_id
            AND s.project_id=p.id AND s.revision=h.revision
        CROSS JOIN LATERAL (
            SELECT t.egress_admission->'authority' AS original,
                   n.input_snapshot->'execution_identity' AS execution,
                   o.request_summary->'egress_admission' AS admission
        ) f
        WHERE t.token_hash=p_token_hash AND t.expires_at>now() AND p.deleted_at IS NULL
          AND a.artifact_type='image' AND a.mime_type LIKE 'image/%'
          AND t.egress_admission->'schema_version'='2'::jsonb
          AND t.egress_admission->>'decision'='allowed'
          AND t.egress_admission->>'purpose'='reference_delivery'
          AND t.egress_admission->>'artifact_hash'=a.content_hash
          AND t.egress_admission->'attempt_no'=to_jsonb(n.attempt_no)
          AND f.original->>'destination_revision_id'=d.id::text
          AND f.original->>'model_binding_id'=b.id::text
          AND f.original->>'connection_revision_id'=r.id::text
          AND f.original->>'processing_location'=d.processing_location
          AND t.egress_admission->>'processing_location'=d.processing_location
          AND f.original->>'catalog_entry_id'=b.catalog_entry_id::text
          AND f.original->>'manifest_hash'=b.capability_manifest_hash
          AND f.original->>'invoke_model_value'=b.invoke_model_value
          AND f.original->>'model_id'=b.model_id
          AND o.catalog_entry_id=b.catalog_entry_id AND o.actual_model=b.invoke_model_value
          AND o.capability_manifest_hash=b.capability_manifest_hash
          AND o.purpose='primary'
          AND o.status IN ('submission_started','submitted','running','succeeded','unknown_submission')
          AND (
            (f.original->>'production_purpose'='image_generation'
              AND b.media_type='image' AND o.operation_kind='keyframe.generate')
            OR (f.original->>'production_purpose'='video_generation'
              AND b.media_type='video' AND o.operation_kind='video.generate')
          )
          AND d.purposes @> jsonb_build_array('reference_delivery',f.original->>'production_purpose')
          AND t.egress_admission->'required_purposes'=CASE f.original->>'production_purpose'
            WHEN 'image_generation' THEN '["image_generation","reference_delivery"]'::jsonb
            WHEN 'video_generation' THEN '["reference_delivery","video_generation"]'::jsonb
          END
          AND d.route_manifest->>'primary_origin'=d.upstream_origin
          AND d.route_manifest->>'protocol'=c.protocol_profile
          AND d.route_manifest->>'model_id'=b.model_id
          AND d.route_manifest->>'purpose'=b.purpose
          AND (d.processing_location<>'local' OR d.location_evidence->>'origin_class'='private')
          AND NOT EXISTS (
            SELECT 1 FROM public.provider_destination_revisions later
            WHERE later.workspace_id=d.workspace_id AND later.binding_ref=d.binding_ref
              AND later.revision>d.revision
          )
          AND NOT EXISTS (
            SELECT 1 FROM public.provider_connection_revisions later
            WHERE later.connection_id=c.id AND later.revision_no>r.revision_no
          )
          AND r.provider_type=c.provider_type AND r.protocol_profile=c.protocol_profile
          AND r.base_url=c.base_url AND r.auth_mode=c.auth_mode
          AND r.gateway_ref::jsonb IS NOT DISTINCT FROM c.gateway_ref::jsonb
          AND r.credential_revision_id IS NOT DISTINCT FROM c.credential_id
          AND o.credential_revision_id IS NOT DISTINCT FROM r.credential_revision_id
          AND o.actual_provider=r.provider_type AND o.protocol_profile=r.protocol_profile
          AND f.execution=o.request_summary->'execution_identity'
          AND f.execution->>'request_fingerprint'=o.request_fingerprint
          AND f.execution->>'provider_model_binding_id'=b.id::text
          AND f.execution->>'connection_revision_id'=r.id::text
          AND f.execution->>'connection_id'=c.id::text
          AND f.execution->'resolved_references' @> jsonb_build_array(jsonb_build_object(
              'artifact_id',a.id,'fingerprint',a.content_hash,'mime_type',a.mime_type))
          AND f.admission=n.input_snapshot->'egress'
          AND f.admission->'blockers'='[]'::jsonb
          AND f.admission->'source_eligibility'->'allowed'='true'::jsonb
          AND f.admission->>'destination_revision_id'=d.id::text
          AND f.admission->>'actual_processing_location'=d.processing_location
          AND f.admission->>'purpose'=f.original->>'production_purpose'
          AND (h.project_id IS NULL OR s.mode='current'
            OR (s.mode='local_only' AND d.processing_location='local')
            OR (s.mode='allowlisted'
              AND s.policy_data->'allowed_destination_revision_ids' @> jsonb_build_array(d.id::text)
              AND s.policy_data->'allowed_purposes' @> jsonb_build_array(
                  'reference_delivery',f.original->>'production_purpose')))
    )
    SELECT m.* FROM authorized a
    JOIN LATERAL app.pre0139_artifact_reference_for_token(p_token_hash) m ON m.artifact_id=a.artifact_id
$$
"""


def upgrade() -> None:
    op.execute(f"ALTER FUNCTION {_FUNCTION} RENAME TO pre0139_artifact_reference_for_token")
    op.execute(f"REVOKE ALL ON FUNCTION {_PREVIOUS} FROM PUBLIC,{_ROLES}")
    op.execute(_READ)
    op.execute(f"REVOKE ALL ON FUNCTION {_FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNCTION} TO {_ROLES}")


def downgrade() -> None:
    # The predecessor lacks the destination gate. Preserve all rows and allow
    # rollback only when no outstanding grant can regain access under it.
    op.execute("LOCK TABLE public.artifact_reference_tokens IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.artifact_reference_tokens WHERE expires_at > now()) THEN
                RAISE EXCEPTION 'REFERENCE_DELIVERY_ROLLBACK_HAS_LIVE_GRANTS';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {_FUNCTION}")
    op.execute(f"ALTER FUNCTION {_PREVIOUS} RENAME TO artifact_reference_for_token")
    op.execute(f"REVOKE ALL ON FUNCTION {_FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FUNCTION} TO {_ROLES}")
