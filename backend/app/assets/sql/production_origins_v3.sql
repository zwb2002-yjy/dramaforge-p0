-- Read only closure for new uses of media. The caller owns scope and visibility.
WITH RECURSIVE arcs(id,parent) AS NOT MATERIALIZED (
    SELECT edge.artifact_id, subject.artifact_id
    FROM {schema}artifact_source_uses edge
    JOIN {schema}source_use_subjects subject ON subject.id=edge.source_subject_id
    WHERE subject.artifact_id IS NOT NULL
    UNION ALL
    SELECT a.id, source.id
    FROM {schema}artifacts a JOIN {schema}node_runs n ON n.id=a.produced_by_run_id
    CROSS JOIN {array_each}(CASE
        WHEN {json_type}(CAST(n.input_snapshot->'production_source_evidence' AS {document}))='array'
        THEN CAST(n.input_snapshot->'production_source_evidence' AS {document}) ELSE '[]' END) grant_row
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(grant_row.value->>'artifact_id','-','')
    UNION ALL
    SELECT a.id, source.id
    FROM {schema}artifacts a JOIN {schema}node_runs n ON n.id=a.produced_by_run_id
    CROSS JOIN {array_each}(CASE
        WHEN {json_type}(CAST(n.input_snapshot->'production_context_source_evidence'->'sources'
            AS {document}))='array'
        THEN CAST(n.input_snapshot->'production_context_source_evidence'->'sources'
            AS {document}) ELSE '[]' END) context_row
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(context_row.value->>'artifact_id','-','')
    UNION ALL
    SELECT a.id,source.id FROM {schema}artifacts a
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN {schema}graph_nodes graph ON graph.id=n.graph_node_id AND graph.graph_version_id=n.graph_version_id
    CROSS JOIN {array_each}(CASE WHEN {json_type}(CAST(n.input_snapshot->'private_source_grants' AS {document}))='array'
      THEN CAST(n.input_snapshot->'private_source_grants' AS {document}) ELSE '[]' END) private_grant
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(private_grant.value->'selection'->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=private_grant.value->'selection'->>'artifact_hash'
    WHERE graph.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
    UNION ALL
    SELECT a.id,source.id FROM {schema}artifacts a
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN {schema}graph_nodes graph ON graph.id=n.graph_node_id AND graph.graph_version_id=n.graph_version_id
    CROSS JOIN {array_each}(CASE WHEN {json_type}(CAST(n.input_snapshot->'render_context_source_evidence'->'grants' AS {document}))='array'
      THEN CAST(n.input_snapshot->'render_context_source_evidence'->'grants' AS {document}) ELSE '[]' END) render_context
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(render_context.value->>'artifact_id','-','')
      AND source.content_hash=render_context.value->>'content_hash'
      AND (
          (source.project_id=a.project_id AND (render_context.value->'access' IS NULL
              OR {json_type}(render_context.value->'access')='null'))
          OR (render_context.value->'access'->>'kind'='public_asset' AND source.id=app.context_public_origin(
              a.project_id,render_context.value->'access',false))
      )
    WHERE graph.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
), lineage(id,depth) AS (
    SELECT {root},0 UNION
    SELECT arc.parent,b.depth+1 FROM lineage b JOIN arcs arc ON arc.id=b.id WHERE b.depth<33
), bounded AS (SELECT id,depth FROM lineage LIMIT 1025),
origin_rows AS (
    SELECT a.id, a.project_id, a.content_hash, a.artifact_type, n.id AS run_id, n.attempt_no,
           n.project_id AS run_project, n.created_by, n.graph_version_id, n.graph_node_id, n.result_artifact_id,
           n.status, CAST(n.input_snapshot AS {document}) AS input_snapshot,
           CAST(n.output_summary AS {document}) AS output_summary, node.node_type,
           node.graph_version_id AS node_version,
           CAST(n.input_snapshot->'execution_identity' AS {document}) AS identity,
           CAST(n.input_snapshot->'execution_identity'->'resolved_references' AS {document}) AS refs,
           CAST(n.input_snapshot->'production_source_evidence' AS {document}) AS grants,
           CAST(n.input_snapshot->'production_context_source_evidence' AS {document}) AS context,
           CAST(n.input_snapshot->'segment_run_ids' AS {document}) AS segments,
           CAST(n.output_summary->'segments' AS {document}) AS segment_outputs
    FROM (SELECT DISTINCT id FROM bounded) b
    JOIN {schema}artifacts a ON a.id=b.id
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id
    JOIN {schema}graph_nodes node ON node.id=n.graph_node_id
    WHERE node.node_type='voice_concat'
       OR (node.node_type IN ('keyframe','video') AND (
           n.input_snapshot->'execution_identity' IS NOT NULL OR EXISTS (
               SELECT 1 FROM {schema}provider_operations op
               WHERE op.node_run_id=n.id AND op.attempt_no=n.attempt_no AND op.purpose='primary'
           )
       ))
), producers AS (
    SELECT p.*,
           CASE WHEN {json_type}(refs)='array' THEN {length}(refs) ELSE -1 END AS ref_count,
           CASE WHEN {json_type}(grants)='array' THEN {length}(grants) ELSE -1 END AS grant_count,
           CASE WHEN {json_type}(context->'sources')='array'
             THEN {length}(context->'sources') ELSE -1 END AS context_count,
           CASE WHEN {json_type}(segments)='array' THEN {length}(segments) ELSE -1 END AS segment_count,
           CASE WHEN {json_type}(segment_outputs)='array' THEN {length}(segment_outputs) ELSE -1 END AS output_count
    FROM origin_rows p
), selected AS (
    SELECT p.*, grant_row.value AS selection, {index} AS position
    FROM producers p CROSS JOIN {array_each}(CASE WHEN {json_type}(p.grants)='array'
        THEN p.grants ELSE '[]' END){ordinality} grant_row
), context_selected AS (
    SELECT p.*, grant_row.value AS selection, {index} AS position,
           grant_row.value->'access'->>'kind' AS access_kind
    FROM producers p CROSS JOIN {array_each}(CASE WHEN {json_type}(p.context->'sources')='array'
        THEN p.context->'sources' ELSE '[]' END){ordinality} grant_row
), required_revisions AS (
    SELECT selected.id, selected.project_id, selected.run_id, selected.selection->>'input_role' AS role,
           replace(revision.key,'-','') AS subject, replace(replace(CAST(revision.value AS text),'"',''),'-','') AS revision,
           selected.selection, selected.access_kind
    FROM (SELECT id,project_id,run_id,selection,NULL AS access_kind FROM selected UNION ALL
          SELECT id,project_id,run_id,selection,access_kind FROM context_selected) selected
    CROSS JOIN {object_each}(CASE WHEN {json_type}(selected.selection->'source_revisions')='object'
        THEN selected.selection->'source_revisions' ELSE '{{}}' END) revision
), required_subjects(id) AS (
    SELECT s.id FROM bounded b JOIN {schema}source_use_subjects s ON s.artifact_id=b.id
    UNION
    SELECT edge.source_subject_id
    FROM bounded b JOIN {schema}artifact_source_uses edge ON edge.artifact_id=b.id
)
SELECT (SELECT count(*) FROM bounded)<=1024
  AND (SELECT count(*) FROM required_revisions)<=1024
  AND (SELECT count(*) FROM required_subjects)<=1024
  AND (NOT ({requires_declaration}) OR EXISTS (SELECT 1 FROM required_subjects))
  AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth>32)
  AND NOT EXISTS (
    SELECT 1 FROM producers p
    WHERE p.status NOT IN ('completed','completed_after_cancel')
       OR p.project_id<>p.run_project OR p.node_version<>p.graph_version_id
       OR p.result_artifact_id IS DISTINCT FROM p.id
       OR replace(p.output_summary->>'artifact_id','-','') IS DISTINCT FROM replace(CAST(p.id AS text),'-','')
       OR p.output_summary->>'content_hash' IS DISTINCT FROM p.content_hash
       OR (p.node_type IN ('keyframe','video') AND (
           p.ref_count NOT BETWEEN 0 AND 1000
           OR (p.grants IS NULL AND p.ref_count<>0)
           OR (p.grants IS NOT NULL AND p.grant_count<>p.ref_count)
           OR (p.context IS NOT NULL AND (
                {json_type}(p.context) IS DISTINCT FROM 'object'
                OR p.context_count NOT BETWEEN 0 AND 128
                OR (p.context_count=0) IS DISTINCT FROM (p.context->>'source_basis_hash'=
                   'e0c6f245713f314ef06a5c1f26d39fafccaf1ecf94cd03d6b373c256c4d2364b')
                OR CAST(p.context->>'version' AS text) IS DISTINCT FROM '1'
                OR replace(p.context->>'node_run_id','-','')
                   IS DISTINCT FROM replace(CAST(p.run_id AS text),'-','')
                OR p.context->>'plan_id' IS NULL
                OR p.context->>'plan_id' IS DISTINCT FROM p.input_snapshot->'planned_execution'->>'plan_id'
                OR p.context->>'plan_revision' IS NULL
                OR p.context->>'plan_revision' IS DISTINCT FROM
                   p.input_snapshot->'planned_execution'->>'plan_revision'
                OR p.context->>'plan_hash' IS NULL
                OR p.context->>'plan_hash' IS DISTINCT FROM
                   p.input_snapshot->'planned_execution'->>'plan_hash'
                OR length(p.context->>'source_basis_hash') IS DISTINCT FROM 64
                OR length(p.context->>'execution_identity_hash') IS DISTINCT FROM 64
           ))
       ))
       OR (p.node_type<>'voice_concat' AND NOT EXISTS (
           SELECT 1 FROM {schema}provider_operations op
           WHERE op.node_run_id=p.run_id AND op.attempt_no=p.attempt_no AND op.purpose='primary'
             AND op.status='succeeded' AND op.completed_at IS NOT NULL
             AND op.operation_kind=CASE p.node_type WHEN 'keyframe' THEN 'keyframe.generate'
                  ELSE 'video.generate' END
             AND CAST(op.request_summary->'execution_identity' AS {document})=p.identity
             AND CAST(op.selection_plan->'execution_identity' AS {document})=p.identity
             AND p.identity->>'request_fingerprint'=op.request_fingerprint
             AND (p.grants IS NULL OR CAST(op.request_summary->'production_source_evidence' AS {document})=p.grants)
             AND CAST(op.request_summary->'production_context_source_evidence' AS {document})
                 IS NOT DISTINCT FROM p.context
             AND (p.context IS NULL OR (
                 CAST(op.request_summary->'egress_admission' AS {document})
                 = CAST(p.context->'egress' AS {document})
             ))
       ))
       OR (p.node_type='voice_concat' AND (
           p.artifact_type<>'audio' OR p.status<>'completed'
           OR p.context IS NOT NULL
           OR p.grant_count NOT BETWEEN 2 AND 1000
           OR p.segment_count<>p.grant_count OR p.output_count<>p.grant_count
           OR CAST(p.input_snapshot->>'segment_count' AS text) IS DISTINCT FROM CAST(p.grant_count AS text)
           OR CAST(p.output_summary->>'segment_count' AS text) IS DISTINCT FROM CAST(p.grant_count AS text)
       ))
  )
  AND NOT EXISTS (
    SELECT 1 FROM context_selected p
    LEFT JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(p.selection->>'artifact_id','-','')
    LEFT JOIN {schema}project_file_revisions file_source
      ON replace(CAST(file_source.id AS text),'-','')=replace(p.selection->>'file_revision_id','-','')
    LEFT JOIN {schema}project_files attached_file
      ON attached_file.id=file_source.file_id AND attached_file.project_id=file_source.project_id
    WHERE p.selection->>'input_role' IS DISTINCT FROM 'context:' || p.position
       OR p.selection->>'origin_turn_id' IS NULL
       OR length(p.selection->>'origin_snapshot_hash') IS DISTINCT FROM 64
       OR {json_type}(p.selection->'source_revisions') IS DISTINCT FROM 'object'
       OR (p.selection->'access' IS NOT NULL AND {json_type}(p.selection->'access')<>'null'
          AND (p.access_kind IS NULL OR p.access_kind NOT IN ('public_asset','published_knowledge')))
       OR CASE WHEN p.selection->>'native_producer_run_id' IS NOT NULL THEN
           p.selection->>'file_revision_id' IS NOT NULL OR p.selection->>'access' IS NOT NULL
           OR CAST(p.selection->'source_revisions' AS {document}) IS DISTINCT FROM '{{}}'
           OR NOT EXISTS (
               SELECT 1 FROM producers native
               WHERE native.id=source.id AND native.project_id=p.project_id
                 AND native.node_type IN ('keyframe','video')
                 AND replace(CAST(native.run_id AS text),'-','')
                     =replace(p.selection->>'native_producer_run_id','-','')
                 AND native.grants IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM {array_each}(CASE WHEN {json_type}(native.grants)='array'
                       THEN native.grants ELSE '[]' END) original_reference
                     WHERE CAST(original_reference.value->'source_revisions' AS {document})
                         IS DISTINCT FROM '{{}}'
                 )
                 AND EXISTS (SELECT 1 FROM {schema}projects project
                    JOIN {schema}workspaces workspace ON workspace.id=project.workspace_id
                    WHERE project.id=native.project_id AND workspace.owner_user_id=native.created_by)
                 AND (
                    (native.input_snapshot->>'planned_execution' IS NOT NULL AND native.context IS NOT NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM {array_each}(CASE
                           WHEN {json_type}(native.context->'sources')='array'
                           THEN native.context->'sources' ELSE '[]' END) original_context
                         WHERE original_context.value->>'native_producer_run_id' IS NULL
                     ))
                    OR (native.input_snapshot->>'planned_execution' IS NULL
                        AND native.input_snapshot->>'plan_control' IS NULL
                        AND CAST(native.input_snapshot->'professional_unified' AS {document})='true'
                        AND length(native.input_snapshot->>'workbench_request_hash')=64
                        AND length(native.input_snapshot->>'plan_fingerprint')=64)
                 )
           )
         WHEN p.access_kind='published_knowledge' AND p.selection->'access'->>'source_kind'='knowledge_only'
         THEN NOT ({cross_logical_match})
         ELSE (p.selection->>'artifact_id' IS NULL)=(p.selection->>'file_revision_id' IS NULL)
           OR NOT EXISTS (SELECT 1 FROM required_revisions q
             WHERE q.id=p.id AND q.role=p.selection->>'input_role')
         END
       OR (p.selection->>'artifact_id' IS NOT NULL AND (
           source.id IS NULL OR source.id=p.id OR (p.access_kind IS NULL AND source.project_id<>p.project_id)
           OR (p.access_kind IS NOT NULL AND p.access_kind<>'public_asset')
           OR source.deleted_at IS NOT NULL OR source.storage_state<>'available'
           OR source.content_hash IS DISTINCT FROM p.selection->>'content_hash'
       ))
       OR (p.selection->>'file_revision_id' IS NOT NULL AND (
           file_source.id IS NULL OR (p.access_kind IS NULL AND file_source.project_id<>p.project_id)
           OR (p.access_kind IS NOT NULL AND p.access_kind<>'published_knowledge')
           OR file_source.content_hash IS DISTINCT FROM p.selection->>'content_hash'
           OR ({purpose} IS NOT NULL AND (
               attached_file.id IS NULL OR attached_file.detached_at IS NOT NULL
           ))
           OR (SELECT count(*) FROM required_revisions q
               WHERE q.id=p.id AND q.role=p.selection->>'input_role') <> 1
           OR NOT EXISTS (
               SELECT 1 FROM required_revisions q
               JOIN {schema}source_use_subjects subject
                 ON replace(CAST(subject.id AS text),'-','')=q.subject
               WHERE q.id=p.id AND q.role=p.selection->>'input_role'
                 AND subject.project_id=file_source.project_id AND subject.file_revision_id=file_source.id
           )
       ))
  )
  AND NOT EXISTS (
    SELECT 1 FROM selected p
    LEFT JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(p.selection->>'artifact_id','-','')
    WHERE source.id IS NULL OR source.id=p.id OR source.project_id<>p.project_id
       OR source.deleted_at IS NOT NULL OR source.storage_state<>'available'
       OR source.content_hash IS DISTINCT FROM p.selection->>'content_hash'
       OR {json_type}(p.selection->'source_revisions') IS DISTINCT FROM 'object'
       OR (p.node_type IN ('keyframe','video') AND (
           p.selection->>'input_role' IS DISTINCT FROM 'reference:' || p.position
           OR p.selection->>'segment_run_id' IS NOT NULL
           OR p.selection->>'role' IS DISTINCT FROM (p.refs->p.position)->>'role'
           OR p.selection->>'artifact_id' IS DISTINCT FROM (p.refs->p.position)->>'artifact_id'
           OR p.selection->>'content_hash' IS DISTINCT FROM (p.refs->p.position)->>'fingerprint'
       ))
       OR (p.node_type='voice_concat' AND (
           p.selection->>'role' IS DISTINCT FROM 'voice_segment'
           OR p.selection->>'input_role' IS DISTINCT FROM 'segment:' || p.position
           OR p.selection->>'segment_run_id' IS DISTINCT FROM p.segments->>p.position
           OR p.selection->>'segment_run_id' IS DISTINCT FROM (p.segment_outputs->p.position)->>'node_run_id'
           OR p.selection->>'artifact_id' IS DISTINCT FROM (p.segment_outputs->p.position)->>'artifact_id'
           OR p.selection->>'content_hash' IS DISTINCT FROM (p.segment_outputs->p.position)->>'content_hash'
           OR NOT EXISTS (
             SELECT 1 FROM {schema}node_runs segment
             JOIN {schema}graph_nodes prerequisite ON prerequisite.id=segment.graph_node_id
             JOIN {schema}graph_edges edge ON edge.upstream_node_id=prerequisite.id
             JOIN {schema}node_runs original ON original.id=source.produced_by_run_id
             JOIN {schema}provider_operations op ON op.node_run_id=original.id
             WHERE replace(CAST(segment.id AS text),'-','')=replace(p.selection->>'segment_run_id','-','')
               AND segment.project_id=p.project_id AND source.project_id=p.project_id
               AND segment.graph_version_id=p.graph_version_id AND prerequisite.node_type='voice'
               AND edge.graph_version_id=p.graph_version_id AND edge.downstream_node_id=p.graph_node_id
               AND edge.required AND segment.result_artifact_id=source.id AND source.artifact_type='audio'
               AND CAST(segment.input_snapshot->>'segment_index' AS text)=CAST(p.position AS text)
               AND segment.input_snapshot->>'plan_fingerprint'=p.input_snapshot->>'plan_fingerprint'
               AND CAST(segment.input_snapshot->'target' AS {document})=p.input_snapshot->'target'
               AND segment.input_snapshot->'voice_execution'->>'engine'='voice_model'
               AND original.project_id=p.project_id AND original.result_artifact_id=source.id
               AND original.status IN ('completed','completed_after_cancel')
               AND original.output_summary->>'artifact_id'=p.selection->>'artifact_id'
               AND original.output_summary->>'content_hash'=source.content_hash
               AND original.input_snapshot->'voice_execution'->>'engine'='voice_model'
               AND op.attempt_no=original.attempt_no AND op.purpose='primary'
               AND op.operation_kind='voice.generate' AND op.status='succeeded'
               AND op.completed_at IS NOT NULL
               AND CAST(op.request_summary->'voice_execution' AS {document})
                   =CAST(original.input_snapshot->'voice_execution' AS {document})
               AND CAST(op.response_summary->'voice_execution' AS {document})
                   =CAST(original.input_snapshot->'voice_execution' AS {document})
               AND ((segment.status IN ('completed','completed_after_cancel') AND source.produced_by_run_id=segment.id)
                    OR (segment.status='cached' AND source.produced_by_run_id=segment.reused_from_run_id))
           )
       ))
  )
  AND NOT EXISTS (
    SELECT 1 FROM required_revisions q
    WHERE NOT EXISTS (
      SELECT 1 FROM {schema}artifact_source_uses edge
      JOIN {schema}source_use_subjects subject
        ON subject.id=edge.source_subject_id AND subject.project_id=edge.source_project_id
      WHERE edge.artifact_id=q.id AND edge.project_id=q.project_id AND edge.consumer_node_run_id=q.run_id
        AND ((q.access_kind IS NULL AND edge.source_project_id=q.project_id
              AND edge.source_access_kind='private') OR ({cross_edge_match}))
        AND edge.input_role=q.role AND replace(CAST(edge.source_subject_id AS text),'-','')=q.subject
        AND replace(CAST(edge.source_revision_id AS text),'-','')=q.revision
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM producers p JOIN {schema}artifact_source_uses edge ON edge.artifact_id=p.id
    WHERE NOT EXISTS (
      SELECT 1 FROM required_revisions q
      WHERE q.id=p.id AND edge.project_id=q.project_id AND edge.consumer_node_run_id=q.run_id
        AND ((q.access_kind IS NULL AND edge.source_project_id=q.project_id
              AND edge.source_access_kind='private') OR ({cross_edge_match}))
        AND edge.input_role=q.role AND replace(CAST(edge.source_subject_id AS text),'-','')=q.subject
        AND replace(CAST(edge.source_revision_id AS text),'-','')=q.revision
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM required_subjects q
    LEFT JOIN {schema}source_use_subjects s ON s.id=q.id
    LEFT JOIN {schema}source_use_revisions r
      ON r.id=s.current_revision_id AND r.subject_id=s.id AND r.project_id=s.project_id
    WHERE {purpose} IS NOT NULL
      AND (r.state IS DISTINCT FROM 'declared' OR NOT ({permits_use}))
  )
  AND NOT EXISTS (
    SELECT 1 FROM bounded b JOIN {schema}artifact_source_uses edge ON edge.artifact_id=b.id
    WHERE {purpose} IS NOT NULL AND edge.input_role LIKE 'context:%'
      AND edge.source_access_kind<>'private' AND NOT ({cross_access_current})
  )
