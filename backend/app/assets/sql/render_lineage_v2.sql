-- Whether a render (or an upstream render it consumes) has complete public origins.
-- Historical downloads do not call this gate. It is for new use only.
WITH RECURSIVE arcs(id,parent) AS NOT MATERIALIZED (
    SELECT edge.artifact_id, subject.artifact_id
    FROM {schema}artifact_source_uses edge
    JOIN {schema}source_use_subjects subject ON subject.id=edge.source_subject_id
    WHERE subject.artifact_id IS NOT NULL
    UNION ALL
    SELECT a.id, source.id FROM {schema}artifacts a
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN {schema}graph_nodes g ON g.id=n.graph_node_id AND g.graph_version_id=n.graph_version_id
    CROSS JOIN {array_each}(CASE
        WHEN {json_type}(CAST(n.input_snapshot->'private_source_grants' AS {document}))='array'
        THEN CAST(n.input_snapshot->'private_source_grants' AS {document}) ELSE '[]' END) private_grant
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(private_grant.value->'selection'->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=private_grant.value->'selection'->>'artifact_hash'
    WHERE g.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
    UNION ALL
    SELECT a.id, source.id FROM {schema}artifacts a
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    CROSS JOIN {array_each}(CASE
        WHEN {json_type}(n.input_snapshot->'render_context_source_evidence'->'grants')='array'
        THEN n.input_snapshot->'render_context_source_evidence'->'grants' ELSE '[]' END) context_grant
    JOIN {schema}artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(context_grant.value->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=context_grant.value->>'content_hash'
    WHERE context_grant.value->>'native_producer_run_id' IS NOT NULL
), lineage(id,depth) AS (
    SELECT {root},0 UNION
    SELECT arc.parent,c.depth+1 FROM lineage c JOIN arcs arc ON arc.id=c.id WHERE c.depth<33
), bounded AS (SELECT id,depth FROM lineage LIMIT 1025)
SELECT (SELECT count(*) FROM bounded)<=1024 AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth>32)
AND NOT EXISTS (
    SELECT 1 FROM bounded b
    JOIN {schema}artifacts a ON a.id=b.id
    JOIN {schema}node_runs n ON n.id=a.produced_by_run_id
    JOIN {schema}graph_nodes g ON g.id=n.graph_node_id
    WHERE g.node_key IN ('edit_session_render','final_film_assembly') AND (
        ((g.node_key='edit_session_render' OR CAST(n.input_snapshot->'timeline'->>'schema_version' AS text)='2')
         AND n.input_snapshot->'public_inputs' IS NULL)
        OR (CASE WHEN n.input_snapshot->'public_inputs' IS NULL THEN 0
            WHEN {json_type}(n.input_snapshot->'public_inputs')='array' THEN {length}(n.input_snapshot->'public_inputs')
            ELSE -1 END)
           <> (CASE WHEN n.input_snapshot->'public_source_grants' IS NULL THEN 0
            WHEN {json_type}(n.input_snapshot->'public_source_grants')='array' THEN {length}(n.input_snapshot->'public_source_grants')
            ELSE -1 END)
        OR (CASE WHEN a.artifact_type='subtitle' AND a.mime_type='application/x-subrip'
                          AND n.input_snapshot->>'subtitle_input_kind'='saved_text_and_timing' THEN 0
                 WHEN n.input_snapshot->'public_inputs' IS NULL THEN 0
            WHEN {json_type}(n.input_snapshot->'public_inputs')='array' THEN {length}(n.input_snapshot->'public_inputs')
            ELSE -1 END)
           <> (SELECT count(*) FROM {schema}artifact_source_uses u
               WHERE u.artifact_id=a.id AND u.source_access_kind='public_asset' AND u.input_role NOT LIKE 'context:%')
    )
)
AND NOT EXISTS (
    SELECT 1 FROM bounded b JOIN {schema}artifact_source_uses u ON u.artifact_id=b.id
    WHERE u.source_access_kind='public_asset' AND u.input_role NOT LIKE 'context:%' AND NOT EXISTS (
        SELECT 1 FROM {schema}project_public_asset_links l
        JOIN {schema}public_asset_publications p ON p.id=l.publication_id
        JOIN {schema}public_asset_publication_items i ON i.publication_id=p.id
        JOIN {schema}asset_versions v ON v.id=p.source_asset_version_id AND v.status='formal'
        JOIN {schema}source_use_subjects s ON s.id=u.source_subject_id AND s.artifact_id=i.artifact_id
        JOIN {schema}source_use_revisions r ON r.id=s.current_revision_id AND r.subject_id=s.id AND r.state='declared'
        JOIN {schema}artifacts a ON a.id=i.artifact_id AND a.deleted_at IS NULL AND a.storage_state='available'
        WHERE l.project_id=u.project_id AND p.source_project_id=u.source_project_id
          AND ({library_allowed})
          AND l.detached_at IS NULL AND p.status='available' AND p.withdrawn_at IS NULL
          AND replace(CAST(l.id AS text),'-','')=replace(u.access_basis->>'public_asset_link_id','-','')
          AND replace(CAST(i.id AS text),'-','')=replace(u.access_basis->>'publication_item_id','-','')
    )
)

AND NOT EXISTS (
    WITH renders AS (
        SELECT a.id, a.project_id, n.id AS run_id, n.created_by, n.status, n.attempt_no, n.input_hash,
               n.input_snapshot, g.node_key,
               CAST(n.input_snapshot->'render_context_source_evidence' AS {document}) AS context
        FROM bounded b JOIN {schema}artifacts a ON a.id=b.id
        JOIN {schema}node_runs n ON n.id=a.produced_by_run_id
        JOIN {schema}graph_nodes g ON g.id=n.graph_node_id
        WHERE g.node_key IN ('edit_session_render','final_film_assembly')
    ), selections AS (
        SELECT r.id, r.project_id, r.run_id, grant_row.value AS value, {index} AS position
        FROM renders r CROSS JOIN {array_each}(CASE WHEN {json_type}(r.context->'grants')='array'
            THEN r.context->'grants' ELSE '[]' END){ordinality} grant_row
    ), declarations AS (
        SELECT s.id, s.run_id, s.project_id, s.value->>'input_role' AS role, s.value AS selection,
               s.value->'access'->>'kind' AS access_kind,
               replace(revision.key,'-','') AS subject,
               replace(replace(CAST(revision.value AS text),'"',''),'-','') AS revision
        FROM selections s CROSS JOIN {object_each}(CASE
            WHEN {json_type}(s.value->'source_revisions')='object'
            THEN s.value->'source_revisions' ELSE '{{}}' END) revision
    )
    SELECT 1 FROM renders r WHERE
        (r.context IS NOT NULL AND (
               {json_type}(r.context) IS DISTINCT FROM 'object'
            OR {json_type}(r.context->'grants') IS DISTINCT FROM 'array'
            OR (SELECT count(*) FROM selections s WHERE s.id=r.id) NOT BETWEEN 1 AND 128
            OR (SELECT count(*) FROM declarations d WHERE d.id=r.id)>1024
            OR r.status NOT IN ('completed','completed_after_cancel')
            OR replace(r.context->>'project_id','-','')
               IS DISTINCT FROM replace(CAST(r.project_id AS text),'-','')
            OR replace(r.context->>'actor_id','-','')
               IS DISTINCT FROM replace(CAST(r.created_by AS text),'-','')
            OR r.context->>'edit_session_id' IS DISTINCT FROM r.input_snapshot->>'edit_session_id'
            OR r.context->>'timeline_version' IS DISTINCT FROM r.input_snapshot->>'timeline_version'
            OR r.context->>'timeline_hash' IS DISTINCT FROM r.input_snapshot->>'timeline_hash'
            OR length(r.context->>'source_basis_hash') IS DISTINCT FROM 64
            OR (r.context->>'execution' IS NULL AND (
                r.input_snapshot->>'planned_execution' IS NOT NULL
                OR {json_type}(r.context->'origin_saves') IS DISTINCT FROM 'array'
                OR CASE WHEN {json_type}(r.context->'origin_saves')='array'
                   THEN {length}(r.context->'origin_saves') ELSE 0 END=0
            ))
            OR (r.context->>'execution' IS NOT NULL AND
                CAST(r.context->'execution' AS {document})
                  IS DISTINCT FROM CAST(r.input_snapshot->'planned_execution' AS {document}))
            OR NOT EXISTS (
                SELECT 1 FROM {schema}provider_operations m
                WHERE m.node_run_id=r.run_id AND m.attempt_no=r.attempt_no AND m.purpose='primary'
                  AND m.actual_provider='local_ffmpeg' AND m.status='succeeded'
                  AND m.request_fingerprint=r.input_hash AND m.completed_at IS NOT NULL
                  AND m.operation_kind=CASE r.node_key WHEN 'final_film_assembly'
                      THEN 'final_film.compose' ELSE 'edit_session.compose' END
                  AND CAST(m.request_summary->'render_context_source_evidence' AS {document})=r.context
            )
            OR NOT EXISTS (
                SELECT 1 FROM {schema}exports e
                WHERE e.render_node_run_id=r.run_id AND e.project_id=r.project_id AND e.status='completed'
                  AND CAST(e.manifest->'render_context_source_evidence' AS {document})=r.context
                  AND replace(CAST(r.id AS text),'-','') IN (
                      replace(e.manifest->>'artifact_id','-',''),
                      replace(e.manifest->>'rendered_artifact_id','-',''),
                      replace(e.manifest->>'subtitle_artifact_id','-','')
                  )
            )
        ))
        OR EXISTS (
            SELECT 1 FROM selections s
            LEFT JOIN {schema}artifacts a
              ON replace(CAST(a.id AS text),'-','')=replace(s.value->>'artifact_id','-','')
            LEFT JOIN {schema}project_file_revisions f
              ON replace(CAST(f.id AS text),'-','')=replace(s.value->>'file_revision_id','-','')
            LEFT JOIN {schema}project_files attached
              ON attached.id=f.file_id AND attached.project_id=f.project_id
            WHERE s.id=r.id AND (
                s.value->>'input_role' IS DISTINCT FROM 'context:' || s.position
                OR s.value->>'origin_turn_id' IS NULL
                OR length(s.value->>'origin_snapshot_hash') IS DISTINCT FROM 64
                OR {json_type}(s.value->'source_revisions') IS DISTINCT FROM 'object'
                OR CASE WHEN s.value->>'native_producer_run_id' IS NOT NULL THEN
                       s.value->>'artifact_id' IS NULL OR s.value->>'file_revision_id' IS NOT NULL
                       OR s.value->>'access' IS NOT NULL
                       OR CAST(s.value->'source_revisions' AS {document}) IS DISTINCT FROM '{{}}'
                       OR NOT EXISTS (
                           SELECT 1 FROM {schema}node_runs native
                           JOIN {schema}graph_nodes ng ON ng.id=native.graph_node_id
                             AND ng.graph_version_id=native.graph_version_id
                           JOIN {schema}projects project ON project.id=native.project_id
                           JOIN {schema}workspaces workspace ON workspace.id=project.workspace_id
                             AND workspace.owner_user_id=native.created_by
                           JOIN {schema}provider_operations op ON op.node_run_id=native.id
                             AND op.attempt_no=native.attempt_no AND op.purpose='primary'
                           WHERE native.id=a.produced_by_run_id AND native.project_id=s.project_id
                             AND replace(CAST(native.id AS text),'-','')
                               =replace(s.value->>'native_producer_run_id','-','')
                             AND native.status IN ('completed','completed_after_cancel')
                             AND native.result_artifact_id=a.id
                             AND (
                                 (ng.node_type='keyframe' AND a.artifact_type='image'
                                  AND op.operation_kind='keyframe.generate')
                                 OR (ng.node_type='video' AND a.artifact_type='video'
                                  AND op.operation_kind='video.generate')
                             )
                             AND op.status='succeeded' AND op.completed_at IS NOT NULL
                             AND op.request_fingerprint=native.input_snapshot->'execution_identity'->>'request_fingerprint'
                             AND replace(native.output_summary->>'artifact_id','-','')=replace(CAST(a.id AS text),'-','')
                             AND native.output_summary->>'content_hash'=a.content_hash
                             AND {json_type}(native.input_snapshot->'execution_identity')='object'
                             AND CAST(op.request_summary->'execution_identity' AS {document})
                               =CAST(native.input_snapshot->'execution_identity' AS {document})
                             AND CAST(op.selection_plan->'execution_identity' AS {document})
                               =CAST(native.input_snapshot->'execution_identity' AS {document})
                             AND {json_type}(native.input_snapshot->'production_source_evidence')='array'
                             AND CAST(op.request_summary->'production_source_evidence' AS {document})
                               =CAST(native.input_snapshot->'production_source_evidence' AS {document})
                             AND {json_type}(native.input_snapshot->'execution_identity'->'resolved_references')='array'
                             AND {length}(native.input_snapshot->'production_source_evidence')
                               ={length}(native.input_snapshot->'execution_identity'->'resolved_references')
                             AND NOT EXISTS (
                                 SELECT 1 FROM {array_each}(CASE
                                    WHEN {json_type}(native.input_snapshot->'production_source_evidence')='array'
                                    THEN native.input_snapshot->'production_source_evidence' ELSE '[]' END) original_reference
                                 WHERE CAST(original_reference.value->'source_revisions' AS {document})
                                     IS DISTINCT FROM '{{}}'
                             )
                             AND NOT EXISTS (
                                 SELECT 1 FROM {schema}artifact_source_uses native_edge
                                 WHERE native_edge.artifact_id=a.id
                             )
                             AND CAST(op.request_summary->'production_context_source_evidence' AS {document})
                               IS NOT DISTINCT FROM CAST(native.input_snapshot->'production_context_source_evidence' AS {document})
                             AND (
                                 (native.input_snapshot->>'planned_execution' IS NOT NULL
                                  AND CAST(native.input_snapshot->'production_context_source_evidence'->>'version'
                                      AS text)='1'
                                  AND replace(native.input_snapshot->'production_context_source_evidence'->>'node_run_id','-','')
                                     =replace(CAST(native.id AS text),'-','')
                                  AND native.input_snapshot->'production_context_source_evidence'->>'plan_id'
                                     =native.input_snapshot->'planned_execution'->>'plan_id'
                                  AND native.input_snapshot->'production_context_source_evidence'->>'plan_revision'
                                     =native.input_snapshot->'planned_execution'->>'plan_revision'
                                  AND native.input_snapshot->'production_context_source_evidence'->>'plan_hash'
                                     =native.input_snapshot->'planned_execution'->>'plan_hash'
                                  AND length(native.input_snapshot->'production_context_source_evidence'->>'source_basis_hash')=64
                                  AND length(native.input_snapshot->'production_context_source_evidence'->>'execution_identity_hash')=64
                                  AND CAST(native.input_snapshot->'production_context_source_evidence'->'egress'
                                      AS {document})=CAST(op.request_summary->'egress_admission' AS {document})
                                  AND {json_type}(native.input_snapshot->'production_context_source_evidence'->'sources')='array'
                                  AND {length}(native.input_snapshot->'production_context_source_evidence'->'sources') BETWEEN 1 AND 128
                                  AND NOT EXISTS (
                                      SELECT 1 FROM {array_each}(CASE
                                          WHEN {json_type}(native.input_snapshot->'production_context_source_evidence'->'sources')='array'
                                          THEN native.input_snapshot->'production_context_source_evidence'->'sources'
                                          ELSE '[]' END) original_context
                                      WHERE original_context.value->>'native_producer_run_id' IS NULL
                                  ))
                                 OR (native.input_snapshot->>'planned_execution' IS NULL
                                    AND native.input_snapshot->>'plan_control' IS NULL
                                    AND native.input_snapshot->>'production_context_source_evidence' IS NULL
                                    AND {length}(CASE WHEN {json_type}(
                                        native.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
                                    )='array' THEN native.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
                                    ELSE '[]' END)=0
                                    AND CAST(native.input_snapshot->'professional_unified' AS {document})='true'
                                    AND length(native.input_snapshot->>'workbench_request_hash')=64
                                    AND length(native.input_snapshot->>'plan_fingerprint')=64)
                             )
                       )
                   WHEN s.value->'access'->>'kind'='published_knowledge'
                         AND s.value->'access'->>'source_kind'='knowledge_only'
                   THEN s.value->>'artifact_id' IS NOT NULL OR s.value->>'file_revision_id' IS NOT NULL
                        OR CAST(s.value->'source_revisions' AS {document}) IS DISTINCT FROM '{{}}'
                        OR CAST(s.value->'access'->'source_projects' AS {document}) IS DISTINCT FROM '{{}}'
                        OR NOT ({cross_logical_match})
                   ELSE (s.value->>'artifact_id' IS NULL)=(s.value->>'file_revision_id' IS NULL)
                        OR NOT EXISTS (
                            SELECT 1 FROM declarations d
                            WHERE d.id=s.id AND d.role=s.value->>'input_role'
                        )
                   END
                OR (s.value->'access' IS NOT NULL AND s.value->'access'->>'kind' IS NULL)
                OR (s.value->'access'->>'kind' IS NULL AND s.value->>'artifact_id' IS NOT NULL AND (
                    a.id IS NULL OR a.id=s.id OR a.project_id<>s.project_id OR a.deleted_at IS NOT NULL
                    OR a.storage_state<>'available' OR a.content_hash IS DISTINCT FROM s.value->>'content_hash'
                ))
                OR (s.value->'access'->>'kind' IS NULL AND s.value->>'file_revision_id' IS NOT NULL AND (
                    f.id IS NULL OR f.project_id<>s.project_id OR attached.id IS NULL
                    OR attached.detached_at IS NOT NULL
                    OR f.content_hash IS DISTINCT FROM s.value->>'content_hash'
                    OR (SELECT count(*) FROM declarations d
                        WHERE d.id=s.id AND d.role=s.value->>'input_role')<>1
                    OR NOT EXISTS (
                        SELECT 1 FROM declarations d JOIN {schema}source_use_subjects subject
                          ON replace(CAST(subject.id AS text),'-','')=d.subject
                        WHERE d.id=s.id AND d.role=s.value->>'input_role'
                          AND subject.project_id=s.project_id AND subject.file_revision_id=f.id
                    )
                ))
            )
        )
        OR EXISTS (
            SELECT 1 FROM declarations d WHERE d.id=r.id AND NOT EXISTS (
                SELECT 1 FROM {schema}artifact_source_uses u
                WHERE u.artifact_id=r.id AND u.project_id=r.project_id AND u.consumer_node_run_id=r.run_id
                  AND u.input_role=d.role AND replace(CAST(u.source_subject_id AS text),'-','')=d.subject
                  AND replace(CAST(u.source_revision_id AS text),'-','')=d.revision
                  AND (
                      (d.access_kind IS NULL AND u.source_project_id=r.project_id
                       AND u.source_access_kind='private' AND CAST(u.access_basis AS {document})='{{}}'
                       AND EXISTS (
                           SELECT 1 FROM {schema}source_use_subjects s
                           JOIN {schema}source_use_revisions current_revision
                             ON current_revision.id=s.current_revision_id
                            AND current_revision.subject_id=s.id
                            AND current_revision.project_id=s.project_id AND current_revision.state='declared'
                           WHERE s.id=u.source_subject_id AND s.project_id=u.source_project_id
                             AND ({render_allowed})
                       ))
                      OR (d.access_kind IS NOT NULL AND ({cross_edge_match}) AND ({cross_access_current}))
                  )
            )
        )
        OR (SELECT count(*) FROM declarations d WHERE d.id=r.id)
           <> (SELECT count(*) FROM {schema}artifact_source_uses u
               WHERE u.artifact_id=r.id AND u.input_role LIKE 'context:%')
)
