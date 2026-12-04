-- The original public-clip and private guards keep handling those edges.
-- statement
DROP TRIGGER validate_public_render_provenance ON public.artifact_source_uses;
-- statement
CREATE TRIGGER validate_public_render_provenance BEFORE INSERT ON public.artifact_source_uses
FOR EACH ROW WHEN (NEW.source_access_kind='private' OR NEW.input_role NOT LIKE 'context:%')
EXECUTE FUNCTION app.validate_public_render_provenance();

-- Check output provenance at commit, after the original NodeRun and its media
-- operation (or local Export and operation) have completed in that transaction.
-- statement
CREATE FUNCTION app.validate_cross_context_provenance() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
  IF NOT EXISTS (
    WITH candidate AS (
      SELECT run.id, output.id AS artifact_id, run.project_id,
        CASE WHEN node.node_type IN ('keyframe','video')
             THEN run.input_snapshot->'production_context_source_evidence'->'sources'
             ELSE run.input_snapshot->'render_context_source_evidence'->'grants' END AS sources
      FROM public.node_runs run
      JOIN public.graph_nodes node ON node.id=run.graph_node_id AND node.graph_version_id=run.graph_version_id
      JOIN public.artifacts output ON output.id=NEW.artifact_id AND output.produced_by_run_id=run.id
        AND output.project_id=run.project_id
      JOIN public.provider_operations operation ON operation.node_run_id=run.id
        AND operation.attempt_no=run.attempt_no AND operation.purpose='primary'
        AND operation.status='succeeded' AND operation.completed_at IS NOT NULL
      WHERE run.id=NEW.consumer_node_run_id AND run.project_id=NEW.project_id
        AND run.status IN ('completed','completed_after_cancel')
        AND (
          (node.node_type IN ('keyframe','video') AND output.id=run.result_artifact_id
            AND operation.operation_kind=CASE node.node_type WHEN 'keyframe' THEN 'keyframe.generate' ELSE 'video.generate' END
            AND operation.request_fingerprint=run.input_snapshot->'execution_identity'->>'request_fingerprint'
            AND operation.request_summary->'execution_identity'=run.input_snapshot->'execution_identity'
            AND operation.request_summary->'production_context_source_evidence'=run.input_snapshot->'production_context_source_evidence')
          OR
          (node.node_key IN ('final_film_assembly','edit_session_render')
            AND operation.actual_provider='local_ffmpeg' AND operation.request_fingerprint=run.input_hash
            AND operation.operation_kind=CASE node.node_key WHEN 'final_film_assembly' THEN 'final_film.compose' ELSE 'edit_session.compose' END
            AND operation.request_summary->'render_context_source_evidence'=run.input_snapshot->'render_context_source_evidence'
            AND EXISTS (SELECT 1 FROM public.exports export
              WHERE export.project_id=run.project_id AND export.render_node_run_id=run.id
                AND export.status='completed'
                AND export.manifest->'render_context_source_evidence'=run.input_snapshot->'render_context_source_evidence'
                AND ((output.id=run.result_artifact_id AND output.id=export.result_artifact_id
                      AND output.id::text=COALESCE(export.manifest->>'artifact_id',export.manifest->>'rendered_artifact_id'))
                     OR (output.artifact_type='subtitle' AND output.mime_type='application/x-subrip'
                         AND output.id::text=export.manifest->>'subtitle_artifact_id'))))
        )
    )
    SELECT 1 FROM candidate
    CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(candidate.sources)='array'
         THEN candidate.sources ELSE '[]'::jsonb END) WITH ORDINALITY source(selection,ordinal)
    WHERE NEW.input_role='context:' || (ordinal-1)::text
      AND app.context_source_edge_matches(NEW.project_id,NEW.artifact_id,NEW.consumer_node_run_id,
        NEW.input_role,NEW.source_subject_id,NEW.source_project_id,NEW.source_revision_id,
        NEW.source_access_kind,NEW.access_basis,source.selection)
  ) THEN RAISE EXCEPTION 'SOURCE_USE_BASIS_INVALID'; END IF;
  RETURN NEW;
END
$$;
-- statement
REVOKE ALL ON FUNCTION app.validate_cross_context_provenance() FROM PUBLIC;

-- statement
CREATE CONSTRAINT TRIGGER validate_cross_context_provenance
AFTER INSERT ON public.artifact_source_uses DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.source_access_kind<>'private' AND NEW.input_role LIKE 'context:%')
EXECUTE FUNCTION app.validate_cross_context_provenance();
