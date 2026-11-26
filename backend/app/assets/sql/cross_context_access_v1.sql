-- Internal only. The project-scoped callers own actor/consumer admission.
-- statement
CREATE FUNCTION app.context_public_origin(p_consumer uuid,p_access jsonb,p_live boolean)
RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT artifact.id
  FROM public.project_public_asset_links link
  JOIN public.projects consumer ON consumer.id=link.project_id AND consumer.workspace_id=link.workspace_id
  JOIN public.workspaces owner ON owner.id=consumer.workspace_id AND owner.owner_user_id=link.owner_user_id
  JOIN public.public_asset_publications publication ON publication.id=link.publication_id
    AND publication.owner_user_id=owner.owner_user_id
    AND publication.source_asset_version_id=link.source_asset_version_id
  JOIN public.public_asset_publication_items item ON item.publication_id=publication.id
    AND item.source_project_id=publication.source_project_id
    AND item.source_asset_version_id=publication.source_asset_version_id
    AND item.owner_user_id=owner.owner_user_id
  JOIN public.asset_versions version ON version.id=publication.source_asset_version_id
    AND version.project_id=publication.source_project_id
  JOIN public.asset_version_references member ON member.id=item.source_reference_id
    AND member.asset_version_id=version.id AND member.artifact_id=item.artifact_id
    AND member.project_id=publication.source_project_id
  JOIN public.artifacts artifact ON artifact.id=item.artifact_id AND artifact.project_id=item.source_project_id
  WHERE p_access->>'kind'='public_asset' AND link.project_id=p_consumer
    AND link.id::text=p_access->>'public_asset_link_id' AND item.id::text=p_access->>'publication_item_id'
    AND CASE WHEN jsonb_typeof(p_access->'link_version')='number'
             THEN (p_access->>'link_version')::numeric BETWEEN 1 AND link.version ELSE false END
    AND CASE WHEN jsonb_typeof(p_access->'publication_revision')='number'
             THEN (p_access->>'publication_revision')::numeric BETWEEN 1 AND publication.revision ELSE false END
    AND (NOT p_live OR (consumer.deleted_at IS NULL AND link.detached_at IS NULL
      AND publication.status='available' AND publication.withdrawn_at IS NULL AND version.status='formal'
      AND artifact.deleted_at IS NULL AND artifact.storage_state='available'))
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_public_origin(uuid,jsonb,boolean) FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_knowledge_pair(p_consumer uuid,p_access jsonb,p_live boolean)
RETURNS TABLE(entry_id uuid,owner_id uuid,pinned_number integer,head_number integer,
              pinned_uses jsonb,head_uses jsonb)
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT entry.id,entry.owner_user_id,pinned.number,head.number,pinned.allowed_uses,head.allowed_uses
  FROM public.projects consumer
  JOIN public.workspaces workspace ON workspace.id=consumer.workspace_id
  JOIN public.knowledge_entries entry ON entry.owner_user_id=workspace.owner_user_id
  JOIN public.knowledge_revisions pinned ON pinned.entry_id=entry.id AND pinned.owner_user_id=entry.owner_user_id
  JOIN public.knowledge_revisions head ON head.entry_id=entry.id AND head.owner_user_id=entry.owner_user_id
  WHERE p_access->>'kind'='published_knowledge' AND consumer.id=p_consumer
    AND entry.id::text=p_access->>'knowledge_entry_id'
    AND pinned.id::text=p_access->>'knowledge_revision_id'
    AND head.id::text=p_access->>'knowledge_head_revision_id'
    AND pinned.content_hash=p_access->>'knowledge_content_hash'
    AND pinned.publication_status='published' AND head.publication_status='published'
    AND (NOT p_live OR (consumer.deleted_at IS NULL AND entry.publication_status='published'
      AND entry.current_revision_id=head.id))
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_knowledge_pair(uuid,jsonb,boolean) FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_knowledge_pins(
    p_consumer uuid,p_access jsonb,p_owner uuid,p_live boolean,p_required text[]
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  WITH pins AS (
    SELECT pin.key,pin.value FROM jsonb_each(CASE WHEN jsonb_typeof(p_access->'pins')='object'
         THEN p_access->'pins' ELSE '{}'::jsonb END) pin
  )
  SELECT (SELECT count(*) FROM pins) BETWEEN 1 AND 5
    AND NOT EXISTS (SELECT 1 FROM unnest(p_required) purpose WHERE NOT EXISTS (
      SELECT 1 FROM pins WHERE pins.key=purpose
    )) AND NOT EXISTS (
      SELECT 1 FROM pins WHERE pins.key NOT IN ('research','creation','export','external_processing','library_reference')
        OR NOT EXISTS (
          SELECT 1 FROM public.project_knowledge_references ref
          WHERE ref.id::text=pins.value->>'id' AND ref.project_id=p_consumer AND ref.owner_user_id=p_owner
            AND ref.knowledge_entry_id::text=p_access->>'knowledge_entry_id'
            AND ref.knowledge_revision_id::text=p_access->>'knowledge_revision_id'
            AND ref.allowed_use=pins.key
            AND CASE WHEN jsonb_typeof(pins.value->'version')='number'
                     THEN (pins.value->>'version')::numeric BETWEEN 1 AND ref.version ELSE false END
            AND (NOT p_live OR ref.detached_at IS NULL)
        )
    )
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_knowledge_pins(uuid,jsonb,uuid,boolean,text[]) FROM PUBLIC;

-- An accepted/restored/corrected research result can point to its original file
-- through either citations or an analysis receipt. Verify the same bounded
-- ancestry that KnowledgeSources uses for the pinned and frozen head revisions.
-- statement
CREATE FUNCTION app.context_knowledge_file(
    p_consumer uuid,p_access jsonb,p_source uuid,p_file uuid,p_live boolean,p_purposes text[]
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  WITH RECURSIVE pair AS (SELECT * FROM app.context_knowledge_pair(p_consumer,p_access,p_live)),
  research(id) AS (
    SELECT link.research_revision_id FROM pair
    JOIN public.knowledge_revisions previous ON previous.entry_id=pair.entry_id
      AND previous.owner_user_id=pair.owner_id
      AND previous.number<=greatest(pair.pinned_number,pair.head_number)
    JOIN public.knowledge_source_links link ON link.knowledge_revision_id=previous.id
      AND link.owner_user_id=pair.owner_id AND link.project_id=p_source
    UNION
    SELECT COALESCE(revision.restores_revision_id,revision.accepts_revision_id,revision.base_revision_id)
    FROM research JOIN public.research_result_revisions revision
      ON revision.id=research.id AND revision.project_id=p_source
    WHERE COALESCE(revision.restores_revision_id,revision.accepts_revision_id,revision.base_revision_id) IS NOT NULL
  ), reachable AS (SELECT id FROM research LIMIT 1025),
  associated AS (
    SELECT citation.file_revision_id
    FROM public.research_citations citation JOIN reachable ON reachable.id=citation.research_revision_id
    WHERE citation.project_id=p_source
    UNION
    SELECT analysis.file_revision_id FROM public.research_analyses analysis
    JOIN public.research_analysis_results result ON result.analysis_id=analysis.id AND result.project_id=p_source
    JOIN reachable ON reachable.id=result.research_revision_id
    WHERE analysis.project_id=p_source
  )
  SELECT (SELECT count(*) FROM reachable) BETWEEN 1 AND 1024
    AND p_file IN (SELECT file_revision_id FROM associated)
    AND EXISTS (
      SELECT 1 FROM pair
      JOIN public.projects source ON source.id=p_source
      JOIN public.workspaces workspace ON workspace.id=source.workspace_id AND workspace.owner_user_id=pair.owner_id
      JOIN public.project_file_revisions revision ON revision.id=p_file AND revision.project_id=p_source
      JOIN public.project_files file ON file.id=revision.file_id AND file.project_id=p_source
      WHERE app.context_knowledge_pins(p_consumer,p_access,pair.owner_id,p_live,
        ARRAY['creation','external_processing'])
      AND (NOT p_live OR (file.detached_at IS NULL
        AND pair.pinned_uses @> to_jsonb(p_purposes) AND pair.head_uses @> to_jsonb(p_purposes)
        AND (NOT ('export'=ANY(p_purposes)) OR EXISTS (
          SELECT 1 FROM public.project_knowledge_references ref
          WHERE ref.project_id=p_consumer AND ref.owner_user_id=pair.owner_id
            AND ref.knowledge_entry_id=pair.entry_id AND ref.allowed_use='export'
            AND ref.knowledge_revision_id::text=p_access->>'knowledge_revision_id'
            AND ref.detached_at IS NULL
        ))))
    )
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_knowledge_file(uuid,jsonb,uuid,uuid,boolean,text[]) FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_knowledge_only_matches(
    p_consumer uuid,p_selection jsonb,p_live boolean,p_purposes text[]
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM app.context_knowledge_pair(p_consumer,p_selection->'access',p_live) pair
    WHERE p_selection->'access'->>'source_kind'='knowledge_only'
      AND p_selection->>'artifact_id' IS NULL AND p_selection->>'file_revision_id' IS NULL
      AND p_selection->'source_revisions'='{}'::jsonb
      AND p_selection->'access'->'source_projects'='{}'::jsonb
      AND p_selection->>'content_hash'=p_selection->'access'->>'knowledge_content_hash'
      AND app.context_knowledge_pins(p_consumer,p_selection->'access',pair.owner_id,p_live,
        ARRAY['creation','external_processing'])
      AND NOT EXISTS (
        SELECT 1 FROM public.knowledge_revisions previous
        JOIN public.knowledge_source_links link ON link.knowledge_revision_id=previous.id
          AND link.owner_user_id=pair.owner_id
        WHERE previous.entry_id=pair.entry_id AND previous.owner_user_id=pair.owner_id
          AND previous.number<=greatest(pair.pinned_number,pair.head_number)
      )
      AND (NOT p_live OR (
        pair.pinned_uses @> to_jsonb(p_purposes) AND pair.head_uses @> to_jsonb(p_purposes)
        AND (NOT ('export'=ANY(p_purposes)) OR EXISTS (
          SELECT 1 FROM public.project_knowledge_references ref
          WHERE ref.project_id=p_consumer AND ref.owner_user_id=pair.owner_id
            AND ref.knowledge_entry_id=pair.entry_id AND ref.allowed_use='export'
            AND ref.knowledge_revision_id::text=p_selection->'access'->>'knowledge_revision_id'
            AND ref.detached_at IS NULL
        ))))
  )
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_knowledge_only_matches(uuid,jsonb,boolean,text[]) FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_logical_knowledge_access(p_artifacts uuid[])
RETURNS TABLE(project_id uuid,access jsonb) LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT DISTINCT run.project_id,s.source->'access'
  FROM public.artifacts artifact JOIN public.node_runs run ON run.id=artifact.produced_by_run_id
    AND run.project_id=artifact.project_id
  CROSS JOIN LATERAL (VALUES (run.input_snapshot->'production_context_source_evidence'->'sources'),
    (run.input_snapshot->'render_context_source_evidence'->'grants')) facts(body)
  CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(facts.body)='array'
    THEN facts.body ELSE '[]'::jsonb END) s(source)
  WHERE artifact.id=ANY(p_artifacts) AND s.source->'access'->>'kind'='published_knowledge'
    AND s.source->'access'->>'source_kind'='knowledge_only'
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_logical_knowledge_access(uuid[]) FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_source_edge_matches(
    p_consumer uuid,p_artifact uuid,p_run uuid,p_role text,p_subject uuid,
    p_source_project uuid,p_revision uuid,p_kind text,p_access jsonb,p_selection jsonb
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.source_use_subjects subject
    JOIN public.source_use_revisions revision ON revision.id=p_revision
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
    JOIN public.artifacts output ON output.id=p_artifact AND output.project_id=p_consumer
      AND output.produced_by_run_id=p_run
    JOIN public.node_runs run ON run.id=p_run AND run.project_id=p_consumer
    JOIN public.graph_nodes node ON node.id=run.graph_node_id AND node.graph_version_id=run.graph_version_id
    WHERE subject.id=p_subject AND subject.project_id=p_source_project AND revision.state='declared'
      AND revision.allowed_uses @> to_jsonb(ARRAY['creation',
        CASE WHEN node.node_key IN ('edit_session_render','final_film_assembly')
             THEN 'export' ELSE 'external_processing' END])
      AND (p_kind<>'public_asset' OR revision.allowed_uses @> '["library_reference"]'::jsonb)
      AND p_role=p_selection->>'input_role' AND p_role ~ '^context:[0-9]{1,3}$'
      AND p_selection->'source_revisions'->>p_subject::text=p_revision::text
      AND p_selection->'access'->'source_projects'->>p_subject::text=p_source_project::text
      AND p_access=((p_selection->'access')-'source_projects'::text) AND p_access->>'kind'=p_kind
      AND CASE p_kind
        WHEN 'public_asset' THEN EXISTS (
          SELECT 1 FROM public.artifacts media
          WHERE media.id=app.context_public_origin(p_consumer,p_access,false) AND media.id<>output.id
            AND media.id::text=p_selection->>'artifact_id' AND p_selection->>'file_revision_id' IS NULL
            AND media.content_hash=p_selection->>'content_hash'
            AND subject.id=ANY(app.media_context_public_subjects(app.media_context_public_artifacts(media.id)))
        )
        WHEN 'published_knowledge' THEN p_access->>'source_kind'='file' AND EXISTS (
          SELECT 1 FROM public.project_file_revisions file
          WHERE file.id=subject.file_revision_id AND file.project_id=subject.project_id
            AND file.id::text=p_selection->>'file_revision_id' AND p_selection->>'artifact_id' IS NULL
            AND file.content_hash=p_selection->>'content_hash'
            AND app.context_knowledge_file(p_consumer,p_access,subject.project_id,file.id,false,NULL)
        )
        ELSE false END
  )
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_source_edge_matches(uuid,uuid,uuid,text,uuid,uuid,uuid,text,jsonb,jsonb)
  FROM PUBLIC;

-- statement
CREATE FUNCTION app.context_source_access_current(
    p_consumer uuid,p_subject uuid,p_source_project uuid,p_kind text,p_access jsonb,p_purposes text[]
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.source_use_subjects subject
    JOIN public.source_use_revisions revision ON revision.id=subject.current_revision_id
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
    WHERE p_purposes IS NOT NULL AND subject.id=p_subject AND subject.project_id=p_source_project
      AND revision.state='declared'
      AND CASE p_kind
        WHEN 'public_asset' THEN revision.allowed_uses @> to_jsonb(array_append(p_purposes,'library_reference'))
          AND subject.id=ANY(app.media_context_public_subjects(app.media_context_public_artifacts(
            app.context_public_origin(p_consumer,p_access,true))))
        WHEN 'published_knowledge' THEN p_access->>'source_kind'='file'
          AND revision.allowed_uses @> to_jsonb(p_purposes)
          AND app.context_knowledge_file(p_consumer,p_access,subject.project_id,subject.file_revision_id,
            true,p_purposes)
        ELSE false END
  )
$$;
-- statement
REVOKE ALL ON FUNCTION app.context_source_access_current(uuid,uuid,uuid,text,jsonb,text[]) FROM PUBLIC;
