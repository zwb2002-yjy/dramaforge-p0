-- Internal bounded graph discovery. A scoped caller must authorize the root first.
-- statement
CREATE FUNCTION app.media_context_public_artifacts(p_root uuid) RETURNS uuid[]
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  WITH RECURSIVE arcs(child,parent) AS NOT MATERIALIZED (
    SELECT edge.artifact_id,subject.artifact_id
    FROM public.artifact_source_uses edge
    JOIN public.source_use_subjects subject ON subject.id=edge.source_subject_id
      AND subject.project_id=edge.source_project_id
    WHERE subject.artifact_id IS NOT NULL
    UNION ALL
    SELECT edge.artifact_id,item.artifact_id FROM public.artifact_source_uses edge
    JOIN public.public_asset_publication_items item
      ON item.id::text=edge.access_basis->>'publication_item_id'
    WHERE edge.source_access_kind='public_asset' AND edge.input_role LIKE 'context:%'
    UNION ALL
    SELECT output.id,source.id FROM public.artifacts output
    JOIN public.node_runs run ON run.id=output.produced_by_run_id AND run.project_id=output.project_id
    JOIN public.graph_nodes node ON node.id=run.graph_node_id
      AND node.graph_version_id=run.graph_version_id
    CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(run.input_snapshot->'private_source_grants')='array'
      THEN run.input_snapshot->'private_source_grants' ELSE '[]'::jsonb END) g(grant_info)
    JOIN public.artifacts source ON source.id::text=g.grant_info->'selection'->>'artifact_id'
      AND source.project_id=output.project_id AND source.content_hash=g.grant_info->'selection'->>'artifact_hash'
    WHERE node.node_key IN ('edit_session_render','final_film_assembly')
      AND run.status IN ('completed','completed_after_cancel')
    UNION ALL
    SELECT output.id, source.id FROM public.artifacts output
    JOIN public.node_runs run ON run.id=output.produced_by_run_id AND run.project_id=output.project_id
    CROSS JOIN LATERAL (VALUES (run.input_snapshot->'production_context_source_evidence'->'sources'),
      (run.input_snapshot->'render_context_source_evidence'->'grants')) facts(body)
    CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(facts.body)='array'
      THEN facts.body ELSE '[]'::jsonb END) context_info(grant_info)
    JOIN public.artifacts source ON source.id::text=context_info.grant_info->>'artifact_id'
      AND source.project_id=output.project_id AND source.content_hash=context_info.grant_info->>'content_hash'
      AND source.produced_by_run_id::text=context_info.grant_info->>'native_producer_run_id'
    WHERE run.status IN ('completed','completed_after_cancel')
  ), chain(id,depth) AS (
    SELECT p_root,0 WHERE p_root IS NOT NULL
    UNION
    SELECT arc.parent,chain.depth+1 FROM chain JOIN arcs arc ON arc.child=chain.id
    WHERE chain.depth<33
  ), bounded AS (SELECT id,depth FROM chain LIMIT 1025)
  SELECT CASE WHEN count(*) BETWEEN 1 AND 1024 AND max(depth)<=32
         THEN array_agg(DISTINCT id ORDER BY id) END FROM bounded
$$;
-- statement
REVOKE ALL ON FUNCTION app.media_context_public_artifacts(uuid) FROM PUBLIC;

-- statement
CREATE FUNCTION app.media_context_public_subjects(p_artifacts uuid[]) RETURNS uuid[]
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
  SELECT CASE WHEN count(*)<=1024 THEN COALESCE(array_agg(id ORDER BY id),ARRAY[]::uuid[]) END
  FROM (
    SELECT subject.id FROM public.source_use_subjects subject
    WHERE subject.artifact_id=ANY(p_artifacts)
    UNION
    SELECT edge.source_subject_id FROM public.artifact_source_uses edge
    WHERE edge.artifact_id=ANY(p_artifacts)
    LIMIT 1025
  ) AS bounded
