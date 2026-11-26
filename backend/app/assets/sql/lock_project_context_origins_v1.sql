-- Recheck current reuse of one Artifact in the actual consuming project.
-- Every acquired source lock comes from that Artifact's exact bounded lineage.
-- statement
CREATE FUNCTION app.lock_project_context_origins(p_project uuid,p_artifact uuid,p_purposes text[])
RETURNS boolean LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE artifacts uuid[]; subjects uuid[];
BEGIN
  IF p_project IS DISTINCT FROM app.current_project_id() OR p_purposes IS NULL
     OR cardinality(p_purposes)<1
     OR NOT (p_purposes <@ ARRAY['library_reference','creation','export','external_processing'])
     OR NOT EXISTS (
       SELECT 1 FROM public.artifacts artifact
       JOIN public.projects project ON project.id=artifact.project_id
       JOIN public.workspaces workspace ON workspace.id=project.workspace_id
       WHERE artifact.id=p_artifact AND project.id=p_project AND project.deleted_at IS NULL
         AND workspace.id=app.current_workspace_id() AND workspace.owner_user_id=app.current_user_id()
     )
  THEN RETURN false; END IF;

  artifacts := app.media_context_public_artifacts(p_artifact);
  IF artifacts IS NULL THEN RETURN false; END IF;

  -- Match the existing public and knowledge writers on the rows they mutate.
  PERFORM link.id FROM public.project_public_asset_links link WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='public_asset'
      AND edge.access_basis->>'public_asset_link_id'=link.id::text
  ) ORDER BY link.id FOR SHARE;
  PERFORM publication.id FROM public.public_asset_publications publication WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    JOIN public.project_public_asset_links link ON link.id::text=edge.access_basis->>'public_asset_link_id'
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='public_asset'
      AND publication.id=link.publication_id
  ) ORDER BY publication.id FOR SHARE;
  PERFORM version.id FROM public.asset_versions version WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    JOIN public.project_public_asset_links link ON link.id::text=edge.access_basis->>'public_asset_link_id'
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='public_asset'
      AND version.id=link.source_asset_version_id
  ) ORDER BY version.id FOR SHARE;

  PERFORM artifact.id FROM public.artifacts artifact
    WHERE artifact.id=ANY(artifacts) ORDER BY artifact.id FOR SHARE;
  IF artifacts IS DISTINCT FROM app.media_context_public_artifacts(p_artifact) THEN RETURN false; END IF;
  subjects := app.media_context_public_subjects(artifacts);
  IF subjects IS NULL THEN RETURN false; END IF;

  PERFORM file.id FROM public.project_files file WHERE EXISTS (
    SELECT 1 FROM public.source_use_subjects subject
    JOIN public.project_file_revisions revision ON revision.id=subject.file_revision_id
      AND revision.project_id=subject.project_id
    WHERE subject.id=ANY(subjects) AND revision.file_id=file.id AND revision.project_id=file.project_id
  ) ORDER BY file.id FOR SHARE;
  PERFORM subject.id FROM public.source_use_subjects subject
    WHERE subject.id=ANY(subjects) ORDER BY subject.id FOR SHARE;
  PERFORM entry.id FROM public.knowledge_entries entry WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='published_knowledge'
      AND edge.access_basis->>'knowledge_entry_id'=entry.id::text
  ) OR EXISTS (SELECT 1 FROM app.context_logical_knowledge_access(artifacts) logical
    WHERE logical.access->>'knowledge_entry_id'=entry.id::text)
  ORDER BY entry.id FOR SHARE;
  PERFORM ref.id FROM public.project_knowledge_references ref WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    CROSS JOIN jsonb_each(CASE WHEN jsonb_typeof(edge.access_basis->'pins')='object'
      THEN edge.access_basis->'pins' ELSE '{}'::jsonb END) pin
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='published_knowledge'
      AND (pin.value->>'id'=ref.id::text OR ('export'=ANY(p_purposes)
        AND ref.project_id=edge.project_id AND ref.allowed_use='export'
        AND ref.knowledge_entry_id::text=edge.access_basis->>'knowledge_entry_id'
        AND ref.knowledge_revision_id::text=edge.access_basis->>'knowledge_revision_id'))
  ) OR EXISTS (
    SELECT 1 FROM app.context_logical_knowledge_access(artifacts) logical
    CROSS JOIN jsonb_each(CASE WHEN jsonb_typeof(logical.access->'pins')='object'
      THEN logical.access->'pins' ELSE '{}'::jsonb END) pin
    WHERE pin.value->>'id'=ref.id::text OR ('export'=ANY(p_purposes)
      AND ref.project_id=logical.project_id AND ref.allowed_use='export'
      AND ref.knowledge_entry_id::text=logical.access->>'knowledge_entry_id'
      AND ref.knowledge_revision_id::text=logical.access->>'knowledge_revision_id')
  ) ORDER BY ref.id FOR SHARE;

  RETURN artifacts IS NOT DISTINCT FROM app.media_context_public_artifacts(p_artifact)
    AND subjects IS NOT DISTINCT FROM app.media_context_public_subjects(artifacts)
    AND app.project_production_origins(p_project,p_artifact,p_purposes,true);
END
$$;
-- statement
REVOKE ALL ON FUNCTION app.lock_project_context_origins(uuid,uuid,text[]) FROM PUBLIC;
-- statement
GRANT EXECUTE ON FUNCTION app.lock_project_context_origins(uuid,uuid,text[]) TO dramaforge_app;