$$;
-- statement
REVOKE ALL ON FUNCTION app.media_context_public_subjects(uuid[]) FROM PUBLIC;

-- This is a server-only read of the precise live public source, not a content
-- reader. It never exposes a private object key or publishes a derivative.
-- statement
CREATE FUNCTION app.public_media_context_source(
    p_project uuid,p_link uuid,p_item uuid,p_content_hash text,p_purposes text[],p_lock boolean
) RETURNS TABLE(artifact_id uuid,content_hash text,link_version integer,publication_revision integer,
                source_project_id uuid,subject_id uuid,revision_id uuid)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE root_id uuid; artifacts uuid[]; subjects uuid[]; uses text[];
BEGIN
  IF p_project IS DISTINCT FROM app.current_project_id() OR p_content_hash IS NULL
     OR p_content_hash !~ '^[0-9a-f]{64}$' OR p_purposes IS NULL
     OR NOT (p_purposes @> ARRAY['creation','external_processing']
             AND p_purposes <@ ARRAY['creation','external_processing']
         OR p_purposes @> ARRAY['creation','export'] AND p_purposes <@ ARRAY['creation','export'])
  THEN RETURN; END IF;
  uses := array_append(p_purposes,'library_reference');

  -- The public item routine owns actor/workspace/link checks and publication membership.
  SELECT visual.id INTO root_id
    FROM app.public_vision_source(p_project,p_link,p_item,true,false) visual
    WHERE visual.content_hash=p_content_hash AND visual.artifact_type IN ('image','video');
  artifacts := app.media_context_public_artifacts(root_id);
  subjects := app.media_context_public_subjects(artifacts);
  IF artifacts IS NULL OR subjects IS NULL OR cardinality(subjects)=0 THEN RETURN; END IF;

  IF p_lock THEN
    PERFORM l.id FROM public.project_public_asset_links l
      JOIN public.public_asset_publications pub ON pub.id=l.publication_id
      JOIN public.public_asset_publication_items item ON item.publication_id=pub.id
      JOIN public.asset_versions version ON version.id=pub.source_asset_version_id
      WHERE l.id=p_link AND l.project_id=p_project AND item.id=p_item AND item.artifact_id=root_id
      FOR SHARE OF l,pub,version;
    PERFORM a.id FROM public.artifacts a WHERE a.id=ANY(artifacts) ORDER BY a.id FOR SHARE;
    PERFORM subject.id FROM public.source_use_subjects subject
      WHERE subject.id=ANY(subjects) ORDER BY subject.id FOR SHARE;
  END IF;

  -- The VOLATILE function re-reads live rows after any wait and checks that the
  -- exact complete closure is the one protected by the locks above.
  IF artifacts IS DISTINCT FROM app.media_context_public_artifacts(root_id)
     OR subjects IS DISTINCT FROM app.media_context_public_subjects(artifacts)
     OR NOT app.production_origins_current(root_id,uses)
  THEN RETURN; END IF;

  RETURN QUERY SELECT visual.id,CAST(visual.content_hash AS text),visual.link_version,
      visual.publication_revision,subject.project_id,subject.id,revision.id
    FROM app.public_vision_source(p_project,p_link,p_item,true,false) visual
    CROSS JOIN public.source_use_subjects subject
    JOIN public.source_use_revisions revision ON revision.id=subject.current_revision_id
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
    WHERE visual.id=root_id AND visual.content_hash=p_content_hash
      AND subject.id=ANY(subjects) AND revision.state='declared'
      AND revision.allowed_uses @> to_jsonb(uses)
    ORDER BY subject.id;
END
$$;
-- statement
REVOKE ALL ON FUNCTION app.public_media_context_source(uuid,uuid,uuid,text,text[],boolean)
  FROM PUBLIC;
-- statement
GRANT EXECUTE ON FUNCTION app.public_media_context_source(uuid,uuid,uuid,text,text[],boolean)
  TO dramaforge_app;
