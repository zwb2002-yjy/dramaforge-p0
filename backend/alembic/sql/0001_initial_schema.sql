-- Frozen PostgreSQL schema and initial catalog for a new DramaForge installation.
-- Each marked statement is executed separately inside the Alembic transaction.

SET LOCAL check_function_bodies = false;

-- next statement

CREATE SCHEMA app;

-- next statement

CREATE SCHEMA director_runtime_checkpoints;

-- next statement

CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- next statement

CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;

-- next statement

CREATE TYPE public.artifact_state AS ENUM (
    'quarantined',
    'available',
    'cold',
    'delete_requested',
    'deleted'
);

-- next statement

CREATE TYPE public.artifact_type AS ENUM (
    'image',
    'video',
    'audio',
    'subtitle',
    'timeline',
    'export_package',
    'document'
);

-- next statement

CREATE TYPE public.graph_status AS ENUM (
    'draft',
    'published',
    'superseded',
    'archived'
);

-- next statement

CREATE TYPE public.node_run_status AS ENUM (
    'queued',
    'running',
    'cancel_requested',
    'cached',
    'completed',
    'completed_after_cancel',
    'failed',
    'cancelled'
);

-- next statement

CREATE TYPE public.node_type AS ENUM (
    'prompt_compose',
    'keyframe',
    'identity_review',
    'video',
    'video_review',
    'voice',
    'voice_concat',
    'subtitle',
    'composite',
    'continuity_review',
    'export'
);

-- next statement

CREATE TYPE public.outbox_status AS ENUM (
    'pending',
    'leased',
    'published',
    'dead_letter'
);

-- next statement

CREATE TYPE public.project_stage AS ENUM (
    'draft',
    'planning',
    'production',
    'review',
    'delivering',
    'archived'
);

-- next statement

CREATE TYPE public.provider_operation_purpose AS ENUM (
    'primary',
    'schema_repair',
    'transport_retry',
    'provider_fallback'
);

-- next statement

CREATE TYPE public.provider_operation_status AS ENUM (
    'created',
    'submitted',
    'running',
    'cancel_requested',
    'cancelled',
    'succeeded',
    'failed',
    'timed_out',
    'unknown_submission',
    'submission_started',
    'rejected'
);

-- next statement

CREATE FUNCTION app.artifact_reference_for_token(p_token_hash text) RETURNS TABLE(artifact_id uuid, project_id uuid, object_key text, mime_type character varying, content_hash character varying, expires_at timestamp with time zone, publication_id uuid, publication_item_id uuid, public_asset_link_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        SELECT m.* FROM app.token_artifact_with_delivery_grant(p_token_hash) m
        WHERE app.production_origins_current(m.artifact_id,
            CASE WHEN m.publication_id IS NULL THEN ARRAY['creation','external_processing']
                 ELSE ARRAY['creation','external_processing','library_reference'] END)
        $$;

-- next statement

CREATE FUNCTION app.context_knowledge_file(p_consumer uuid, p_access jsonb, p_source uuid, p_file uuid, p_live boolean, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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
    AND (NOT p_live OR NOT EXISTS (
      SELECT 1 FROM reachable
      LEFT JOIN public.research_result_revisions revision ON revision.id=reachable.id
        AND revision.project_id=p_source
      LEFT JOIN public.research_results result ON result.id=revision.result_id
        AND result.project_id=p_source
      WHERE result.allow_ai IS NOT TRUE OR result.archived_at IS NOT NULL
    ))
    AND EXISTS (
      SELECT 1 FROM pair
      JOIN public.projects source ON source.id=p_source
      JOIN public.workspaces workspace ON workspace.id=source.workspace_id AND workspace.owner_user_id=pair.owner_id
      JOIN public.project_file_revisions revision ON revision.id=p_file AND revision.project_id=p_source
      JOIN public.project_files file ON file.id=revision.file_id AND file.project_id=p_source
      WHERE app.context_knowledge_pins(p_consumer,p_access,pair.owner_id,p_live,
        ARRAY['creation','external_processing'])
      AND (NOT p_live OR (file.detached_at IS NULL AND file.allow_ai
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

-- next statement

CREATE FUNCTION app.library_research_permitted(p_project uuid, p_revision uuid, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  WITH RECURSIVE origins(id) AS (
    SELECT p_revision
    UNION
    SELECT coalesce(revision.restores_revision_id,revision.accepts_revision_id,revision.base_revision_id)
    FROM origins JOIN public.research_result_revisions revision
      ON revision.id=origins.id AND revision.project_id=p_project
    WHERE coalesce(revision.restores_revision_id,revision.accepts_revision_id,revision.base_revision_id)
      IS NOT NULL
  ), checked AS (SELECT id FROM origins LIMIT 1025), associated(id) AS (
    SELECT citation.file_revision_id FROM checked
    JOIN public.research_citations citation ON citation.research_revision_id=checked.id
      AND citation.project_id=p_project
    UNION
    SELECT analysis.file_revision_id FROM checked
    JOIN public.research_analysis_results finding ON finding.research_revision_id=checked.id
      AND finding.project_id=p_project
    JOIN public.research_analyses analysis ON analysis.id=finding.analysis_id
      AND analysis.project_id=p_project
  )
  SELECT (SELECT count(*) FROM checked) BETWEEN 1 AND 1024
    AND NOT EXISTS (
      SELECT 1 FROM checked
      LEFT JOIN public.research_result_revisions revision ON revision.id=checked.id
        AND revision.project_id=p_project
      LEFT JOIN public.research_results result ON result.id=revision.result_id
        AND result.project_id=p_project
      WHERE result.allow_ai IS NOT TRUE OR result.archived_at IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1 FROM associated WHERE NOT EXISTS (
        SELECT 1 FROM public.project_file_revisions revision
        JOIN public.project_files item ON item.id=revision.file_id AND item.project_id=p_project
        JOIN public.source_use_subjects subject ON subject.file_revision_id=revision.id
          AND subject.project_id=p_project
        JOIN public.source_use_revisions declaration ON declaration.id=subject.current_revision_id
          AND declaration.subject_id=subject.id AND declaration.project_id=p_project
        WHERE revision.id=associated.id AND revision.project_id=p_project
          AND item.allow_ai AND item.detached_at IS NULL AND declaration.state='declared'
          AND declaration.allowed_uses @> to_jsonb(array_append(p_purposes,'research'))
      )
    )
$$;

-- next statement

CREATE FUNCTION app.context_library_matches(p_consumer uuid, p_selection jsonb, p_live boolean, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  WITH scope AS (
    SELECT project.id,workspace.owner_user_id,p_selection->'access' AS access
    FROM public.projects project JOIN public.workspaces workspace ON workspace.id=project.workspace_id
    WHERE project.id=p_consumer AND (NOT p_live OR project.deleted_at IS NULL)
  )
  SELECT EXISTS (
    SELECT 1 FROM scope
    WHERE access->>'kind'='library'
      AND p_selection->>'artifact_id' IS NULL AND p_selection->>'file_revision_id' IS NULL
      AND p_selection->>'native_producer_run_id' IS NULL
      AND p_selection->'source_revisions'='{}'::jsonb
      AND access->'source_projects'='{}'::jsonb
      AND (access->>'source_kind'='asset' OR access->>'asset_version' IS NULL)
      AND CASE WHEN access->>'chunk_id' IS NULL THEN
        access->>'content_hash' IS NULL AND p_selection->>'content_hash'=p_selection->>'origin_snapshot_hash'
      ELSE p_selection->>'content_hash'=access->>'content_hash' AND EXISTS (
        SELECT 1 FROM public.library_search_chunks chunk
        WHERE chunk.id::text=access->>'chunk_id'
          AND chunk.kind=access->>'source_kind' AND chunk.source_id::text=access->>'doc_id'
          AND chunk.revision_id::text=access->>'revision_id'
          AND chunk.content_hash=access->>'content_hash'
          AND (chunk.project_id=scope.id AND chunk.owner_id=scope.owner_user_id
                 AND access->>'scope'='project'
            OR chunk.project_id IS NULL AND access->>'scope'='institution')
      ) END
      AND CASE access->>'source_kind'
      WHEN 'knowledge' THEN access->>'scope'='institution' AND EXISTS (
        SELECT 1 FROM public.knowledge_entries item
        JOIN public.users owner ON owner.id=item.owner_user_id
        JOIN public.knowledge_revisions revision ON revision.entry_id=item.id
          AND revision.owner_user_id=item.owner_user_id
        LEFT JOIN public.knowledge_revisions active_version ON active_version.id=item.current_revision_id
          AND active_version.entry_id=item.id AND active_version.owner_user_id=item.owner_user_id
        LEFT JOIN public.knowledge_originals frozen_original ON frozen_original.revision_id=revision.id
        LEFT JOIN public.knowledge_originals active_original ON active_original.revision_id=active_version.id
        WHERE item.id::text=access->>'doc_id'
          AND revision.id::text=access->>'revision_id'
          AND (item.owner_user_id=scope.owner_user_id OR (
            access->>'chunk_id' IS NOT NULL AND revision.publication_status='published'
          ))
          AND (access->>'chunk_id' IS NULL OR EXISTS (
            SELECT 1 FROM public.library_search_chunks chunk
            WHERE chunk.id::text=access->>'chunk_id' AND chunk.owner_id=item.owner_user_id
          ))
          AND (NOT p_live OR (
            owner.is_active AND item.allow_ai AND item.publication_status='published'
            AND revision.publication_status='published' AND active_version.publication_status='published'
            AND active_version.number>=revision.number
            AND revision.allowed_uses @> to_jsonb(array_append(p_purposes,'research'))
            AND active_version.allowed_uses @> to_jsonb(array_append(p_purposes,'research'))
            AND (active_version.id=revision.id OR (
              active_version.content_hash=revision.content_hash
              AND active_original.content_hash IS NOT DISTINCT FROM frozen_original.content_hash
              AND (access->>'chunk_id' IS NULL OR EXISTS (
                SELECT 1 FROM public.library_search_chunks frozen_chunk
                JOIN public.library_search_chunks active_chunk ON active_chunk.revision_id=active_version.id
                  AND active_chunk.owner_id=item.owner_user_id AND active_chunk.source_id=item.id
                  AND active_chunk.kind='knowledge' AND active_chunk.project_id IS NULL
                  AND active_chunk.ordinal=frozen_chunk.ordinal
                  AND active_chunk.locator=frozen_chunk.locator
                  AND active_chunk.content_hash=frozen_chunk.content_hash
                WHERE frozen_chunk.id::text=access->>'chunk_id'
              ))
            ))
            AND NOT EXISTS (
              SELECT 1 FROM public.knowledge_source_links link
              JOIN public.knowledge_revisions previous ON previous.id=link.knowledge_revision_id
                AND previous.entry_id=item.id AND previous.owner_user_id=item.owner_user_id
              JOIN public.projects source ON source.id=link.project_id
              JOIN public.workspaces owner ON owner.id=source.workspace_id
                AND owner.owner_user_id=item.owner_user_id
              WHERE link.owner_user_id=item.owner_user_id AND previous.number<=active_version.number
                AND NOT app.library_research_permitted(source.id,link.research_revision_id,p_purposes)
            )
          ))
      )
      WHEN 'public_asset' THEN access->>'scope'='institution' AND EXISTS (
        SELECT 1 FROM public.public_asset_publications publication
        JOIN public.users owner ON owner.id=publication.owner_user_id
        JOIN public.assets item ON item.id=publication.source_asset_id
          AND item.project_id=publication.source_project_id
        WHERE publication.id::text=access->>'doc_id'
          AND publication.source_asset_version_id::text=access->>'revision_id'
          AND (publication.owner_user_id=scope.owner_user_id OR access->>'chunk_id' IS NOT NULL)
          AND (access->>'chunk_id' IS NULL OR EXISTS (
            SELECT 1 FROM public.library_search_chunks chunk
            WHERE chunk.id::text=access->>'chunk_id' AND chunk.owner_id=publication.owner_user_id
          ))
          AND (NOT p_live OR (owner.is_active AND item.allow_ai AND publication.status='available'))
      )
      WHEN 'project_file' THEN access->>'scope'='project' AND EXISTS (
        SELECT 1 FROM public.project_files item
        JOIN public.project_file_revisions revision ON revision.file_id=item.id
          AND revision.project_id=item.project_id
        WHERE item.id::text=access->>'doc_id' AND item.project_id=scope.id
          AND revision.id::text=access->>'revision_id'
          AND (NOT p_live OR (
            item.allow_ai AND item.detached_at IS NULL AND item.content_version=revision.number
            AND (access->>'chunk_id' IS NULL OR EXISTS (
              SELECT 1 FROM public.library_search_chunks chunk WHERE chunk.id::text=access->>'chunk_id'
              AND chunk.extraction_id=revision.current_extraction_id
            )) AND EXISTS (
              SELECT 1 FROM public.source_use_subjects subject
              JOIN public.source_use_revisions declaration ON declaration.id=subject.current_revision_id
                AND declaration.subject_id=subject.id AND declaration.project_id=subject.project_id
              WHERE subject.file_revision_id=revision.id AND subject.project_id=scope.id
                AND declaration.state='declared'
                AND declaration.allowed_uses @> to_jsonb(array_append(p_purposes,'research'))
            )
          ))
      )
      WHEN 'research' THEN access->>'scope'='project' AND EXISTS (
        SELECT 1 FROM public.research_results item
        JOIN public.research_result_revisions revision ON revision.result_id=item.id
          AND revision.project_id=item.project_id
        WHERE item.id::text=access->>'doc_id' AND item.project_id=scope.id
          AND revision.id::text=access->>'revision_id'
          AND (NOT p_live OR (
            item.current_revision_id=revision.id
            AND app.library_research_permitted(item.project_id,revision.id,p_purposes)
          ))
      )
      WHEN 'asset' THEN access->>'scope'='project' AND access->>'chunk_id' IS NULL
        AND access->>'doc_id'=access->>'revision_id' AND EXISTS (
          SELECT 1 FROM public.assets item
          WHERE item.id::text=access->>'doc_id' AND item.project_id=scope.id
            AND CASE WHEN jsonb_typeof(access->'asset_version')='number'
                         AND access->>'asset_version' ~ '^[1-9][0-9]*$'
                     THEN item.version >= (access->>'asset_version')::numeric ELSE false END
            AND (NOT p_live OR (item.allow_ai AND item.status<>'recycled'))
        )
      ELSE false END
  )
$$;

-- next statement

CREATE FUNCTION app.context_knowledge_only_matches(p_consumer uuid, p_selection jsonb, p_live boolean, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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

-- next statement

CREATE FUNCTION app.context_knowledge_pair(p_consumer uuid, p_access jsonb, p_live boolean) RETURNS TABLE(entry_id uuid, owner_id uuid, pinned_number integer, head_number integer, pinned_uses jsonb, head_uses jsonb)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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
      AND entry.current_revision_id=head.id AND entry.allow_ai))
$$;

-- next statement

CREATE FUNCTION app.context_knowledge_pins(p_consumer uuid, p_access jsonb, p_owner uuid, p_live boolean, p_required text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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

-- next statement

CREATE FUNCTION app.context_logical_source_access(p_artifacts uuid[]) RETURNS TABLE(project_id uuid, access jsonb)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  SELECT DISTINCT run.project_id,s.source->'access'
  FROM public.artifacts artifact JOIN public.node_runs run ON run.id=artifact.produced_by_run_id
    AND run.project_id=artifact.project_id
  CROSS JOIN LATERAL (VALUES (run.input_snapshot->'production_context_source_evidence'->'sources'),
    (run.input_snapshot->'render_context_source_evidence'->'grants')) facts(body)
  CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(facts.body)='array'
    THEN facts.body ELSE '[]'::jsonb END) s(source)
  WHERE artifact.id=ANY(p_artifacts) AND (
    s.source->'access'->>'kind'='library'
    OR (s.source->'access'->>'kind'='published_knowledge'
      AND s.source->'access'->>'source_kind'='knowledge_only')
  )
$$;

-- next statement

CREATE FUNCTION app.context_public_origin(p_consumer uuid, p_access jsonb, p_live boolean) RETURNS uuid
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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
      AND EXISTS (SELECT 1 FROM public.assets asset
        WHERE asset.id=publication.source_asset_id AND asset.project_id=publication.source_project_id
          AND asset.allow_ai)
      AND artifact.deleted_at IS NULL AND artifact.storage_state='available'))
$$;

-- next statement

CREATE FUNCTION app.context_source_access_current(p_consumer uuid, p_subject uuid, p_source_project uuid, p_kind text, p_access jsonb, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.source_use_subjects subject
    JOIN public.source_use_revisions revision ON revision.id=subject.current_revision_id
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
    WHERE p_purposes IS NOT NULL AND subject.id=p_subject AND subject.project_id=p_source_project
      AND revision.state='declared'
      AND (subject.file_revision_id IS NULL OR EXISTS (
        SELECT 1 FROM public.project_file_revisions original
        JOIN public.project_files item ON item.id=original.file_id AND item.project_id=original.project_id
        WHERE original.id=subject.file_revision_id AND original.project_id=subject.project_id
          AND item.detached_at IS NULL AND item.allow_ai
      ))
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

-- next statement

CREATE FUNCTION app.context_source_edge_matches(p_consumer uuid, p_artifact uuid, p_run uuid, p_role text, p_subject uuid, p_source_project uuid, p_revision uuid, p_kind text, p_access jsonb, p_selection jsonb) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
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
$_$;

-- next statement

CREATE FUNCTION app.director_production_event_context(p_event_id uuid) RETURNS TABLE(owner_user_id uuid, workspace_id uuid, project_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
          SELECT w.owner_user_id, p.workspace_id, p.id
          FROM event_log e
          JOIN outbox_events o ON o.event_id = e.event_id
          JOIN projects p ON p.id = e.project_id AND p.id = o.project_id
          JOIN workspaces w ON w.id = p.workspace_id
          WHERE e.event_id = p_event_id AND o.topic = 'production.facts.v1'
        $$;

-- next statement

CREATE FUNCTION app.emit_workbench_terminal_notice() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
        DECLARE
          shot_uuid uuid;
          notice_id uuid;
          notice jsonb;
        BEGIN
          IF NEW.status IS NOT DISTINCT FROM OLD.status OR
             NEW.status::text NOT IN ('completed','cached','failed','cancelled','completed_after_cancel') OR
             jsonb_typeof(NEW.input_snapshot::jsonb->'workbench_plan') IS DISTINCT FROM 'object'
          THEN RETURN NEW; END IF;
          SELECT g.scope_entity_id INTO shot_uuid FROM graph_versions v
          JOIN production_graphs g ON g.id = v.graph_id
          WHERE v.id = NEW.graph_version_id AND g.project_id = NEW.project_id
            AND g.scope_type = 'shot';
          IF shot_uuid IS NULL THEN RETURN NEW; END IF;
          notice_id := gen_random_uuid();
          notice := jsonb_build_object('project_id', NEW.project_id::text,
            'actor_id', NEW.created_by::text, 'notice', jsonb_build_object(
              'kind', 'execution_changed', 'shot_id', shot_uuid::text, 'node_run_id', NEW.id::text));
          INSERT INTO event_log(id,event_id,project_id,aggregate_type,aggregate_id,event_type,
                                schema_version,actor_id,payload)
          VALUES(gen_random_uuid(),notice_id,NEW.project_id,'shot',shot_uuid,
                 'execution_changed',1,NEW.created_by,notice);
          INSERT INTO outbox_events(id,event_id,project_id,topic,schema_version,payload,status,attempt_count)
          VALUES(gen_random_uuid(),notice_id,NEW.project_id,'production.facts.v1',1,notice,'pending',0);
          RETURN NEW;
        END $$;

-- next statement

CREATE FUNCTION app.final_film_upload_contexts(p_limit integer) RETURNS TABLE(node_run_id uuid)
    LANGUAGE sql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
          SELECT o.node_run_id FROM public.provider_operations o WHERE o.operation_kind IN ('final_film.compose','edit_session.compose') AND o.actual_provider='local_ffmpeg' AND o.provider_operation_id IS NULL
            AND jsonb_array_length(COALESCE(o.request_summary->'upload_objects','[]'::jsonb))>0
            AND (o.status IN ('succeeded','failed','cancelled') OR (o.status='submission_started'
                 AND o.submitted_at<now()-interval '31 minutes'))
          ORDER BY o.updated_at,o.created_at,o.id LIMIT least(greatest(p_limit,0),50)
        $$;

-- next statement

CREATE FUNCTION app.knowledge_entry_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        DECLARE
          target knowledge_revisions%ROWTYPE;
        BEGIN
          IF NEW.current_revision_id IS NOT DISTINCT FROM OLD.current_revision_id THEN
            IF NEW.version <> OLD.version THEN
              RAISE EXCEPTION 'KNOWLEDGE_VERSION_WITHOUT_DECISION';
            END IF;
            IF NEW.publication_status IS DISTINCT FROM OLD.publication_status THEN
              RAISE EXCEPTION 'KNOWLEDGE_STATUS_WITHOUT_DECISION';
            END IF;
            RETURN NEW;
          END IF;
          SELECT * INTO target FROM knowledge_revisions
           WHERE id = NEW.current_revision_id
             AND entry_id = NEW.id
             AND owner_user_id = NEW.owner_user_id;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'KNOWLEDGE_CURRENT_UNKNOWN_REVISION';
          END IF;
          IF NEW.version <> OLD.version + 1 THEN
            RAISE EXCEPTION 'KNOWLEDGE_CURRENT_VERSION_MISMATCH';
          END IF;
          IF target.expected_entry_version <> OLD.version
             OR target.result_entry_version <> OLD.version + 1 THEN
            RAISE EXCEPTION 'KNOWLEDGE_CURRENT_RESULT_MISMATCH';
          END IF;
          IF NEW.publication_status <> target.publication_status THEN
            RAISE EXCEPTION 'KNOWLEDGE_CURRENT_STATUS_MISMATCH';
          END IF;
          IF (NEW.publication_status = 'withdrawn') <> (NEW.withdrawn_at IS NOT NULL) THEN
            RAISE EXCEPTION 'KNOWLEDGE_WITHDRAWN_TIME_MISMATCH';
          END IF;
          RETURN NEW;
        END $$;

-- next statement

CREATE FUNCTION app.knowledge_revision_search_text() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
          NEW.search_text := app.knowledge_search_text_v1(NEW.title, NEW.body);
          RETURN NEW;
        END $$;

-- next statement

CREATE FUNCTION app.knowledge_search_text_v1(title text, body jsonb) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$
          SELECT lower(regexp_replace(concat_ws(' ', title,
            body->>'text', body->>'summary',
            body->>'display_name', body->>'description',
            body->>'theme', body->>'interpretation', body->>'related_material',
            body->'time'->>'label',
            (SELECT string_agg(concat_ws(' ', item->>'heading', item->>'text'), ' ')
               FROM jsonb_array_elements(
                 CASE WHEN jsonb_typeof(body->'sections') = 'array'
                      THEN body->'sections' ELSE '[]'::jsonb END) AS item),
            (SELECT string_agg(value, ' ') FROM jsonb_array_elements_text(
               CASE WHEN jsonb_typeof(body->'aliases') = 'array'
                    THEN body->'aliases' ELSE '[]'::jsonb END))
          ), '\s+', ' ', 'g'))
        $$;

-- next statement

CREATE FUNCTION app.local_render_recovery_contexts(p_limit integer) RETURNS TABLE(node_run_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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
        $$;

-- next statement

CREATE FUNCTION app.lock_project_context_origins(p_project uuid, p_artifact uuid, p_purposes text[], p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS boolean
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
DECLARE artifacts uuid[]; subjects uuid[];
BEGIN
  IF p_project IS DISTINCT FROM p_active_project OR p_purposes IS NULL
     OR cardinality(p_purposes)<1
     OR NOT (p_purposes <@ ARRAY['library_reference','creation','export','external_processing'])
     OR NOT EXISTS (
       SELECT 1 FROM public.artifacts artifact
       JOIN public.projects project ON project.id=artifact.project_id
       JOIN public.workspaces workspace ON workspace.id=project.workspace_id
       WHERE artifact.id=p_artifact AND project.id=p_project AND project.deleted_at IS NULL
         AND workspace.id=p_workspace AND workspace.owner_user_id=p_actor
     )
  THEN RETURN false; END IF;

  artifacts := app.media_context_public_artifacts(p_artifact);
  IF artifacts IS NULL THEN RETURN false; END IF;

  -- A logical library reference has no physical declaration edge to lock.
  PERFORM project.id FROM public.projects project WHERE EXISTS (
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    WHERE logical.access->>'kind'='library' AND logical.project_id=project.id
  ) OR EXISTS (
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    JOIN public.knowledge_entries entry ON entry.id::text=logical.access->>'doc_id'
    JOIN public.knowledge_revisions revision ON revision.entry_id=entry.id
      AND revision.owner_user_id=entry.owner_user_id
    JOIN public.knowledge_source_links link ON link.knowledge_revision_id=revision.id
      AND link.owner_user_id=entry.owner_user_id
    WHERE logical.access->>'kind'='library' AND logical.access->>'source_kind'='knowledge'
      AND logical.access->>'scope'='institution'
      AND link.project_id=project.id
  ) ORDER BY project.id FOR SHARE;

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
  ) OR EXISTS (
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    WHERE logical.access->>'kind'='library' AND logical.access->>'source_kind'='public_asset'
      AND logical.access->>'scope'='institution'
      AND logical.access->>'doc_id'=publication.id::text
  ) ORDER BY publication.id FOR SHARE;
  PERFORM item.id FROM public.assets item WHERE EXISTS (
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    WHERE logical.access->>'kind'='library' AND (
      (logical.access->>'source_kind'='asset' AND logical.project_id=item.project_id
        AND logical.access->>'doc_id'=item.id::text)
      OR (logical.access->>'source_kind'='public_asset' AND EXISTS (
        SELECT 1 FROM public.public_asset_publications publication
        WHERE publication.id::text=logical.access->>'doc_id'
          AND publication.source_asset_id=item.id AND publication.source_project_id=item.project_id
          AND logical.access->>'scope'='institution'
      ))
    )
  ) ORDER BY item.id FOR SHARE;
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
  ) OR EXISTS (
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    WHERE logical.access->>'kind'='library' AND logical.access->>'source_kind'='project_file'
      AND logical.project_id=file.project_id AND logical.access->>'doc_id'=file.id::text
  ) ORDER BY file.id FOR SHARE;
  PERFORM subject.id FROM public.source_use_subjects subject
    WHERE subject.id=ANY(subjects) ORDER BY subject.id FOR SHARE;
  PERFORM entry.id FROM public.knowledge_entries entry WHERE EXISTS (
    SELECT 1 FROM public.artifact_source_uses edge
    WHERE edge.artifact_id=ANY(artifacts) AND edge.source_access_kind='published_knowledge'
      AND edge.access_basis->>'knowledge_entry_id'=entry.id::text
  ) OR EXISTS (SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    WHERE logical.access->>'knowledge_entry_id'=entry.id::text
      OR (logical.access->>'kind'='library' AND logical.access->>'source_kind'='knowledge'
        AND logical.access->>'scope'='institution' AND logical.access->>'doc_id'=entry.id::text))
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
    SELECT 1 FROM app.context_logical_source_access(artifacts) logical
    CROSS JOIN jsonb_each(CASE WHEN jsonb_typeof(logical.access->'pins')='object'
      THEN logical.access->'pins' ELSE '{}'::jsonb END) pin
    WHERE pin.value->>'id'=ref.id::text OR ('export'=ANY(p_purposes)
      AND ref.project_id=logical.project_id AND ref.allowed_use='export'
      AND ref.knowledge_entry_id::text=logical.access->>'knowledge_entry_id'
      AND ref.knowledge_revision_id::text=logical.access->>'knowledge_revision_id')
  ) ORDER BY ref.id FOR SHARE;

  RETURN artifacts IS NOT DISTINCT FROM app.media_context_public_artifacts(p_artifact)
    AND subjects IS NOT DISTINCT FROM app.media_context_public_subjects(artifacts)
    AND app.project_production_origins(p_project,p_artifact,p_purposes,true, p_actor, p_workspace, p_active_project);
END
$$;

-- next statement

CREATE FUNCTION app.media_context_public_artifacts(p_root uuid) RETURNS uuid[]
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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

-- next statement

CREATE FUNCTION app.media_context_public_subjects(p_artifacts uuid[]) RETURNS uuid[]
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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

-- next statement

CREATE FUNCTION app.outbox_metrics() RETURNS TABLE(pending_count bigint, oldest_created_at timestamp with time zone)
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
          SELECT count(*)::bigint, min(created_at)
          FROM outbox_events
          WHERE status = 'pending'
        $$;

-- next statement

CREATE FUNCTION app.pending_director_runtime_wakeups(p_wakeup_id uuid DEFAULT NULL::uuid) RETURNS TABLE(wakeup_id uuid, turn_id uuid, owner_user_id uuid, workspace_id uuid, project_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
          SELECT r.id, c.turn_id, w.owner_user_id, p.workspace_id, p.id
          FROM director_runtime_wakeups r
          JOIN director_runtime_controls c
            ON c.runtime_execution_id = r.runtime_execution_id
           AND c.project_id = r.project_id
          JOIN director_turns t ON t.id = c.turn_id AND t.project_id = c.project_id
          JOIN projects p ON p.id = r.project_id AND p.workspace_id = t.workspace_id
          JOIN workspaces w ON w.id = p.workspace_id
          WHERE r.completed_at IS NULL AND r.dead_letter_at IS NULL
            AND r.next_attempt_at <= now()
            AND (p_wakeup_id IS NULL OR r.id = p_wakeup_id)
          ORDER BY r.next_attempt_at, r.id LIMIT 50
        $$;

-- next statement

CREATE FUNCTION app.pending_director_wakeups(p_inbox_id uuid DEFAULT NULL::uuid) RETURNS TABLE(inbox_id uuid, owner_user_id uuid, workspace_id uuid, project_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
          SELECT d.inbox_id, w.owner_user_id, p.workspace_id, p.id
          FROM director_wakeups d
          JOIN projects p ON p.id = d.project_id
          JOIN workspaces w ON w.id = p.workspace_id
          WHERE d.completed_at IS NULL AND d.dead_letter_at IS NULL
            AND d.next_attempt_at <= now()
            AND (p_inbox_id IS NULL OR d.inbox_id = p_inbox_id)
          ORDER BY d.created_at, d.inbox_id LIMIT 50
        $$;

-- next statement

CREATE FUNCTION app.token_artifact(p_token_hash text) RETURNS TABLE(artifact_id uuid, project_id uuid, object_key text, mime_type character varying, content_hash character varying, expires_at timestamp with time zone, publication_id uuid, publication_item_id uuid, public_asset_link_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
          SELECT a.id, a.project_id, a.object_key, a.mime_type,
                 a.content_hash::varchar, t.expires_at,
                 t.publication_id, t.publication_item_id, t.public_asset_link_id
          FROM artifact_reference_tokens t
          JOIN artifacts a ON a.id = t.artifact_id
          LEFT JOIN public_asset_publications p ON p.id = t.publication_id
          LEFT JOIN project_public_asset_links l ON l.id = t.public_asset_link_id
          LEFT JOIN asset_versions v ON v.id = p.source_asset_version_id
          WHERE t.token_hash = p_token_hash
            AND t.expires_at > now()
            AND a.storage_state = 'available'
            AND a.deleted_at IS NULL
            AND (
              t.publication_id IS NULL
              OR (p.status = 'available' AND p.withdrawn_at IS NULL
                  AND l.detached_at IS NULL AND v.status = 'formal')
            )

            AND NOT EXISTS (
                WITH RECURSIVE media(id, depth) AS (
        SELECT a.id, 0
        UNION
        SELECT s.artifact_id, m.depth + 1
        FROM media m
        JOIN artifact_source_uses u ON u.artifact_id = m.id
        JOIN source_use_subjects s ON s.id = u.source_subject_id
        WHERE s.artifact_id IS NOT NULL AND m.depth < 33
    ), bounded AS (SELECT id, depth FROM media LIMIT 1025),
    required(id) AS (
        SELECT s.id FROM bounded m JOIN source_use_subjects s ON s.artifact_id = m.id
        UNION
        SELECT u.source_subject_id FROM bounded m
          JOIN artifact_source_uses u ON u.artifact_id = m.id
          LIMIT 1025
    )
    SELECT 1 FROM required q
    LEFT JOIN source_use_subjects s ON s.id = q.id
    LEFT JOIN source_use_revisions r ON r.id = s.current_revision_id AND r.subject_id = s.id
    WHERE r.state IS DISTINCT FROM 'declared'
       OR NOT (r.allowed_uses @> '["external_processing"]'::jsonb)
       OR (t.publication_id IS NOT NULL AND NOT (r.allowed_uses @> '["library_reference"]'::jsonb))
    UNION ALL SELECT 1 WHERE t.publication_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM required)
    UNION ALL SELECT 1 FROM bounded WHERE depth > 32
    UNION ALL SELECT 1 WHERE (SELECT count(*) FROM bounded) > 1024
    UNION ALL SELECT 1 WHERE (SELECT count(*) FROM required) > 1024
            )
$$;

-- next statement

CREATE FUNCTION app.linked_edit_media(p_project uuid, p_link uuid, p_publication uuid, p_item uuid, p_purpose text, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(id uuid, project_id uuid, artifact_type character varying, storage_state character varying, content_hash character varying, mime_type character varying, object_key character varying, byte_size bigint)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ WITH permitted AS (
-- Access is evaluated for this one publication item, in a single statement.
WITH RECURSIVE candidate AS (
    SELECT a.id, a.object_key, a.mime_type, a.byte_size, a.content_hash
    FROM public.public_asset_publication_items i
    JOIN public.public_asset_publications p
      ON p.id = i.publication_id AND p.owner_user_id = i.owner_user_id
    JOIN public.projects src ON src.id = p.source_project_id
    JOIN public.workspaces sw ON sw.id = src.workspace_id AND sw.owner_user_id = p.owner_user_id
    JOIN public.asset_versions v ON v.id = p.source_asset_version_id
      AND v.project_id = src.id AND v.status = 'formal'
    JOIN public.asset_version_references ref ON ref.id = i.source_reference_id
      AND ref.asset_version_id = v.id AND ref.project_id = src.id AND ref.artifact_id = i.artifact_id
    JOIN public.artifacts a ON a.id = i.artifact_id AND a.project_id = src.id
    WHERE i.id = p_item AND p.owner_user_id = p_actor
      AND p.status = 'available' AND p.withdrawn_at IS NULL
      AND i.source_asset_version_id = v.id AND i.source_project_id = src.id
      AND p.workspace_id = sw.id AND i.workspace_id = sw.id
      AND a.storage_state = 'available' AND a.deleted_at IS NULL
      AND EXISTS (SELECT 1 FROM public.workspaces cw
                  WHERE cw.id = p_workspace AND cw.owner_user_id = p.owner_user_id)
      AND ((p_project IS NULL AND p_link IS NULL AND p.id = NULL::uuid)
        OR (NULL::uuid IS NULL AND p_project = p_active_project AND EXISTS (
            SELECT 1 FROM public.project_public_asset_links l
            JOIN public.projects dest ON dest.id = l.project_id AND dest.deleted_at IS NULL
            WHERE l.id = p_link AND l.project_id = p_project AND l.publication_id = p.id
              AND l.workspace_id = p_workspace AND dest.workspace_id = l.workspace_id
              AND l.owner_user_id = p.owner_user_id AND l.source_asset_version_id = v.id
              AND l.detached_at IS NULL)))
), media(id, depth) AS (
    SELECT id, 0 FROM candidate
    UNION
    SELECT s.artifact_id, m.depth + 1 FROM media m
    JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    JOIN public.source_use_subjects s ON s.id = u.source_subject_id
    WHERE s.artifact_id IS NOT NULL AND m.depth < 33
), bounded AS (SELECT id, depth FROM media LIMIT 1025),
required(id) AS (
    SELECT s.id FROM bounded m JOIN public.source_use_subjects s ON s.artifact_id = m.id
    UNION
    SELECT u.source_subject_id FROM bounded m JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    LIMIT 1025
)
SELECT c.object_key, c.mime_type, c.byte_size, c.content_hash FROM candidate c
WHERE EXISTS (SELECT 1 FROM required)
  AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth > 32)
  AND (SELECT count(*) FROM bounded) <= 1024 AND (SELECT count(*) FROM required) <= 1024
  AND NOT EXISTS (
    SELECT 1 FROM required q
    LEFT JOIN public.source_use_subjects s ON s.id = q.id
    LEFT JOIN public.source_use_revisions r
      ON r.id = s.current_revision_id AND r.subject_id = s.id AND r.project_id = s.project_id
    WHERE r.state IS NULL OR r.state <> 'declared' OR NOT (r.allowed_uses @> jsonb_build_array('library_reference'::text, p_purpose))
  )
)
SELECT i.artifact_id AS id, i.source_project_id AS project_id, a.artifact_type,
       a.storage_state, c.content_hash, c.mime_type, c.object_key, c.byte_size
FROM permitted c
JOIN public.public_asset_publication_items i ON i.id = p_item AND i.publication_id = p_publication
JOIN public.artifacts a ON a.id = i.artifact_id
WHERE p_purpose IN ('creation', 'export')
 $$;

-- next statement

CREATE FUNCTION app.linked_item_content(p_publication uuid, p_item uuid, p_project uuid, p_link uuid, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(object_key character varying, mime_type character varying, byte_size bigint, content_hash character varying)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
-- Access is evaluated for this one publication item, in a single statement.
WITH RECURSIVE candidate AS (
    SELECT a.id, a.object_key, a.mime_type, a.byte_size, a.content_hash
    FROM public.public_asset_publication_items i
    JOIN public.public_asset_publications p
      ON p.id = i.publication_id AND p.owner_user_id = i.owner_user_id
    JOIN public.projects src ON src.id = p.source_project_id
    JOIN public.workspaces sw ON sw.id = src.workspace_id AND sw.owner_user_id = p.owner_user_id
    JOIN public.asset_versions v ON v.id = p.source_asset_version_id
      AND v.project_id = src.id AND v.status = 'formal'
    JOIN public.asset_version_references ref ON ref.id = i.source_reference_id
      AND ref.asset_version_id = v.id AND ref.project_id = src.id AND ref.artifact_id = i.artifact_id
    JOIN public.artifacts a ON a.id = i.artifact_id AND a.project_id = src.id
    WHERE i.id = p_item AND p.owner_user_id = p_actor
      AND p.status = 'available' AND p.withdrawn_at IS NULL
      AND i.source_asset_version_id = v.id AND i.source_project_id = src.id
      AND p.workspace_id = sw.id AND i.workspace_id = sw.id
      AND a.storage_state = 'available' AND a.deleted_at IS NULL
      AND EXISTS (SELECT 1 FROM public.workspaces cw
                  WHERE cw.id = COALESCE(p_workspace, p.workspace_id)
                    AND cw.owner_user_id = p.owner_user_id)
      AND ((p_project IS NULL AND p_link IS NULL AND p.id = p_publication)
        OR (p_publication IS NULL AND p_project = p_active_project AND EXISTS (
            SELECT 1 FROM public.project_public_asset_links l
            JOIN public.projects dest ON dest.id = l.project_id AND dest.deleted_at IS NULL
            WHERE l.id = p_link AND l.project_id = p_project AND l.publication_id = p.id
              AND l.workspace_id = p_workspace AND dest.workspace_id = l.workspace_id
              AND l.owner_user_id = p.owner_user_id AND l.source_asset_version_id = v.id
              AND l.detached_at IS NULL)))
), media(id, depth) AS (
    SELECT id, 0 FROM candidate
    UNION
    SELECT s.artifact_id, m.depth + 1 FROM media m
    JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    JOIN public.source_use_subjects s ON s.id = u.source_subject_id
    WHERE s.artifact_id IS NOT NULL AND m.depth < 33
), bounded AS (SELECT id, depth FROM media LIMIT 1025),
required(id) AS (
    SELECT s.id FROM bounded m JOIN public.source_use_subjects s ON s.artifact_id = m.id
    UNION
    SELECT u.source_subject_id FROM bounded m JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    LIMIT 1025
)
SELECT c.object_key, c.mime_type, c.byte_size, c.content_hash FROM candidate c
WHERE EXISTS (SELECT 1 FROM required)
  AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth > 32)
  AND (SELECT count(*) FROM bounded) <= 1024 AND (SELECT count(*) FROM required) <= 1024
  AND NOT EXISTS (
    SELECT 1 FROM required q
    LEFT JOIN public.source_use_subjects s ON s.id = q.id
    LEFT JOIN public.source_use_revisions r
      ON r.id = s.current_revision_id AND r.subject_id = s.id AND r.project_id = s.project_id
    WHERE r.state IS NULL OR r.state <> 'declared' OR NOT (r.allowed_uses @> '["library_reference"]'::jsonb)
  )
 $$;

-- next statement

CREATE FUNCTION app.token_artifact_with_render_origin(p_token_hash text) RETURNS TABLE(artifact_id uuid, project_id uuid, object_key text, mime_type character varying, content_hash character varying, expires_at timestamp with time zone, publication_id uuid, publication_item_id uuid, public_asset_link_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ SELECT m.* FROM app.token_artifact(p_token_hash) m WHERE app.render_origins_current(m.artifact_id) $$;

-- next statement

CREATE FUNCTION app.token_artifact_with_delivery_grant(p_token_hash text) RETURNS TABLE(artifact_id uuid, project_id uuid, object_key text, mime_type character varying, content_hash character varying, expires_at timestamp with time zone, publication_id uuid, publication_item_id uuid, public_asset_link_id uuid)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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
    JOIN LATERAL app.token_artifact_with_render_origin(p_token_hash) m ON m.artifact_id=a.artifact_id
$$;

-- next statement

CREATE FUNCTION app.render_input_origins_current(p_root uuid) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ -- Whether a render (or an upstream render it consumes) has complete public origins.
-- Historical downloads do not call this gate. It is for new use only.
WITH RECURSIVE arcs(id,parent) AS NOT MATERIALIZED (
    SELECT edge.artifact_id, subject.artifact_id
    FROM public.artifact_source_uses edge
    JOIN public.source_use_subjects subject ON subject.id=edge.source_subject_id
    WHERE subject.artifact_id IS NOT NULL
    UNION ALL
    SELECT a.id, source.id FROM public.artifacts a
    JOIN public.node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN public.graph_nodes g ON g.id=n.graph_node_id AND g.graph_version_id=n.graph_version_id
    CROSS JOIN jsonb_array_elements(CASE
        WHEN jsonb_typeof(CAST(n.input_snapshot->'private_source_grants' AS jsonb))='array'
        THEN CAST(n.input_snapshot->'private_source_grants' AS jsonb) ELSE '[]' END) private_grant
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(private_grant.value->'selection'->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=private_grant.value->'selection'->>'artifact_hash'
    WHERE g.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
    UNION ALL
    SELECT a.id, source.id FROM public.artifacts a
    JOIN public.node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    CROSS JOIN jsonb_array_elements(CASE
        WHEN jsonb_typeof(n.input_snapshot->'render_context_source_evidence'->'grants')='array'
        THEN n.input_snapshot->'render_context_source_evidence'->'grants' ELSE '[]' END) context_grant
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(context_grant.value->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=context_grant.value->>'content_hash'
    WHERE context_grant.value->>'native_producer_run_id' IS NOT NULL
), lineage(id,depth) AS (
    SELECT p_root,0 UNION
    SELECT arc.parent,c.depth+1 FROM lineage c JOIN arcs arc ON arc.id=c.id WHERE c.depth<33
), bounded AS (SELECT id,depth FROM lineage LIMIT 1025)
SELECT (SELECT count(*) FROM bounded)<=1024 AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth>32)
AND NOT EXISTS (
    SELECT 1 FROM bounded b
    JOIN public.artifacts a ON a.id=b.id
    JOIN public.node_runs n ON n.id=a.produced_by_run_id
    JOIN public.graph_nodes g ON g.id=n.graph_node_id
    WHERE g.node_key IN ('edit_session_render','final_film_assembly') AND (
        ((g.node_key='edit_session_render' OR CAST(n.input_snapshot->'timeline'->>'schema_version' AS text)='2')
         AND n.input_snapshot->'public_inputs' IS NULL)
        OR (CASE WHEN n.input_snapshot->'public_inputs' IS NULL THEN 0
            WHEN jsonb_typeof(n.input_snapshot->'public_inputs')='array' THEN jsonb_array_length(n.input_snapshot->'public_inputs')
            ELSE -1 END)
           <> (CASE WHEN n.input_snapshot->'public_source_grants' IS NULL THEN 0
            WHEN jsonb_typeof(n.input_snapshot->'public_source_grants')='array' THEN jsonb_array_length(n.input_snapshot->'public_source_grants')
            ELSE -1 END)
        OR (CASE WHEN a.artifact_type='subtitle' AND a.mime_type='application/x-subrip'
                          AND n.input_snapshot->>'subtitle_input_kind'='saved_text_and_timing' THEN 0
                 WHEN n.input_snapshot->'public_inputs' IS NULL THEN 0
            WHEN jsonb_typeof(n.input_snapshot->'public_inputs')='array' THEN jsonb_array_length(n.input_snapshot->'public_inputs')
            ELSE -1 END)
           <> (SELECT count(*) FROM public.artifact_source_uses u
               WHERE u.artifact_id=a.id AND u.source_access_kind='public_asset' AND u.input_role NOT LIKE 'context:%')
    )
)
AND NOT EXISTS (
    SELECT 1 FROM bounded b JOIN public.artifact_source_uses u ON u.artifact_id=b.id
    WHERE u.source_access_kind='public_asset' AND u.input_role NOT LIKE 'context:%' AND NOT EXISTS (
        SELECT 1 FROM public.project_public_asset_links l
        JOIN public.public_asset_publications p ON p.id=l.publication_id
        JOIN public.public_asset_publication_items i ON i.publication_id=p.id
        JOIN public.asset_versions v ON v.id=p.source_asset_version_id AND v.status='formal'
        JOIN public.source_use_subjects s ON s.id=u.source_subject_id AND s.artifact_id=i.artifact_id
        JOIN public.source_use_revisions r ON r.id=s.current_revision_id AND r.subject_id=s.id AND r.state='declared'
        JOIN public.artifacts a ON a.id=i.artifact_id AND a.deleted_at IS NULL AND a.storage_state='available'
        WHERE l.project_id=u.project_id AND p.source_project_id=u.source_project_id
          AND (r.allowed_uses @> '["library_reference"]'::jsonb)
          AND l.detached_at IS NULL AND p.status='available' AND p.withdrawn_at IS NULL
          AND replace(CAST(l.id AS text),'-','')=replace(u.access_basis->>'public_asset_link_id','-','')
          AND replace(CAST(i.id AS text),'-','')=replace(u.access_basis->>'publication_item_id','-','')
    )
)

AND NOT EXISTS (
    WITH renders AS (
        SELECT a.id, a.project_id, n.id AS run_id, n.created_by, n.status, n.attempt_no, n.input_hash,
               n.input_snapshot, g.node_key,
               CAST(n.input_snapshot->'render_context_source_evidence' AS jsonb) AS context
        FROM bounded b JOIN public.artifacts a ON a.id=b.id
        JOIN public.node_runs n ON n.id=a.produced_by_run_id
        JOIN public.graph_nodes g ON g.id=n.graph_node_id
        WHERE g.node_key IN ('edit_session_render','final_film_assembly')
    ), selections AS (
        SELECT r.id, r.project_id, r.run_id, grant_row.value AS value, CAST(grant_row.ordinality-1 AS integer) AS position
        FROM renders r CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(r.context->'grants')='array'
            THEN r.context->'grants' ELSE '[]' END) WITH ORDINALITY grant_row
    ), declarations AS (
        SELECT s.id, s.run_id, s.project_id, s.value->>'input_role' AS role, s.value AS selection,
               s.value->'access'->>'kind' AS access_kind,
               replace(revision.key,'-','') AS subject,
               replace(replace(CAST(revision.value AS text),'"',''),'-','') AS revision
        FROM selections s CROSS JOIN jsonb_each(CASE
            WHEN jsonb_typeof(s.value->'source_revisions')='object'
            THEN s.value->'source_revisions' ELSE '{}' END) revision
    )
    SELECT 1 FROM renders r WHERE
        (r.context IS NOT NULL AND (
               jsonb_typeof(r.context) IS DISTINCT FROM 'object'
            OR jsonb_typeof(r.context->'grants') IS DISTINCT FROM 'array'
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
                OR jsonb_typeof(r.context->'origin_saves') IS DISTINCT FROM 'array'
                OR CASE WHEN jsonb_typeof(r.context->'origin_saves')='array'
                   THEN jsonb_array_length(r.context->'origin_saves') ELSE 0 END=0
            ))
            OR (r.context->>'execution' IS NOT NULL AND
                CAST(r.context->'execution' AS jsonb)
                  IS DISTINCT FROM CAST(r.input_snapshot->'planned_execution' AS jsonb))
            OR NOT EXISTS (
                SELECT 1 FROM public.provider_operations m
                WHERE m.node_run_id=r.run_id AND m.attempt_no=r.attempt_no AND m.purpose='primary'
                  AND m.actual_provider='local_ffmpeg' AND m.status='succeeded'
                  AND m.request_fingerprint=r.input_hash AND m.completed_at IS NOT NULL
                  AND m.operation_kind=CASE r.node_key WHEN 'final_film_assembly'
                      THEN 'final_film.compose' ELSE 'edit_session.compose' END
                  AND CAST(m.request_summary->'render_context_source_evidence' AS jsonb)=r.context
            )
            OR NOT EXISTS (
                SELECT 1 FROM public.exports e
                WHERE e.render_node_run_id=r.run_id AND e.project_id=r.project_id AND e.status='completed'
                  AND CAST(e.manifest->'render_context_source_evidence' AS jsonb)=r.context
                  AND replace(CAST(r.id AS text),'-','') IN (
                      replace(e.manifest->>'artifact_id','-',''),
                      replace(e.manifest->>'rendered_artifact_id','-',''),
                      replace(e.manifest->>'subtitle_artifact_id','-','')
                  )
            )
        ))
        OR EXISTS (
            SELECT 1 FROM selections s
            LEFT JOIN public.artifacts a
              ON replace(CAST(a.id AS text),'-','')=replace(s.value->>'artifact_id','-','')
            LEFT JOIN public.project_file_revisions f
              ON replace(CAST(f.id AS text),'-','')=replace(s.value->>'file_revision_id','-','')
            LEFT JOIN public.project_files attached
              ON attached.id=f.file_id AND attached.project_id=f.project_id
            WHERE s.id=r.id AND (
                s.value->>'input_role' IS DISTINCT FROM 'context:' || s.position
                OR s.value->>'origin_turn_id' IS NULL
                OR length(s.value->>'origin_snapshot_hash') IS DISTINCT FROM 64
                OR jsonb_typeof(s.value->'source_revisions') IS DISTINCT FROM 'object'
                OR CASE WHEN s.value->>'native_producer_run_id' IS NOT NULL THEN
                       s.value->>'artifact_id' IS NULL OR s.value->>'file_revision_id' IS NOT NULL
                       OR s.value->>'access' IS NOT NULL
                       OR CAST(s.value->'source_revisions' AS jsonb) IS DISTINCT FROM '{}'
                       OR NOT EXISTS (
                           SELECT 1 FROM public.node_runs native
                           JOIN public.graph_nodes ng ON ng.id=native.graph_node_id
                             AND ng.graph_version_id=native.graph_version_id
                           JOIN public.projects project ON project.id=native.project_id
                           JOIN public.workspaces workspace ON workspace.id=project.workspace_id
                             AND workspace.owner_user_id=native.created_by
                           JOIN public.provider_operations op ON op.node_run_id=native.id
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
                             AND jsonb_typeof(native.input_snapshot->'execution_identity')='object'
                             AND CAST(op.request_summary->'execution_identity' AS jsonb)
                               =CAST(native.input_snapshot->'execution_identity' AS jsonb)
                             AND CAST(op.selection_plan->'execution_identity' AS jsonb)
                               =CAST(native.input_snapshot->'execution_identity' AS jsonb)
                             AND jsonb_typeof(native.input_snapshot->'production_source_evidence')='array'
                             AND CAST(op.request_summary->'production_source_evidence' AS jsonb)
                               =CAST(native.input_snapshot->'production_source_evidence' AS jsonb)
                             AND jsonb_typeof(native.input_snapshot->'execution_identity'->'resolved_references')='array'
                             AND jsonb_array_length(native.input_snapshot->'production_source_evidence')
                               =jsonb_array_length(native.input_snapshot->'execution_identity'->'resolved_references')
                             AND NOT EXISTS (
                                 SELECT 1 FROM jsonb_array_elements(CASE
                                    WHEN jsonb_typeof(native.input_snapshot->'production_source_evidence')='array'
                                    THEN native.input_snapshot->'production_source_evidence' ELSE '[]' END) original_reference
                                 WHERE CAST(original_reference.value->'source_revisions' AS jsonb)
                                     IS DISTINCT FROM '{}'
                             )
                             AND NOT EXISTS (
                                 SELECT 1 FROM public.artifact_source_uses native_edge
                                 WHERE native_edge.artifact_id=a.id
                             )
                             AND CAST(op.request_summary->'production_context_source_evidence' AS jsonb)
                               IS NOT DISTINCT FROM CAST(native.input_snapshot->'production_context_source_evidence' AS jsonb)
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
                                      AS jsonb)=CAST(op.request_summary->'egress_admission' AS jsonb)
                                  AND jsonb_typeof(native.input_snapshot->'production_context_source_evidence'->'sources')='array'
                                  AND jsonb_array_length(native.input_snapshot->'production_context_source_evidence'->'sources') BETWEEN 1 AND 128
                                  AND NOT EXISTS (
                                      SELECT 1 FROM jsonb_array_elements(CASE
                                          WHEN jsonb_typeof(native.input_snapshot->'production_context_source_evidence'->'sources')='array'
                                          THEN native.input_snapshot->'production_context_source_evidence'->'sources'
                                          ELSE '[]' END) original_context
                                      WHERE original_context.value->>'native_producer_run_id' IS NULL
                                  ))
                                 OR (native.input_snapshot->>'planned_execution' IS NULL
                                    AND native.input_snapshot->>'plan_control' IS NULL
                                    AND CAST(native.input_snapshot->'professional_unified' AS jsonb)='true'
                                    AND length(native.input_snapshot->>'workbench_request_hash')=64
                                    AND length(native.input_snapshot->>'plan_fingerprint')=64)
                             )
                       )
                   WHEN s.value->'access'->>'kind'='published_knowledge'
                         AND s.value->'access'->>'source_kind'='knowledge_only'
                   THEN s.value->>'artifact_id' IS NOT NULL OR s.value->>'file_revision_id' IS NOT NULL
                        OR CAST(s.value->'source_revisions' AS jsonb) IS DISTINCT FROM '{}'
                        OR CAST(s.value->'access'->'source_projects' AS jsonb) IS DISTINCT FROM '{}'
                        OR NOT (app.context_knowledge_only_matches(r.project_id,CAST(s.value AS jsonb),true,ARRAY['creation','export']))
                   WHEN s.value->'access'->>'kind'='library'
                   THEN NOT app.context_library_matches(
                        r.project_id,CAST(s.value AS jsonb),true,ARRAY['creation','export'])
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
                    OR attached.detached_at IS NOT NULL OR attached.allow_ai IS NOT TRUE
                    OR f.content_hash IS DISTINCT FROM s.value->>'content_hash'
                    OR (SELECT count(*) FROM declarations d
                        WHERE d.id=s.id AND d.role=s.value->>'input_role')<>1
                    OR NOT EXISTS (
                        SELECT 1 FROM declarations d JOIN public.source_use_subjects subject
                          ON replace(CAST(subject.id AS text),'-','')=d.subject
                        WHERE d.id=s.id AND d.role=s.value->>'input_role'
                          AND subject.project_id=s.project_id AND subject.file_revision_id=f.id
                    )
                ))
            )
        )
        OR EXISTS (
            SELECT 1 FROM declarations d WHERE d.id=r.id AND NOT EXISTS (
                SELECT 1 FROM public.artifact_source_uses u
                WHERE u.artifact_id=r.id AND u.project_id=r.project_id AND u.consumer_node_run_id=r.run_id
                  AND u.input_role=d.role AND replace(CAST(u.source_subject_id AS text),'-','')=d.subject
                  AND replace(CAST(u.source_revision_id AS text),'-','')=d.revision
                  AND (
                      (d.access_kind IS NULL AND u.source_project_id=r.project_id
                       AND u.source_access_kind='private' AND CAST(u.access_basis AS jsonb)='{}'
                       AND EXISTS (
                           SELECT 1 FROM public.source_use_subjects s
                           JOIN public.source_use_revisions current_revision
                             ON current_revision.id=s.current_revision_id
                            AND current_revision.subject_id=s.id
                            AND current_revision.project_id=s.project_id AND current_revision.state='declared'
                           WHERE s.id=u.source_subject_id AND s.project_id=u.source_project_id
                             AND (current_revision.allowed_uses @> '["creation","export"]'::jsonb)
                       ))
                      OR (d.access_kind IS NOT NULL AND (app.context_source_edge_matches(r.project_id,r.id,r.run_id,
        u.input_role,u.source_subject_id,u.source_project_id,u.source_revision_id,
        u.source_access_kind,u.access_basis,d.selection)) AND (app.context_source_access_current(r.project_id,u.source_subject_id,
        u.source_project_id,u.source_access_kind,u.access_basis,ARRAY['creation','export'])))
                  )
            )
        )
        OR (SELECT count(*) FROM declarations d WHERE d.id=r.id)
           <> (SELECT count(*) FROM public.artifact_source_uses u
               WHERE u.artifact_id=r.id AND u.input_role LIKE 'context:%')
)
 $$;

-- next statement

CREATE FUNCTION app.production_origins_current(p_root uuid, p_purposes text[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ SELECT p_root IS NOT NULL AND (p_purposes IS NULL OR p_purposes <@ ARRAY['library_reference','creation','export','external_processing']) AND (-- Read only closure for new uses of media. The caller owns scope and visibility.
WITH RECURSIVE arcs(id,parent) AS NOT MATERIALIZED (
    SELECT edge.artifact_id, subject.artifact_id
    FROM public.artifact_source_uses edge
    JOIN public.source_use_subjects subject ON subject.id=edge.source_subject_id
    WHERE subject.artifact_id IS NOT NULL
    UNION ALL
    SELECT a.id, source.id
    FROM public.artifacts a JOIN public.node_runs n ON n.id=a.produced_by_run_id
    CROSS JOIN jsonb_array_elements(CASE
        WHEN jsonb_typeof(CAST(n.input_snapshot->'production_source_evidence' AS jsonb))='array'
        THEN CAST(n.input_snapshot->'production_source_evidence' AS jsonb) ELSE '[]' END) grant_row
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(grant_row.value->>'artifact_id','-','')
    UNION ALL
    SELECT a.id, source.id
    FROM public.artifacts a JOIN public.node_runs n ON n.id=a.produced_by_run_id
    CROSS JOIN jsonb_array_elements(CASE
        WHEN jsonb_typeof(CAST(n.input_snapshot->'production_context_source_evidence'->'sources'
            AS jsonb))='array'
        THEN CAST(n.input_snapshot->'production_context_source_evidence'->'sources'
            AS jsonb) ELSE '[]' END) context_row
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(context_row.value->>'artifact_id','-','')
    UNION ALL
    SELECT a.id,source.id FROM public.artifacts a
    JOIN public.node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN public.graph_nodes graph ON graph.id=n.graph_node_id AND graph.graph_version_id=n.graph_version_id
    CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(CAST(n.input_snapshot->'private_source_grants' AS jsonb))='array'
      THEN CAST(n.input_snapshot->'private_source_grants' AS jsonb) ELSE '[]' END) private_grant
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(private_grant.value->'selection'->>'artifact_id','-','')
      AND source.project_id=a.project_id AND source.content_hash=private_grant.value->'selection'->>'artifact_hash'
    WHERE graph.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
    UNION ALL
    SELECT a.id,source.id FROM public.artifacts a
    JOIN public.node_runs n ON n.id=a.produced_by_run_id AND n.project_id=a.project_id
    JOIN public.graph_nodes graph ON graph.id=n.graph_node_id AND graph.graph_version_id=n.graph_version_id
    CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(CAST(n.input_snapshot->'render_context_source_evidence'->'grants' AS jsonb))='array'
      THEN CAST(n.input_snapshot->'render_context_source_evidence'->'grants' AS jsonb) ELSE '[]' END) render_context
    JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(render_context.value->>'artifact_id','-','')
      AND source.content_hash=render_context.value->>'content_hash'
      AND (
          (source.project_id=a.project_id AND (render_context.value->'access' IS NULL
              OR jsonb_typeof(render_context.value->'access')='null'))
          OR (render_context.value->'access'->>'kind'='public_asset' AND source.id=app.context_public_origin(
              a.project_id,render_context.value->'access',false))
      )
    WHERE graph.node_key IN ('edit_session_render','final_film_assembly')
      AND n.status IN ('completed','completed_after_cancel')
), lineage(id,depth) AS (
    SELECT p_root,0 UNION
    SELECT arc.parent,b.depth+1 FROM lineage b JOIN arcs arc ON arc.id=b.id WHERE b.depth<33
), bounded AS (SELECT id,depth FROM lineage LIMIT 1025),
origin_rows AS (
    SELECT a.id, a.project_id, a.content_hash, a.artifact_type, n.id AS run_id, n.attempt_no,
           n.project_id AS run_project, n.created_by, n.graph_version_id, n.graph_node_id, n.result_artifact_id,
           n.status, CAST(n.input_snapshot AS jsonb) AS input_snapshot,
           CAST(n.output_summary AS jsonb) AS output_summary, node.node_type,
           node.graph_version_id AS node_version,
           CAST(n.input_snapshot->'execution_identity' AS jsonb) AS identity,
           CAST(n.input_snapshot->'execution_identity'->'resolved_references' AS jsonb) AS refs,
           CAST(n.input_snapshot->'production_source_evidence' AS jsonb) AS grants,
           CAST(n.input_snapshot->'production_context_source_evidence' AS jsonb) AS context,
           CAST(n.input_snapshot->'segment_run_ids' AS jsonb) AS segments,
           CAST(n.output_summary->'segments' AS jsonb) AS segment_outputs
    FROM (SELECT DISTINCT id FROM bounded) b
    JOIN public.artifacts a ON a.id=b.id
    JOIN public.node_runs n ON n.id=a.produced_by_run_id
    JOIN public.graph_nodes node ON node.id=n.graph_node_id
    WHERE node.node_type='voice_concat'
       OR (node.node_type IN ('keyframe','video') AND (
           n.input_snapshot->'execution_identity' IS NOT NULL OR EXISTS (
               SELECT 1 FROM public.provider_operations op
               WHERE op.node_run_id=n.id AND op.attempt_no=n.attempt_no AND op.purpose='primary'
           )
       ))
), producers AS (
    SELECT p.*,
           CASE WHEN jsonb_typeof(refs)='array' THEN jsonb_array_length(refs) ELSE -1 END AS ref_count,
           CASE WHEN jsonb_typeof(grants)='array' THEN jsonb_array_length(grants) ELSE -1 END AS grant_count,
           CASE WHEN jsonb_typeof(context->'sources')='array'
             THEN jsonb_array_length(context->'sources') ELSE -1 END AS context_count,
           CASE WHEN jsonb_typeof(segments)='array' THEN jsonb_array_length(segments) ELSE -1 END AS segment_count,
           CASE WHEN jsonb_typeof(segment_outputs)='array' THEN jsonb_array_length(segment_outputs) ELSE -1 END AS output_count
    FROM origin_rows p
), selected AS (
    SELECT p.*, grant_row.value AS selection, CAST(grant_row.ordinality-1 AS integer) AS position
    FROM producers p CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(p.grants)='array'
        THEN p.grants ELSE '[]' END) WITH ORDINALITY grant_row
), context_selected AS (
    SELECT p.*, grant_row.value AS selection, CAST(grant_row.ordinality-1 AS integer) AS position,
           grant_row.value->'access'->>'kind' AS access_kind
    FROM producers p CROSS JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(p.context->'sources')='array'
        THEN p.context->'sources' ELSE '[]' END) WITH ORDINALITY grant_row
), required_revisions AS (
    SELECT selected.id, selected.project_id, selected.run_id, selected.selection->>'input_role' AS role,
           replace(revision.key,'-','') AS subject, replace(replace(CAST(revision.value AS text),'"',''),'-','') AS revision,
           selected.selection, selected.access_kind
    FROM (SELECT id,project_id,run_id,selection,NULL AS access_kind FROM selected UNION ALL
          SELECT id,project_id,run_id,selection,access_kind FROM context_selected) selected
    CROSS JOIN jsonb_each(CASE WHEN jsonb_typeof(selected.selection->'source_revisions')='object'
        THEN selected.selection->'source_revisions' ELSE '{}' END) revision
), required_subjects(id) AS (
    SELECT s.id FROM bounded b JOIN public.source_use_subjects s ON s.artifact_id=b.id
    UNION
    SELECT edge.source_subject_id
    FROM bounded b JOIN public.artifact_source_uses edge ON edge.artifact_id=b.id
)
SELECT (SELECT count(*) FROM bounded)<=1024
  AND (SELECT count(*) FROM required_revisions)<=1024
  AND (SELECT count(*) FROM required_subjects)<=1024
  AND (NOT (coalesce('library_reference'=ANY(p_purposes),false)) OR EXISTS (SELECT 1 FROM required_subjects))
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
           OR (p.context IS NULL AND jsonb_array_length(CASE
               WHEN jsonb_typeof(p.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources')='array'
               THEN p.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
               ELSE '[]' END)>0)
           OR (p.context IS NOT NULL AND (
                jsonb_typeof(p.context) IS DISTINCT FROM 'object'
                OR p.context_count NOT BETWEEN 0 AND 128
                OR (p.context_count=0) IS DISTINCT FROM (p.context->>'source_basis_hash'=
                   'e0c6f245713f314ef06a5c1f26d39fafccaf1ecf94cd03d6b373c256c4d2364b')
                OR CAST(p.context->>'version' AS text) IS DISTINCT FROM '1'
                OR replace(p.context->>'node_run_id','-','')
                   IS DISTINCT FROM replace(CAST(p.run_id AS text),'-','')
                OR (CASE WHEN p.input_snapshot->>'planned_execution' IS NOT NULL THEN
                     p.context->>'workbench_plan_fingerprint' IS NULL
                     AND p.context->>'plan_id' IS NOT NULL
                     AND p.context->>'plan_id'=p.input_snapshot->'planned_execution'->>'plan_id'
                     AND p.context->>'plan_revision'=p.input_snapshot->'planned_execution'->>'plan_revision'
                     AND p.context->>'plan_hash'=p.input_snapshot->'planned_execution'->>'plan_hash'
                   ELSE
                     p.context_count>0
                     AND length(p.context->>'workbench_plan_fingerprint')=64
                     AND p.context->>'workbench_plan_fingerprint'=p.input_snapshot->>'plan_fingerprint'
                     AND p.context->>'workbench_plan_fingerprint'=
                         p.input_snapshot->'workbench_plan'->>'plan_fingerprint'
                     AND p.context->>'plan_id' IS NULL
                     AND p.context->>'plan_revision' IS NULL
                     AND p.context->>'plan_hash' IS NULL
                     AND jsonb_array_length(CASE
                         WHEN jsonb_typeof(p.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources')='array'
                         THEN p.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
                         ELSE '[]' END)>0
                   END) IS NOT TRUE
                OR length(p.context->>'source_basis_hash') IS DISTINCT FROM 64
                OR length(p.context->>'execution_identity_hash') IS DISTINCT FROM 64
           ))
       ))
       OR (p.node_type<>'voice_concat' AND NOT EXISTS (
           SELECT 1 FROM public.provider_operations op
           WHERE op.node_run_id=p.run_id AND op.attempt_no=p.attempt_no AND op.purpose='primary'
             AND op.status='succeeded' AND op.completed_at IS NOT NULL
             AND op.operation_kind=CASE p.node_type WHEN 'keyframe' THEN 'keyframe.generate'
                  ELSE 'video.generate' END
             AND CAST(op.request_summary->'execution_identity' AS jsonb)=p.identity
             AND CAST(op.selection_plan->'execution_identity' AS jsonb)=p.identity
             AND p.identity->>'request_fingerprint'=op.request_fingerprint
             AND (p.grants IS NULL OR CAST(op.request_summary->'production_source_evidence' AS jsonb)=p.grants)
             AND CAST(op.request_summary->'production_context_source_evidence' AS jsonb)
                 IS NOT DISTINCT FROM p.context
             AND (p.context IS NULL OR (
                 CAST(op.request_summary->'egress_admission' AS jsonb)
                 = CAST(p.context->'egress' AS jsonb)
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
    LEFT JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(p.selection->>'artifact_id','-','')
    LEFT JOIN public.project_file_revisions file_source
      ON replace(CAST(file_source.id AS text),'-','')=replace(p.selection->>'file_revision_id','-','')
    LEFT JOIN public.project_files attached_file
      ON attached_file.id=file_source.file_id AND attached_file.project_id=file_source.project_id
    WHERE p.selection->>'input_role' IS DISTINCT FROM 'context:' || p.position
       OR p.selection->>'origin_turn_id' IS NULL
       OR length(p.selection->>'origin_snapshot_hash') IS DISTINCT FROM 64
       OR jsonb_typeof(p.selection->'source_revisions') IS DISTINCT FROM 'object'
       OR (p.selection->'access' IS NOT NULL AND jsonb_typeof(p.selection->'access')<>'null'
          AND (p.access_kind IS NULL OR p.access_kind NOT IN ('public_asset','published_knowledge','library')))
       OR CASE WHEN p.selection->>'native_producer_run_id' IS NOT NULL THEN
           p.selection->>'file_revision_id' IS NOT NULL OR p.selection->>'access' IS NOT NULL
           OR CAST(p.selection->'source_revisions' AS jsonb) IS DISTINCT FROM '{}'
           OR NOT EXISTS (
               SELECT 1 FROM producers native
               WHERE native.id=source.id AND native.project_id=p.project_id
                 AND native.node_type IN ('keyframe','video')
                 AND replace(CAST(native.run_id AS text),'-','')
                     =replace(p.selection->>'native_producer_run_id','-','')
                 AND native.grants IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(native.grants)='array'
                       THEN native.grants ELSE '[]' END) original_reference
                     WHERE CAST(original_reference.value->'source_revisions' AS jsonb)
                         IS DISTINCT FROM '{}'
                 )
                 AND EXISTS (SELECT 1 FROM public.projects project
                    JOIN public.workspaces workspace ON workspace.id=project.workspace_id
                    WHERE project.id=native.project_id AND workspace.owner_user_id=native.created_by)
                 AND (
                    (native.input_snapshot->>'planned_execution' IS NOT NULL AND native.context IS NOT NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM jsonb_array_elements(CASE
                           WHEN jsonb_typeof(native.context->'sources')='array'
                           THEN native.context->'sources' ELSE '[]' END) original_context
                         WHERE original_context.value->>'native_producer_run_id' IS NULL
                     ))
                    OR (native.input_snapshot->>'planned_execution' IS NULL
                        AND native.input_snapshot->>'plan_control' IS NULL
                                    AND native.input_snapshot->>'production_context_source_evidence' IS NULL
                                    AND jsonb_array_length(CASE WHEN jsonb_typeof(
                                        native.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
                                    )='array' THEN native.input_snapshot->'workbench_plan'->'semantic_intent'->'formal_story_media_sources'
                                    ELSE '[]' END)=0
                        AND CAST(native.input_snapshot->'professional_unified' AS jsonb)='true'
                        AND length(native.input_snapshot->>'workbench_request_hash')=64
                        AND length(native.input_snapshot->>'plan_fingerprint')=64)
                 )
           )
         WHEN p.access_kind='published_knowledge' AND p.selection->'access'->>'source_kind'='knowledge_only'
         THEN NOT (app.context_knowledge_only_matches(p.project_id,p.selection,
            p_purposes IS NOT NULL,p_purposes))
         WHEN p.access_kind='library'
         THEN NOT app.context_library_matches(p.project_id,p.selection,p_purposes IS NOT NULL,p_purposes)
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
           OR (p_purposes IS NOT NULL AND (
               attached_file.id IS NULL OR attached_file.detached_at IS NOT NULL
               OR attached_file.allow_ai IS NOT TRUE
           ))
           OR (SELECT count(*) FROM required_revisions q
               WHERE q.id=p.id AND q.role=p.selection->>'input_role') <> 1
           OR NOT EXISTS (
               SELECT 1 FROM required_revisions q
               JOIN public.source_use_subjects subject
                 ON replace(CAST(subject.id AS text),'-','')=q.subject
               WHERE q.id=p.id AND q.role=p.selection->>'input_role'
                 AND subject.project_id=file_source.project_id AND subject.file_revision_id=file_source.id
           )
       ))
  )
  AND NOT EXISTS (
    SELECT 1 FROM selected p
    LEFT JOIN public.artifacts source
      ON replace(CAST(source.id AS text),'-','')=replace(p.selection->>'artifact_id','-','')
    WHERE source.id IS NULL OR source.id=p.id OR source.project_id<>p.project_id
       OR source.deleted_at IS NOT NULL OR source.storage_state<>'available'
       OR source.content_hash IS DISTINCT FROM p.selection->>'content_hash'
       OR jsonb_typeof(p.selection->'source_revisions') IS DISTINCT FROM 'object'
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
             SELECT 1 FROM public.node_runs segment
             JOIN public.graph_nodes prerequisite ON prerequisite.id=segment.graph_node_id
             JOIN public.graph_edges edge ON edge.upstream_node_id=prerequisite.id
             JOIN public.node_runs original ON original.id=source.produced_by_run_id
             JOIN public.provider_operations op ON op.node_run_id=original.id
             WHERE replace(CAST(segment.id AS text),'-','')=replace(p.selection->>'segment_run_id','-','')
               AND segment.project_id=p.project_id AND source.project_id=p.project_id
               AND segment.graph_version_id=p.graph_version_id AND prerequisite.node_type='voice'
               AND edge.graph_version_id=p.graph_version_id AND edge.downstream_node_id=p.graph_node_id
               AND edge.required AND segment.result_artifact_id=source.id AND source.artifact_type='audio'
               AND CAST(segment.input_snapshot->>'segment_index' AS text)=CAST(p.position AS text)
               AND segment.input_snapshot->>'plan_fingerprint'=p.input_snapshot->>'plan_fingerprint'
               AND CAST(segment.input_snapshot->'target' AS jsonb)=p.input_snapshot->'target'
               AND segment.input_snapshot->'voice_execution'->>'engine'='voice_model'
               AND original.project_id=p.project_id AND original.result_artifact_id=source.id
               AND original.status IN ('completed','completed_after_cancel')
               AND original.output_summary->>'artifact_id'=p.selection->>'artifact_id'
               AND original.output_summary->>'content_hash'=source.content_hash
               AND original.input_snapshot->'voice_execution'->>'engine'='voice_model'
               AND op.attempt_no=original.attempt_no AND op.purpose='primary'
               AND op.operation_kind='voice.generate' AND op.status='succeeded'
               AND op.completed_at IS NOT NULL
               AND CAST(op.request_summary->'voice_execution' AS jsonb)
                   =CAST(original.input_snapshot->'voice_execution' AS jsonb)
               AND CAST(op.response_summary->'voice_execution' AS jsonb)
                   =CAST(original.input_snapshot->'voice_execution' AS jsonb)
               AND ((segment.status IN ('completed','completed_after_cancel') AND source.produced_by_run_id=segment.id)
                    OR (segment.status='cached' AND source.produced_by_run_id=segment.reused_from_run_id))
           )
       ))
  )
  AND NOT EXISTS (
    SELECT 1 FROM required_revisions q
    WHERE NOT EXISTS (
      SELECT 1 FROM public.artifact_source_uses edge
      JOIN public.source_use_subjects subject
        ON subject.id=edge.source_subject_id AND subject.project_id=edge.source_project_id
      WHERE edge.artifact_id=q.id AND edge.project_id=q.project_id AND edge.consumer_node_run_id=q.run_id
        AND ((q.access_kind IS NULL AND edge.source_project_id=q.project_id
              AND edge.source_access_kind='private') OR (app.context_source_edge_matches(q.project_id,q.id,q.run_id,
            edge.input_role,edge.source_subject_id,edge.source_project_id,edge.source_revision_id,
            edge.source_access_kind,edge.access_basis,q.selection)))
        AND edge.input_role=q.role AND replace(CAST(edge.source_subject_id AS text),'-','')=q.subject
        AND replace(CAST(edge.source_revision_id AS text),'-','')=q.revision
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM producers p JOIN public.artifact_source_uses edge ON edge.artifact_id=p.id
    WHERE NOT EXISTS (
      SELECT 1 FROM required_revisions q
      WHERE q.id=p.id AND edge.project_id=q.project_id AND edge.consumer_node_run_id=q.run_id
        AND ((q.access_kind IS NULL AND edge.source_project_id=q.project_id
              AND edge.source_access_kind='private') OR (app.context_source_edge_matches(q.project_id,q.id,q.run_id,
            edge.input_role,edge.source_subject_id,edge.source_project_id,edge.source_revision_id,
            edge.source_access_kind,edge.access_basis,q.selection)))
        AND edge.input_role=q.role AND replace(CAST(edge.source_subject_id AS text),'-','')=q.subject
        AND replace(CAST(edge.source_revision_id AS text),'-','')=q.revision
    )
  )
  AND NOT EXISTS (
    SELECT 1 FROM required_subjects q
    LEFT JOIN public.source_use_subjects s ON s.id=q.id
    LEFT JOIN public.source_use_revisions r
      ON r.id=s.current_revision_id AND r.subject_id=s.id AND r.project_id=s.project_id
    WHERE p_purposes IS NOT NULL
      AND (r.state IS DISTINCT FROM 'declared' OR NOT (r.allowed_uses @> to_jsonb(p_purposes)))
  )
  AND NOT EXISTS (
    SELECT 1 FROM bounded b JOIN public.artifact_source_uses edge ON edge.artifact_id=b.id
    WHERE p_purposes IS NOT NULL AND edge.input_role LIKE 'context:%'
      AND edge.source_access_kind<>'private' AND NOT (app.context_source_access_current(edge.project_id,edge.source_subject_id,
            edge.source_project_id,edge.source_access_kind,edge.access_basis,p_purposes))
  )
) $$;

-- next statement

CREATE FUNCTION app.project_production_origins(p_project uuid, p_artifact uuid, p_purposes text[], p_check_render boolean, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        SELECT EXISTS(SELECT 1 FROM public.artifacts a JOIN public.projects p ON p.id=a.project_id
          JOIN public.workspaces w ON w.id=p.workspace_id
          WHERE a.id=p_artifact AND a.project_id=p_project AND p_project=p_active_project
            AND p.deleted_at IS NULL
            AND w.owner_user_id=p_actor AND w.id=p_workspace
            AND app.production_origins_current(a.id,p_purposes)
            AND (NOT p_check_render OR app.render_input_origins_current(a.id)))
        $$;

-- next statement

CREATE FUNCTION app.project_render_origins(p_project uuid, p_artifact uuid, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        SELECT EXISTS(SELECT 1 FROM public.artifacts a JOIN public.projects p ON p.id=a.project_id
          JOIN public.workspaces w ON w.id=p.workspace_id
          WHERE a.id=p_artifact AND a.project_id=p_project AND p_project=p_active_project
            AND p.deleted_at IS NULL
            AND w.owner_user_id=p_actor AND w.id=p_workspace
            AND app.render_origins_current(a.id))
        $$;

-- next statement

CREATE FUNCTION app.public_edit_media(p_project uuid, p_link uuid, p_publication uuid, p_item uuid, p_purpose text, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(id uuid, project_id uuid, artifact_type character varying, storage_state character varying, content_hash character varying, mime_type character varying, object_key character varying, byte_size bigint)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ SELECT m.* FROM app.linked_edit_media(p_project,p_link,p_publication,p_item,p_purpose, p_actor, p_workspace, p_active_project) m WHERE app.render_input_origins_current(m.id) AND app.production_origins_current(m.id,ARRAY['library_reference',p_purpose]) $$;

-- next statement

CREATE FUNCTION app.public_item_content(p_publication uuid, p_item uuid, p_project uuid, p_link uuid, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(object_key character varying, mime_type character varying, byte_size bigint, content_hash character varying)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ SELECT m.* FROM app.linked_item_content(p_publication,p_item,p_project,p_link, p_actor, p_workspace, p_active_project) m WHERE app.render_input_origins_current((SELECT i.artifact_id FROM public.public_asset_publication_items i WHERE i.id=p_item)) AND app.production_origins_current((SELECT i.artifact_id FROM public.public_asset_publication_items i WHERE i.id=p_item),ARRAY['library_reference']) $$;

-- next statement

CREATE FUNCTION app.public_item_summaries(p_publication uuid, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(id uuid, media_kind character varying, role character varying, mime_type character varying, width integer, height integer, duration_seconds double precision, preview_available boolean)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ -- Safe card fields. Object locators and private source identities stay internal.
SELECT member.id, a.artifact_type AS media_kind, ref.reference_role AS role,
       a.mime_type, a.width, a.height, a.duration_seconds,
       EXISTS (SELECT 1 FROM app.public_item_content(pub.id, member.id, NULL, NULL, p_actor, p_workspace, p_active_project)) AS preview_available
FROM public.public_asset_publication_items member
JOIN public.public_asset_publications pub ON pub.id = member.publication_id
    AND pub.owner_user_id = member.owner_user_id
JOIN public.asset_version_references ref ON ref.id = member.source_reference_id
    AND ref.asset_version_id = pub.source_asset_version_id AND ref.artifact_id = member.artifact_id
JOIN public.artifacts a ON a.id = ref.artifact_id AND a.project_id = pub.source_project_id
WHERE pub.id = p_publication AND pub.owner_user_id = p_actor
  AND EXISTS (SELECT 1 FROM public.workspaces selected
              WHERE selected.id = COALESCE(p_workspace, pub.workspace_id)
                AND selected.owner_user_id = pub.owner_user_id)
ORDER BY member.created_at, member.id
 $$;

-- next statement

CREATE FUNCTION app.public_media_context_source(p_project uuid, p_link uuid, p_item uuid, p_content_hash text, p_purposes text[], p_lock boolean, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(artifact_id uuid, content_hash text, link_version integer, publication_revision integer, source_project_id uuid, subject_id uuid, revision_id uuid)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
DECLARE root_id uuid; artifacts uuid[]; subjects uuid[]; uses text[];
BEGIN
  IF p_project IS DISTINCT FROM p_active_project OR p_content_hash IS NULL
     OR p_content_hash !~ '^[0-9a-f]{64}$' OR p_purposes IS NULL
     OR NOT (p_purposes @> ARRAY['creation','external_processing']
             AND p_purposes <@ ARRAY['creation','external_processing']
         OR p_purposes @> ARRAY['creation','export'] AND p_purposes <@ ARRAY['creation','export'])
  THEN RETURN; END IF;
  uses := array_append(p_purposes,'library_reference');

  -- The public item routine owns actor/workspace/link checks and publication membership.
  SELECT visual.id INTO root_id
    FROM app.public_vision_source(p_project,p_link,p_item,true,false, p_actor, p_workspace, p_active_project) visual
    WHERE visual.content_hash=p_content_hash AND visual.artifact_type IN ('image','video');
  artifacts := app.media_context_public_artifacts(root_id);
  subjects := app.media_context_public_subjects(artifacts);
  IF artifacts IS NULL OR subjects IS NULL OR cardinality(subjects)=0 THEN RETURN; END IF;

  IF p_lock THEN
    PERFORM l.id FROM public.project_public_asset_links l
      JOIN public.public_asset_publications pub ON pub.id=l.publication_id
      JOIN public.public_asset_publication_items item ON item.publication_id=pub.id
      JOIN public.asset_versions version ON version.id=pub.source_asset_version_id
      JOIN public.assets asset ON asset.id=pub.source_asset_id AND asset.project_id=pub.source_project_id
      WHERE l.id=p_link AND l.project_id=p_project AND item.id=p_item AND item.artifact_id=root_id
      FOR SHARE OF l,pub,version,asset;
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
    FROM app.public_vision_source(p_project,p_link,p_item,true,false, p_actor, p_workspace, p_active_project) visual
    CROSS JOIN public.source_use_subjects subject
    JOIN public.source_use_revisions revision ON revision.id=subject.current_revision_id
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
    WHERE visual.id=root_id AND visual.content_hash=p_content_hash
      AND subject.id=ANY(subjects) AND revision.state='declared'
      AND revision.allowed_uses @> to_jsonb(uses)
    ORDER BY subject.id;
END
$_$;

-- next statement

CREATE FUNCTION app.public_render_grant(p_project uuid, p_link uuid, p_publication uuid, p_item uuid, p_artifact uuid, p_hash text, p_kind text, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(source_project_id uuid, source_subject_id uuid, source_revision_id uuid)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        BEGIN
          IF p_project IS DISTINCT FROM p_active_project
             OR NOT EXISTS (SELECT 1 FROM app.public_edit_media(p_project,p_link,p_publication,p_item,'export', p_actor, p_workspace, p_active_project) m
               WHERE m.id=p_artifact AND m.content_hash=p_hash AND m.artifact_type=p_kind)
          THEN RETURN; END IF;
          -- Serialise declaration changes, link detach, withdrawal and soft deletion.
          -- Re-read eligibility after locks using a fresh statement snapshot.
          PERFORM owner_project.id FROM public.projects owner_project
          WHERE owner_project.id IN (
            WITH RECURSIVE parents(id) AS (
                SELECT p_artifact UNION SELECT ss.artifact_id FROM parents
                JOIN public.artifact_source_uses edge ON edge.artifact_id=parents.id
                JOIN public.source_use_subjects ss ON ss.id=edge.source_subject_id
                WHERE ss.artifact_id IS NOT NULL
            )
            SELECT a.project_id FROM parents JOIN public.artifacts a ON a.id=parents.id
            UNION SELECT u.source_project_id FROM parents JOIN public.artifact_source_uses u ON u.artifact_id=parents.id
          ) ORDER BY owner_project.id FOR SHARE OF owner_project;
          PERFORM a.id FROM public.artifacts a
          JOIN public.projects p ON a.project_id=p.id
          JOIN public.public_asset_publications pub ON pub.id=p_publication AND pub.source_project_id=p.id
          JOIN public.asset_versions v ON v.id=pub.source_asset_version_id
          JOIN public.assets asset ON asset.id=pub.source_asset_id AND asset.project_id=pub.source_project_id
          JOIN public.project_public_asset_links l ON l.id=p_link AND l.publication_id=pub.id
          WHERE a.id=p_artifact
          FOR SHARE OF a,pub,v,l,asset;
          RETURN QUERY
            SELECT s.project_id,s.id,r.id FROM app.public_edit_media(p_project,p_link,p_publication,p_item,'export', p_actor, p_workspace, p_active_project) m
            JOIN public.source_use_subjects s ON s.artifact_id=m.id AND s.project_id=m.project_id
            JOIN public.source_use_revisions r ON r.id=s.current_revision_id AND r.subject_id=s.id
            WHERE m.id=p_artifact AND m.content_hash=p_hash AND m.artifact_type=p_kind
              AND EXISTS (SELECT 1 FROM public.public_asset_publications publication
                JOIN public.assets asset ON asset.id=publication.source_asset_id
                  AND asset.project_id=publication.source_project_id
                WHERE publication.id=p_publication AND asset.allow_ai)
              AND r.state='declared' AND r.allowed_uses @> '["library_reference","export"]'::jsonb;
        END $$;

-- next statement

CREATE FUNCTION app.public_vision_source(p_project uuid, p_link uuid, p_item uuid, p_preview boolean, p_lock boolean, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS TABLE(id uuid, project_id uuid, artifact_type character varying, storage_state character varying, object_key text, mime_type character varying, byte_size bigint, content_hash character varying, publication_revision integer, link_version integer, revision_key text)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ #variable_conflict use_column
BEGIN IF p_lock THEN RETURN QUERY -- Resolve only the item fixed by this consuming project link.
-- (Keep braces out of this comment: the file is expanded with str.format.)
WITH RECURSIVE candidate AS (
    SELECT a.id, a.project_id, CAST(a.artifact_type AS varchar) AS artifact_type,
           CAST(a.storage_state AS varchar) AS storage_state, a.object_key, a.mime_type,
           a.byte_size, CAST(a.content_hash AS varchar) AS content_hash,
           p.revision AS publication_revision, l.version AS link_version
    FROM public.project_public_asset_links l
    JOIN public.public_asset_publications p ON p.id = l.publication_id
      AND p.owner_user_id = l.owner_user_id AND p.source_asset_version_id = l.source_asset_version_id
    JOIN public.public_asset_publication_items i ON i.publication_id = p.id AND i.id = p_item
    JOIN public.artifacts a ON a.id = i.artifact_id
    JOIN public.asset_versions v ON v.id = p.source_asset_version_id
    JOIN public.assets source_asset ON source_asset.id=p.source_asset_id
      AND source_asset.project_id=p.source_project_id AND source_asset.allow_ai
    WHERE l.id = p_link AND l.project_id = p_project AND EXISTS (SELECT 1 FROM app.public_item_content(NULL, p_item, p_project, p_link, p_actor, p_workspace, p_active_project))
    FOR SHARE OF l,p,a,v,source_asset
), media(id, depth) AS (
    SELECT id, 0 FROM candidate
    UNION
    SELECT s.artifact_id, m.depth + 1 FROM media m
    JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    JOIN public.source_use_subjects s ON s.id = u.source_subject_id
    WHERE s.artifact_id IS NOT NULL AND m.depth < 33
), bounded AS (SELECT id, depth FROM media LIMIT 1025),
required(id) AS (
    SELECT s.id FROM bounded m JOIN public.source_use_subjects s ON s.artifact_id = m.id
    UNION
    SELECT u.source_subject_id FROM bounded m JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    LIMIT 1025
), grants AS (
    SELECT s.id, s.project_id, r.id AS revision_id, r.state,
           (r.allowed_uses @> '["external_processing"]'::jsonb) AS external_allowed
    FROM required q
    JOIN public.source_use_subjects s ON s.id = q.id
    LEFT JOIN public.source_use_revisions r
      ON r.id = s.current_revision_id AND r.subject_id = s.id AND r.project_id = s.project_id
)
, locked_projects AS MATERIALIZED (
            SELECT p.id FROM public.projects p WHERE p.id IN (
              SELECT project_id FROM grants UNION
              SELECT a.project_id FROM bounded b JOIN public.artifacts a ON a.id=b.id)
            ORDER BY p.id FOR SHARE OF p)
SELECT c.*, (SELECT encode(sha256(convert_to(string_agg(revision_id::text, ',' ORDER BY revision_id), 'UTF8')), 'hex') FROM grants) AS revision_key FROM candidate c
WHERE (SELECT count(*) FROM bounded) <= 1024 AND (SELECT count(*) FROM required) <= 1024
  AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth > 32)
  AND (p_preview OR NOT EXISTS (
      SELECT 1 FROM grants WHERE state IS NULL OR state <> 'declared' OR NOT external_allowed
  ))
  AND (SELECT count(*) FROM locked_projects) > 0
; ELSE RETURN QUERY -- Resolve only the item fixed by this consuming project link.
-- The permitted placeholder is a boolean subquery: the PG migration passes a
-- call to app.public_item_content, the SQLite loader passes a flat WITH list
-- followed by its own SELECT (see vision_public._sqlite_sql).
-- (Keep braces out of this comment: the file is expanded with str.format.)
WITH RECURSIVE candidate AS (
    SELECT a.id, a.project_id, CAST(a.artifact_type AS varchar) AS artifact_type,
           CAST(a.storage_state AS varchar) AS storage_state, a.object_key, a.mime_type,
           a.byte_size, CAST(a.content_hash AS varchar) AS content_hash,
           p.revision AS publication_revision, l.version AS link_version
    FROM public.project_public_asset_links l
    JOIN public.public_asset_publications p ON p.id = l.publication_id
      AND p.owner_user_id = l.owner_user_id AND p.source_asset_version_id = l.source_asset_version_id
    JOIN public.public_asset_publication_items i ON i.publication_id = p.id AND i.id = p_item
    JOIN public.artifacts a ON a.id = i.artifact_id
    JOIN public.asset_versions v ON v.id = p.source_asset_version_id
    JOIN public.assets source_asset ON source_asset.id=p.source_asset_id
      AND source_asset.project_id=p.source_project_id AND source_asset.allow_ai
    WHERE l.id = p_link AND l.project_id = p_project AND EXISTS (SELECT 1 FROM app.public_item_content(NULL, p_item, p_project, p_link, p_actor, p_workspace, p_active_project))

), media(id, depth) AS (
    SELECT id, 0 FROM candidate
    UNION
    SELECT s.artifact_id, m.depth + 1 FROM media m
    JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    JOIN public.source_use_subjects s ON s.id = u.source_subject_id
    WHERE s.artifact_id IS NOT NULL AND m.depth < 33
), bounded AS (SELECT id, depth FROM media LIMIT 1025),
required(id) AS (
    SELECT s.id FROM bounded m JOIN public.source_use_subjects s ON s.artifact_id = m.id
    UNION
    SELECT u.source_subject_id FROM bounded m JOIN public.artifact_source_uses u ON u.artifact_id = m.id
    LIMIT 1025
), grants AS (
    SELECT s.id, s.project_id, r.id AS revision_id, r.state,
           (r.allowed_uses @> '["external_processing"]'::jsonb) AS external_allowed
    FROM required q
    JOIN public.source_use_subjects s ON s.id = q.id
    LEFT JOIN public.source_use_revisions r
      ON r.id = s.current_revision_id AND r.subject_id = s.id AND r.project_id = s.project_id
)

SELECT c.*, (SELECT encode(sha256(convert_to(string_agg(revision_id::text, ',' ORDER BY revision_id), 'UTF8')), 'hex') FROM grants) AS revision_key FROM candidate c
WHERE (SELECT count(*) FROM bounded) <= 1024 AND (SELECT count(*) FROM required) <= 1024
  AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth > 32)
  AND (p_preview OR NOT EXISTS (
      SELECT 1 FROM grants WHERE state IS NULL OR state <> 'declared' OR NOT external_allowed
  ))

; END IF; END $$;

-- next statement

CREATE FUNCTION app.reject_model_history_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
          RAISE EXCEPTION 'model and provider evidence history is immutable';
        END $$;

-- next statement

CREATE FUNCTION app.reject_provider_operation_for_cached_run() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
          IF NEW.node_run_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM node_runs WHERE id = NEW.node_run_id AND status = 'cached'
          ) THEN
            RAISE EXCEPTION 'cached node run cannot create provider operation';
          END IF;
          RETURN NEW;
        END; $$;

-- next statement

CREATE FUNCTION app.render_origins_current(p_root uuid) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        SELECT app.render_input_origins_current(p_root)
               AND app.production_origins_current(p_root,NULL)
        $$;

-- next statement

CREATE FUNCTION app.research_result_current_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        DECLARE
          target research_result_revisions%ROWTYPE;
        BEGIN
          IF NEW.current_revision_id IS NOT DISTINCT FROM OLD.current_revision_id THEN
            IF NEW.version < OLD.version THEN
              RAISE EXCEPTION 'RESEARCH_RESULT_VERSION_REGRESSION';
            END IF;
            IF NEW.version > OLD.version + 1 THEN
              RAISE EXCEPTION 'RESEARCH_RESULT_VERSION_SKIP';
            END IF;
            RETURN NEW;
          END IF;
          SELECT * INTO target FROM research_result_revisions
           WHERE id = NEW.current_revision_id
             AND result_id = NEW.id
             AND project_id = NEW.project_id;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'RESEARCH_CURRENT_UNKNOWN_REVISION';
          END IF;
          IF target.applied_result_version IS NULL THEN
            RAISE EXCEPTION 'RESEARCH_CURRENT_UNAPPLIED_REVISION';
          END IF;
          IF target.applied_result_version <> OLD.version + 1 THEN
            RAISE EXCEPTION 'RESEARCH_CURRENT_VERSION_MISMATCH';
          END IF;
          IF target.base_revision_id IS DISTINCT FROM OLD.current_revision_id THEN
            RAISE EXCEPTION 'RESEARCH_CURRENT_BASE_MISMATCH';
          END IF;
          NEW.version := OLD.version + 1;
          RETURN NEW;
        END $$;

-- next statement

CREATE FUNCTION app.research_revision_search_text() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
          NEW.search_text := app.research_search_text_v1(NEW.body);
          RETURN NEW;
        END $$;

-- next statement

CREATE FUNCTION app.research_search_text_v1(body jsonb) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS $$
          SELECT lower(regexp_replace(concat_ws(' ',
            body->>'text', body->>'coverage_note',
            body->>'display_name', body->>'description',
            body->>'theme', body->>'interpretation', body->>'related_material',
            body->'time'->>'label',
            (SELECT string_agg(value, ' ') FROM jsonb_array_elements_text(
               CASE WHEN jsonb_typeof(body->'aliases') = 'array'
                    THEN body->'aliases' ELSE '[]'::jsonb END)),
            (SELECT string_agg(
                concat_ws(' ', item->>'label', item->>'description', item->'time'->>'label'),
                ' ')
               FROM jsonb_array_elements(
                 CASE WHEN jsonb_typeof(body->'items') = 'array'
                      THEN body->'items' ELSE '[]'::jsonb END) AS item)
          ), '\s+', ' ', 'g'))
        $$;

-- next statement

CREATE FUNCTION app.source_other_project_uses(p_project uuid, p_subject uuid, p_actor uuid, p_workspace uuid, p_active_project uuid) RETURNS bigint
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$ -- Return aggregates only, scoped from the authenticated origin to the same Owner.
WITH RECURSIVE owned(id) AS (
    SELECT p.id FROM public.projects p JOIN public.workspaces w ON w.id=p.workspace_id
    WHERE w.owner_user_id=p_actor AND p.deleted_at IS NULL
), origin AS (
    SELECT s.id,s.file_revision_id,s.artifact_id FROM public.source_use_subjects s
    JOIN public.projects p ON p.id=s.project_id JOIN owned o ON o.id=p.id
    WHERE s.id=p_subject AND p.id=p_project AND p.id=p_active_project AND p.workspace_id=p_workspace
), descendants(subject_id,depth) AS (
    SELECT id,0 FROM origin UNION
    SELECT next.id,d.depth+1 FROM descendants d
    JOIN public.artifact_source_uses u ON u.source_subject_id=d.subject_id
    JOIN owned o ON o.id=u.project_id
    JOIN public.source_use_subjects next ON next.project_id=u.project_id AND next.artifact_id=u.artifact_id
    WHERE d.depth<33
), bounded AS (SELECT * FROM descendants LIMIT 1025),
media(id) AS (
    SELECT artifact_id FROM origin WHERE artifact_id IS NOT NULL
    UNION SELECT u.artifact_id FROM bounded b JOIN public.artifact_source_uses u ON u.source_subject_id=b.subject_id
    JOIN owned o ON o.id=u.project_id
), base_research(id) AS (
    SELECT c.research_revision_id FROM origin s JOIN public.research_citations c
      ON c.project_id=p_project AND c.file_revision_id=s.file_revision_id
    UNION SELECT r.research_revision_id FROM origin s JOIN public.research_analyses a
      ON a.project_id=p_project AND a.file_revision_id=s.file_revision_id
    JOIN public.research_analysis_results r ON r.project_id=a.project_id AND r.analysis_id=a.id
), research(id,depth) AS (
    SELECT id,0 FROM base_research UNION
    SELECT r.id,y.depth+1 FROM research y JOIN public.research_result_revisions r
      ON r.project_id=p_project AND coalesce(r.restores_revision_id,r.accepts_revision_id,r.base_revision_id)=y.id
    WHERE y.depth<33
), research_bound AS (SELECT * FROM research LIMIT 1025),
impacts(kind,id) AS (
    SELECT 'output',u.id FROM bounded b JOIN public.artifact_source_uses u ON u.source_subject_id=b.subject_id
    JOIN owned o ON o.id=u.project_id WHERE u.project_id<>p_project
    UNION SELECT 'library',l.id FROM media m JOIN public.public_asset_publication_items i ON i.artifact_id=m.id
    JOIN public.project_public_asset_links l ON l.publication_id=i.publication_id AND l.owner_user_id=p_actor
    JOIN owned o ON o.id=l.project_id WHERE l.project_id<>p_project AND l.detached_at IS NULL
    UNION SELECT 'knowledge',r.id FROM research_bound y JOIN public.knowledge_source_links s
      ON s.research_revision_id=y.id AND s.project_id=p_project AND s.owner_user_id=p_actor
    JOIN public.knowledge_revisions old ON old.id=s.knowledge_revision_id
    JOIN public.project_knowledge_references r ON r.knowledge_entry_id=old.entry_id AND r.owner_user_id=p_actor
    JOIN public.knowledge_revisions pin ON pin.id=r.knowledge_revision_id AND pin.number>=old.number
    JOIN owned o ON o.id=r.project_id WHERE r.project_id<>p_project AND r.detached_at IS NULL
)
SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM origin) THEN -1
    WHEN EXISTS(SELECT 1 FROM bounded WHERE depth>32) OR (SELECT count(*) FROM bounded)>1024
      OR EXISTS(SELECT 1 FROM research_bound WHERE depth>32) OR (SELECT count(*) FROM research_bound)>1024 THEN -2
    ELSE (SELECT count(*) FROM impacts) END
 $$;

-- next statement

CREATE FUNCTION app.validate_cross_context_provenance() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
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

-- next statement

CREATE FUNCTION app.validate_public_render_provenance() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
        BEGIN
          IF NEW.source_access_kind='private' THEN
            IF NEW.access_basis <> '{}'::jsonb OR NEW.project_id<>NEW.source_project_id THEN
              RAISE EXCEPTION 'SOURCE_USE_SCOPE_INVALID'; END IF;
            RETURN NEW;
          END IF;
          IF NEW.source_access_kind<>'public_asset' OR NOT EXISTS (
            SELECT 1 FROM public.node_runs n
            JOIN public.artifacts output ON output.id=NEW.artifact_id
              AND output.project_id=n.project_id AND output.produced_by_run_id=n.id
            JOIN public.source_use_subjects s ON s.id=NEW.source_subject_id AND s.project_id=NEW.source_project_id
            JOIN public.project_public_asset_links l ON l.id=(NEW.access_basis->>'public_asset_link_id')::uuid
              AND l.project_id=n.project_id
            JOIN public.public_asset_publications p ON p.id=l.publication_id AND p.owner_user_id=l.owner_user_id
              AND p.source_project_id=s.project_id AND p.source_asset_version_id=l.source_asset_version_id
            JOIN public.public_asset_publication_items i ON i.publication_id=p.id AND i.artifact_id=s.artifact_id
              AND i.id=(NEW.access_basis->>'publication_item_id')::uuid AND i.source_project_id=s.project_id
            CROSS JOIN LATERAL jsonb_array_elements(n.input_snapshot->'public_source_grants') g
            WHERE n.id=NEW.consumer_node_run_id AND n.project_id=NEW.project_id
              AND NEW.access_basis=jsonb_build_object('public_asset_link_id',l.id,'publication_id',p.id,
                         'publication_item_id',i.id,'source_artifact_id',s.artifact_id)
              AND g->'access_basis'=NEW.access_basis AND g->>'source_subject_id'=s.id::text
              AND g->>'source_project_id'=s.project_id::text AND g->>'source_revision_id'=NEW.source_revision_id::text
              AND NEW.input_role=concat(g->>'media_kind',':',g->>'clip_index')
              AND EXISTS (SELECT 1 FROM jsonb_array_elements(n.input_snapshot->'public_inputs') inp
                WHERE inp->>'artifact_id'=s.artifact_id::text AND inp->>'artifact_hash'=g->>'artifact_hash'
                  AND inp->>'media_kind'=g->>'media_kind' AND inp->>'clip_index'=g->>'clip_index'
                  AND inp->'source'->>'kind'='public_material' AND inp->'source'->>'public_asset_link_id'=l.id::text
                  AND inp->'source'->>'publication_id'=p.id::text AND inp->'source'->>'publication_item_id'=i.id::text)
          ) THEN RAISE EXCEPTION 'SOURCE_USE_BASIS_INVALID'; END IF;
          RETURN NEW;
        END $$;

-- next statement

CREATE TABLE director_runtime_checkpoints.checkpoint_blobs (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    channel text NOT NULL,
    version text NOT NULL,
    type text NOT NULL,
    blob bytea
);

-- next statement

CREATE TABLE director_runtime_checkpoints.checkpoint_migrations (
    v integer NOT NULL
);

-- next statement

CREATE TABLE director_runtime_checkpoints.checkpoint_writes (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    checkpoint_id text NOT NULL,
    task_id text NOT NULL,
    idx integer NOT NULL,
    channel text NOT NULL,
    type text,
    blob bytea NOT NULL,
    task_path text DEFAULT ''::text NOT NULL
);

-- next statement

CREATE TABLE director_runtime_checkpoints.checkpoints (
    thread_id text NOT NULL,
    checkpoint_ns text DEFAULT ''::text NOT NULL,
    checkpoint_id text NOT NULL,
    parent_checkpoint_id text,
    type text,
    checkpoint jsonb NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL
);

-- next statement

CREATE TABLE public.artifact_reference_tokens (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    token_hash character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_by_run_id uuid,
    created_by_user_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    egress_admission jsonb,
    publication_id uuid,
    publication_item_id uuid,
    public_asset_link_id uuid,
    owner_user_id uuid,
    CONSTRAINT ck_artifact_reference_token_creator CHECK (((created_by_run_id IS NOT NULL) <> (created_by_user_id IS NOT NULL))),
    CONSTRAINT ck_artifact_reference_token_public_all_or_none CHECK ((((publication_id IS NULL) = (publication_item_id IS NULL)) AND ((publication_id IS NULL) = (public_asset_link_id IS NULL)) AND ((publication_id IS NULL) = (owner_user_id IS NULL))))
);

-- next statement

CREATE TABLE public.artifact_source_uses (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    source_subject_id uuid NOT NULL,
    source_project_id uuid NOT NULL,
    source_revision_id uuid NOT NULL,
    consumer_node_run_id uuid NOT NULL,
    input_role character varying(40) NOT NULL,
    source_access_kind character varying(24) DEFAULT 'private'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    access_basis jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT ck_artifact_source_access_kind CHECK (source_access_kind IN ('private','public_asset','published_knowledge'))
);

-- next statement

CREATE TABLE public.artifacts (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    artifact_type public.artifact_type NOT NULL,
    storage_state public.artifact_state DEFAULT 'quarantined'::public.artifact_state NOT NULL,
    object_key text NOT NULL,
    content_hash character(64) NOT NULL,
    mime_type character varying(120) NOT NULL,
    byte_size bigint NOT NULL,
    width integer,
    height integer,
    duration_seconds numeric(10,3),
    produced_by_run_id uuid,
    deleted_at timestamp with time zone,
    delete_reason character varying(240),
    legal_hold boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT artifacts_byte_size_check CHECK ((byte_size >= 0)),
    CONSTRAINT artifacts_duration_seconds_check CHECK (((duration_seconds IS NULL) OR (duration_seconds >= (0)::numeric))),
    CONSTRAINT artifacts_height_check CHECK (((height IS NULL) OR (height > 0))),
    CONSTRAINT artifacts_width_check CHECK (((width IS NULL) OR (width > 0)))
);

-- next statement

CREATE TABLE public.asset_tag_links (
    asset_id uuid NOT NULL,
    tag_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.asset_tags (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    name character varying(80) NOT NULL,
    normalized_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.asset_version_references (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    asset_version_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    reference_role character varying(40) NOT NULL,
    label character varying(160) DEFAULT ''::character varying NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.asset_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    asset_id uuid NOT NULL,
    version_number integer NOT NULL,
    kind character varying(40) NOT NULL,
    name character varying(160) NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    status character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    base_publication_id uuid,
    base_public_asset_link_id uuid,
    adoption_request_key character varying(160),
    adoption_request_hash character(64),
    adopted_asset_revision integer,
    creation_request_key character varying(160),
    creation_request_hash character(64),
    CONSTRAINT ck_asset_version_adoption_all_or_none CHECK ((((adoption_request_key IS NULL) = (adoption_request_hash IS NULL)) AND ((adoption_request_key IS NULL) = (adopted_asset_revision IS NULL)))),
    CONSTRAINT ck_asset_version_creation_all_or_none CHECK (((creation_request_key IS NULL) = (creation_request_hash IS NULL))),
    CONSTRAINT ck_asset_version_number_positive CHECK ((version_number > 0)),
    CONSTRAINT ck_asset_version_public_base CHECK (((base_publication_id IS NULL) = (base_public_asset_link_id IS NULL))),
    CONSTRAINT ck_asset_versions_status CHECK (status IN ('candidate','formal','historical','rejected'))
);

-- next statement

CREATE TABLE public.assets (
    allow_ai boolean DEFAULT true NOT NULL,
    ai_permission_revision integer DEFAULT 1 NOT NULL,
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    kind character varying(40) NOT NULL,
    name character varying(160) NOT NULL,
    description text DEFAULT ''::text NOT NULL,
    status character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    current_version_id uuid,
    creation_request_key character varying(160),
    creation_request_hash character(64),
    CONSTRAINT ck_assets_status CHECK (status IN ('draft','active','recycled'))
);

-- next statement

CREATE TABLE public.canvas_revisions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    revision_number integer NOT NULL,
    base_shot_version integer NOT NULL,
    visual_description text NOT NULL,
    shot_type character varying(40) NOT NULL,
    camera_move character varying(80) NOT NULL,
    dialogue text DEFAULT ''::text NOT NULL,
    source character varying(24) DEFAULT 'user'::character varying NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    duration_seconds numeric(8,3) DEFAULT 3 NOT NULL,
    CONSTRAINT ck_canvas_revision_base_version_positive CHECK ((base_shot_version > 0)),
    CONSTRAINT ck_canvas_revision_duration_positive CHECK ((duration_seconds > (0)::numeric)),
    CONSTRAINT ck_canvas_revision_number_positive CHECK ((revision_number > 0))
);

-- next statement

CREATE TABLE public.director_board_states (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    mode character varying(16) DEFAULT '2d'::character varying NOT NULL,
    camera jsonb DEFAULT '{}'::jsonb NOT NULL,
    characters jsonb DEFAULT '[]'::jsonb NOT NULL,
    scene jsonb DEFAULT '{}'::jsonb NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    updated_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_director_board_version_positive CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.director_business_flow_instances (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    supervisor_run_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    plan_revision integer NOT NULL,
    flow_key character varying(120) NOT NULL,
    definition_key character varying(120) NOT NULL,
    definition_version character varying(80) NOT NULL,
    contract_hash character(64) NOT NULL,
    input_hash character(64) NOT NULL,
    input_data jsonb NOT NULL,
    scope_type character varying(24) NOT NULL,
    scope_entity_id uuid NOT NULL,
    created_by_turn_id uuid,
    revision integer DEFAULT 1 NOT NULL,
    status character varying(32) DEFAULT 'pending'::character varying NOT NULL,
    wait_reason character varying(80),
    terminal_reason character varying(80),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT ck_flow_instance_finished CHECK ((status IN ('succeeded','failed','cancelled')) = (finished_at IS NOT NULL)),
    CONSTRAINT ck_flow_instance_plan_revision CHECK ((plan_revision > 0)),
    CONSTRAINT ck_flow_instance_revision CHECK ((revision > 0)),
    CONSTRAINT ck_flow_instance_scope CHECK (scope_type IN ('project','scene','shot')),
    CONSTRAINT ck_flow_instance_status CHECK (status IN ('pending','running','waiting','paused','succeeded','failed','cancelled')),
    CONSTRAINT ck_flow_instance_terminal_reason CHECK ((status IN ('succeeded','failed','cancelled')) = (terminal_reason IS NOT NULL)),
    CONSTRAINT ck_flow_instance_wait_reason CHECK (status IN ('succeeded','failed','cancelled') OR wait_reason IS NOT NULL OR status = 'pending')
);

-- next statement

CREATE TABLE public.director_business_flow_step_attempts (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    step_id uuid NOT NULL,
    instance_id uuid NOT NULL,
    supervisor_run_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    plan_revision integer NOT NULL,
    scope_type character varying(24) NOT NULL,
    scope_entity_id uuid NOT NULL,
    attempt_no integer NOT NULL,
    control_epoch integer DEFAULT 0 NOT NULL,
    input_hash character(64) NOT NULL,
    payload_hash character(64) NOT NULL,
    input_snapshot jsonb NOT NULL,
    action_kind character varying(32) NOT NULL,
    action_key character varying(120) NOT NULL,
    command_key character varying(200) NOT NULL,
    authorization_ref uuid,
    node_run_id uuid,
    receipt_ref jsonb,
    result_refs jsonb NOT NULL,
    unresolved_external boolean DEFAULT false NOT NULL,
    error_code character varying(80),
    revision integer DEFAULT 1 NOT NULL,
    status character varying(32) DEFAULT 'pending'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_flow_attempt_action_kind CHECK (action_kind IN ('read','proposal','apply','production','repair','review')),
    CONSTRAINT ck_flow_attempt_epoch CHECK ((control_epoch >= 0)),
    CONSTRAINT ck_flow_attempt_no CHECK ((attempt_no > 0)),
    CONSTRAINT ck_flow_attempt_production_receipt CHECK ((((action_kind)::text <> 'production'::text) OR ((status)::text <> 'succeeded'::text) OR (node_run_id IS NOT NULL))),
    CONSTRAINT ck_flow_attempt_revision CHECK ((revision > 0)),
    CONSTRAINT ck_flow_attempt_scope CHECK (scope_type IN ('project','scene','shot')),
    CONSTRAINT ck_flow_attempt_status CHECK (status IN ('pending','running','waiting_user','waiting_execution','unknown_submission','succeeded','failed','cancelled')),
    CONSTRAINT ck_flow_attempt_unknown_unresolved CHECK ((((status)::text <> 'unknown_submission'::text) OR unresolved_external))
);

-- next statement

CREATE TABLE public.director_business_flow_steps (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    instance_id uuid NOT NULL,
    supervisor_run_id uuid NOT NULL,
    plan_id uuid NOT NULL,
    plan_revision integer NOT NULL,
    step_key character varying(120) NOT NULL,
    scope_type character varying(24) NOT NULL,
    scope_entity_id uuid NOT NULL,
    required boolean DEFAULT true NOT NULL,
    input_refs jsonb NOT NULL,
    completion_spec jsonb NOT NULL,
    dependencies jsonb NOT NULL,
    result_refs jsonb NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    status character varying(32) DEFAULT 'pending'::character varying NOT NULL,
    wait_reason character varying(80),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_flow_step_revision CHECK ((revision > 0)),
    CONSTRAINT ck_flow_step_scope CHECK (scope_type IN ('project','scene','shot')),
    CONSTRAINT ck_flow_step_status CHECK (status IN ('pending','ready','running','waiting_user','waiting_execution','blocked','succeeded','failed','skipped','cancelled','superseded'))
);

-- next statement

CREATE TABLE public.director_inbox (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    consumer_id character varying(100) NOT NULL,
    event_id uuid NOT NULL,
    received_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.director_invocations (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    invocation_key character varying(200) NOT NULL,
    step_key character varying(160) NOT NULL,
    attempt integer NOT NULL,
    input_hash character varying(64) NOT NULL,
    model_resolution jsonb NOT NULL,
    request_snapshot jsonb NOT NULL,
    output_schema jsonb NOT NULL,
    intent_version character varying(100) NOT NULL,
    status character varying(32) NOT NULL,
    validated_output jsonb,
    output_hash character varying(64),
    token_usage jsonb NOT NULL,
    reported_cost numeric(20,8),
    cost_status character varying(16) NOT NULL,
    error_code character varying(120),
    response_summary jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    submission_started_at timestamp with time zone,
    finished_at timestamp with time zone,
    CONSTRAINT ck_director_invocation_attempt CHECK ((attempt > 0)),
    CONSTRAINT ck_director_invocation_cost CHECK (((((cost_status)::text = 'unknown'::text) AND (reported_cost IS NULL)) OR (((cost_status)::text = 'reported'::text) AND (reported_cost IS NOT NULL) AND (reported_cost >= (0)::numeric)))),
    CONSTRAINT ck_director_invocation_output CHECK (((((status)::text = 'completed'::text) AND (output_hash IS NOT NULL) AND (validated_output IS NOT NULL)) OR (((status)::text <> 'completed'::text) AND (output_hash IS NULL) AND (validated_output IS NULL)))),
    CONSTRAINT ck_director_invocation_status CHECK (status IN ('prepared','submission_started','completed','failed','unknown_submission'))
);

-- next statement

CREATE TABLE public.director_master_run_control_receipts (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    master_run_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    operation character varying(16) NOT NULL,
    expected_revision integer NOT NULL,
    request_hash character(64) NOT NULL,
    result_revision integer NOT NULL,
    result_data jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_master_run_receipt_expected CHECK ((expected_revision > 0)),
    CONSTRAINT ck_master_run_receipt_operation CHECK (operation IN ('pause','resume','cancel','verify')),
    CONSTRAINT ck_master_run_receipt_result CHECK ((result_revision = (expected_revision + 1)))
);

-- next statement

CREATE TABLE public.director_master_run_plans (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    master_run_id uuid NOT NULL,
    revision integer NOT NULL,
    schema_version character varying(80) NOT NULL,
    plan_hash character(64) NOT NULL,
    plan_data jsonb NOT NULL,
    decision_ref uuid NOT NULL,
    created_by_turn_id uuid,
    created_by_actor_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_master_run_plan_revision CHECK ((revision > 0))
);

-- next statement

CREATE TABLE public.director_master_runs (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    source_thread_id uuid NOT NULL,
    origin_turn_id uuid NOT NULL,
    origin_turn_kind character varying(16) DEFAULT 'agent'::character varying NOT NULL,
    goal text NOT NULL,
    current_plan_id uuid,
    status character varying(24) DEFAULT 'planning'::character varying NOT NULL,
    desired_state character varying(16) DEFAULT 'run'::character varying NOT NULL,
    wait_reason character varying(80),
    control_epoch integer DEFAULT 0 NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    deadline_at timestamp with time zone,
    finished_at timestamp with time zone,
    archived_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    delivery_verification jsonb,
    CONSTRAINT ck_master_run_archive_terminal CHECK (archived_at IS NULL OR (status IN ('succeeded','failed','cancelled') AND finished_at IS NOT NULL AND archived_at >= finished_at)),
    CONSTRAINT ck_master_run_control_epoch CHECK ((control_epoch >= 0)),
    CONSTRAINT ck_master_run_deadline_after_create CHECK (((deadline_at IS NULL) OR (deadline_at >= created_at))),
    CONSTRAINT ck_master_run_desired_state CHECK (desired_state IN ('run','pause','cancel')),
    CONSTRAINT ck_master_run_finished CHECK ((status IN ('succeeded','failed','cancelled')) = (finished_at IS NOT NULL)),
    CONSTRAINT ck_master_run_finished_after_create CHECK (((finished_at IS NULL) OR (finished_at >= created_at))),
    CONSTRAINT ck_master_run_goal CHECK (((length(TRIM(BOTH FROM goal)) >= 1) AND (length(goal) <= 16000))),
    CONSTRAINT ck_master_run_origin_kind CHECK (((origin_turn_kind)::text = 'agent'::text)),
    CONSTRAINT ck_master_run_revision CHECK ((revision > 0)),
    CONSTRAINT ck_master_run_status CHECK (status IN ('planning','running','waiting','paused','stopping','succeeded','failed','cancelled'))
);

-- next statement

CREATE TABLE public.director_messages (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    thread_id uuid NOT NULL,
    project_id uuid NOT NULL,
    role character varying(16) NOT NULL,
    content text NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    turn_id uuid,
    ordinal integer,
    CONSTRAINT ck_director_message_ordinal CHECK (((ordinal IS NULL) OR (ordinal >= 0)))
);

-- next statement

CREATE TABLE public.director_proposal_items (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    proposal_id uuid NOT NULL,
    project_id uuid NOT NULL,
    command character varying(64) NOT NULL,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    expected_target_version integer,
    rationale text DEFAULT ''::text NOT NULL,
    benefit text DEFAULT ''::text NOT NULL,
    cost text DEFAULT ''::text NOT NULL,
    risk text DEFAULT ''::text NOT NULL,
    impact text DEFAULT ''::text NOT NULL,
    status character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    decided_at timestamp with time zone
);

-- next statement

CREATE TABLE public.director_proposals (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    thread_id uuid NOT NULL,
    scope_type character varying(16) NOT NULL,
    scope_entity_id uuid NOT NULL,
    status character varying(20) DEFAULT 'pending'::character varying NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    decided_at timestamp with time zone
);

-- next statement

CREATE TABLE public.director_runtime_controls (
    runtime_execution_id uuid NOT NULL,
    project_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    engine_version character varying(120) NOT NULL,
    state_schema_version character varying(120) NOT NULL,
    status character varying(24) NOT NULL,
    revision integer NOT NULL,
    lease_owner character varying(160),
    lease_epoch integer NOT NULL,
    lease_expires_at timestamp with time zone,
    stop_requested_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    checkpoint_ref jsonb,
    CONSTRAINT ck_director_runtime_checkpoint_ref CHECK (     checkpoint_ref IS NULL OR (         jsonb_typeof(checkpoint_ref) = 'object'         AND checkpoint_ref->>'thread_id' =             'dramaforge:' || project_id || ':' || turn_id || ':' || runtime_execution_id ||             ':epoch:' || (checkpoint_ref->>'lease_epoch')         AND length(checkpoint_ref->>'thread_id') <= 240         AND length(checkpoint_ref->>'checkpoint_ns') <= 120         AND length(checkpoint_ref->>'checkpoint_id') BETWEEN 1 AND 200         AND (checkpoint_ref->>'state_hash') ~ '^[a-f0-9]{64}$'         AND checkpoint_ref->>'engine_version' = engine_version         AND checkpoint_ref->>'state_schema_version' = state_schema_version         AND state_schema_version IN ('director-agent-v2', 'director-runtime-state-v2')         AND jsonb_typeof(checkpoint_ref->'lease_epoch') = 'number'         AND (checkpoint_ref->>'lease_epoch') ~ '^[1-9][0-9]*$'         AND jsonb_typeof(checkpoint_ref->'runtime_revision') = 'number'         AND (checkpoint_ref->>'runtime_revision') ~ '^[1-9][0-9]*$'     ) IS TRUE),
    CONSTRAINT ck_director_runtime_control_epoch CHECK ((lease_epoch >= 0)),
    CONSTRAINT ck_director_runtime_control_lease CHECK ((((lease_owner IS NULL) AND (lease_expires_at IS NULL)) OR ((lease_owner IS NOT NULL) AND (lease_expires_at IS NOT NULL)))),
    CONSTRAINT ck_director_runtime_control_revision CHECK ((revision > 0)),
    CONSTRAINT ck_director_runtime_control_status CHECK (status IN ('active','waiting','stopped','completed','failed','stale'))
);

-- next statement

CREATE TABLE public.director_runtime_signal_claims (
    signal_id uuid NOT NULL,
    project_id uuid NOT NULL,
    runtime_execution_id uuid NOT NULL,
    reason character varying(32) NOT NULL,
    reference_id uuid NOT NULL,
    expected_revision integer NOT NULL,
    lease_epoch integer NOT NULL,
    claimed_at timestamp with time zone DEFAULT now() NOT NULL,
    request_hash character(64),
    outcome character varying(16),
    applied_runtime_revision integer,
    settled_at timestamp with time zone,
    CONSTRAINT ck_director_runtime_signal_epoch CHECK ((lease_epoch > 0)),
    CONSTRAINT ck_director_runtime_signal_outcome CHECK (((((outcome IS NULL) AND (settled_at IS NULL) AND (applied_runtime_revision IS NULL)) OR (((outcome)::text = 'applied'::text) AND (settled_at IS NOT NULL) AND (applied_runtime_revision > 0)) OR (((outcome)::text = 'obsolete'::text) AND (settled_at IS NOT NULL) AND ((applied_runtime_revision IS NULL) OR (applied_runtime_revision > 0)))) IS TRUE)),
    CONSTRAINT ck_director_runtime_signal_revision CHECK ((expected_revision > 0))
);

-- next statement

CREATE TABLE public.director_runtime_wakeups (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    runtime_execution_id uuid NOT NULL,
    kind character varying(16) NOT NULL,
    dedupe_key character varying(200) NOT NULL,
    payload jsonb NOT NULL,
    attempt_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    dead_letter_at timestamp with time zone,
    last_error character varying(120),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_director_runtime_wakeup_attempts CHECK (((attempt_count >= 0) AND (attempt_count <= 5))),
    CONSTRAINT ck_director_runtime_wakeup_kind CHECK (kind IN ('start','resume','stop','recovery'))
);

-- next statement

CREATE TABLE public.director_threads (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    scope_type character varying(16) NOT NULL,
    scope_entity_id uuid NOT NULL,
    title character varying(200) DEFAULT 'Director'::character varying NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.director_tool_calls (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    turn_id uuid NOT NULL,
    step integer NOT NULL,
    call_id character varying(200) NOT NULL,
    tool_name character varying(160) NOT NULL,
    tool_version character varying(80) NOT NULL,
    schema_hash character(64) NOT NULL,
    args_hash character(64) NOT NULL,
    arguments jsonb NOT NULL,
    result jsonb NOT NULL,
    status character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_director_tool_call_status CHECK (status IN ('pending','running','completed','failed','cancelled','unknown_submission')),
    CONSTRAINT ck_director_tool_call_step CHECK ((step >= 0))
);

-- next statement

CREATE TABLE public.director_turns (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    scope_type character varying(24) NOT NULL,
    scope_entity_id uuid NOT NULL,
    request_key character varying(200) NOT NULL,
    context_hash character(64) NOT NULL,
    input_versions jsonb DEFAULT '{}'::jsonb NOT NULL,
    intent_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    model_resolution jsonb DEFAULT '{}'::jsonb NOT NULL,
    transport_record_id character varying(200),
    transport_status character varying(32) DEFAULT 'created'::character varying NOT NULL,
    request_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    response_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    token_usage jsonb DEFAULT '{}'::jsonb NOT NULL,
    provider_cost numeric(20,8),
    cost_status character varying(16) DEFAULT 'unknown'::character varying NOT NULL,
    currency character(3) DEFAULT 'USD'::bpchar NOT NULL,
    output_hash character(64),
    output_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    status character varying(24) DEFAULT 'queued'::character varying NOT NULL,
    wait_reason character varying(80),
    revision integer DEFAULT 1 NOT NULL,
    proposal_id uuid,
    dispatched_command_key character varying(200),
    node_run_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    step_count integer DEFAULT 0 NOT NULL,
    schema_repair_count integer DEFAULT 0 NOT NULL,
    deadline timestamp with time zone,
    last_error text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    engine_version character varying(120),
    state_schema_version character varying(120),
    runtime_execution_id uuid,
    runtime_revision integer,
    thread_id uuid,
    turn_kind character varying(16) DEFAULT 'workflow'::character varying NOT NULL,
    origin_agent_turn_id uuid,
    agent_control_epoch integer DEFAULT 0 NOT NULL,
    agent_lease_token uuid,
    agent_lease_expires_at timestamp with time zone,
    stop_requested_at timestamp with time zone,
    master_run_id uuid,
    plan_revision integer,
    business_flow_step_attempt_id uuid,
    CONSTRAINT ck_director_turn_control_epoch CHECK ((agent_control_epoch >= 0)),
    CONSTRAINT ck_director_turn_cost_status CHECK (cost_status IN ('unknown','reported')),
    CONSTRAINT ck_director_turn_engine_binding CHECK ((((engine_version IS NULL) AND (state_schema_version IS NULL) AND (runtime_execution_id IS NULL)) OR ((engine_version IS NOT NULL) AND (state_schema_version IS NOT NULL) AND (runtime_execution_id IS NOT NULL)))),
    CONSTRAINT ck_director_turn_flow_attempt_scope CHECK (((business_flow_step_attempt_id IS NULL) OR ((master_run_id IS NOT NULL) AND (plan_revision IS NOT NULL)))),
    CONSTRAINT ck_director_turn_kind CHECK (turn_kind IN ('agent','workflow')),
    CONSTRAINT ck_director_turn_master_plan CHECK ((((plan_revision IS NULL) OR (plan_revision > 0)) AND ((plan_revision IS NULL) OR (master_run_id IS NOT NULL)))),
    CONSTRAINT ck_director_turn_revision_positive CHECK ((revision > 0)),
    CONSTRAINT ck_director_turn_runtime_revision CHECK (((runtime_revision IS NULL) OR (runtime_revision > 0))),
    CONSTRAINT ck_director_turn_schema_repair_bounded CHECK (((schema_repair_count >= 0) AND (schema_repair_count <= 1))),
    CONSTRAINT ck_director_turn_status CHECK (status IN ('queued','thinking','awaiting_user','awaiting_execution','completed','failed','cancelled','stale')),
    CONSTRAINT ck_director_turn_step_count_nonnegative CHECK ((step_count >= 0))
);

-- next statement

CREATE TABLE public.director_wakeups (
    inbox_id uuid NOT NULL,
    project_id uuid NOT NULL,
    completed_at timestamp with time zone,
    attempt_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    dead_letter_at timestamp with time zone,
    last_error character varying(120),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_director_wakeup_attempts CHECK (((attempt_count >= 0) AND (attempt_count <= 5)))
);

-- next statement

CREATE TABLE public.edit_sessions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    name character varying(200) DEFAULT 'Edit'::character varying NOT NULL,
    status character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    timeline jsonb DEFAULT '{}'::jsonb NOT NULL,
    production_lineage jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    episode_id uuid,
    CONSTRAINT ck_edit_sessions_version_positive CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.encrypted_provider_credentials (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    workspace_id uuid NOT NULL,
    provider character varying(80) NOT NULL,
    ciphertext text NOT NULL,
    key_version character varying(80) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    revision_no integer DEFAULT 1 NOT NULL,
    supersedes_id uuid,
    CONSTRAINT ck_encrypted_provider_credential_not_self_superseding CHECK (((supersedes_id IS NULL) OR (supersedes_id <> id))),
    CONSTRAINT ck_encrypted_provider_credential_revision_positive CHECK ((revision_no > 0))
);

-- next statement

CREATE TABLE public.episodes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    episode_number integer NOT NULL,
    title character varying(160),
    synopsis text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    CONSTRAINT episodes_episode_number_check CHECK ((episode_number > 0))
);

-- next statement

CREATE TABLE public.event_log (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    event_id uuid NOT NULL,
    project_id uuid,
    aggregate_type character varying(80) NOT NULL,
    aggregate_id uuid NOT NULL,
    event_type character varying(120) NOT NULL,
    schema_version integer NOT NULL,
    actor_id uuid,
    payload jsonb NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT event_log_schema_version_check CHECK ((schema_version > 0))
);

-- next statement

CREATE TABLE public.experiment_branches (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    source_shot_id uuid,
    created_by uuid NOT NULL,
    idempotency_key character varying(160) NOT NULL,
    name character varying(160) NOT NULL,
    branch_type character varying(32) DEFAULT 'model_experiment'::character varying NOT NULL,
    status character varying(24) DEFAULT 'draft'::character varying NOT NULL,
    source_artifact_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    candidate_artifact_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    comparison jsonb DEFAULT '{}'::jsonb NOT NULL,
    adopted_shot_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    parameters jsonb DEFAULT '{}'::jsonb NOT NULL,
    selected_model character varying(200),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    decided_at timestamp with time zone
);

-- next statement

CREATE TABLE public.export_items (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    export_id uuid NOT NULL,
    ordinal integer NOT NULL,
    source_artifact_id uuid NOT NULL,
    role character varying(80) NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT export_items_ordinal_check CHECK ((ordinal > 0))
);

-- next statement

CREATE TABLE public.exports (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    episode_id uuid,
    format character varying(40) NOT NULL,
    status character varying(32) DEFAULT 'queued'::character varying NOT NULL,
    requested_by uuid NOT NULL,
    manifest jsonb DEFAULT '{}'::jsonb NOT NULL,
    result_artifact_id uuid,
    error_code character varying(80),
    error_summary text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    idempotency_key character varying(200),
    edit_session_id uuid,
    timeline_version integer,
    timeline_hash character(64),
    render_node_run_id uuid
);

-- next statement

CREATE TABLE public.graph_edges (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    graph_version_id uuid NOT NULL,
    upstream_node_id uuid NOT NULL,
    output_port character varying(80) NOT NULL,
    downstream_node_id uuid NOT NULL,
    input_port character varying(80) NOT NULL,
    "position" integer DEFAULT 0 NOT NULL,
    required boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT graph_edges_check CHECK ((upstream_node_id <> downstream_node_id)),
    CONSTRAINT graph_edges_position_check CHECK (("position" >= 0))
);

-- next statement

CREATE TABLE public.graph_nodes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    graph_version_id uuid NOT NULL,
    node_key character varying(120) NOT NULL,
    node_type public.node_type NOT NULL,
    display_name character varying(160) NOT NULL,
    input_schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    output_schema jsonb DEFAULT '{}'::jsonb NOT NULL,
    config jsonb DEFAULT '{}'::jsonb NOT NULL,
    cacheable boolean DEFAULT true NOT NULL,
    latest_successful_run_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.graph_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    graph_id uuid NOT NULL,
    version_number integer NOT NULL,
    status public.graph_status DEFAULT 'draft'::public.graph_status NOT NULL,
    definition_hash character(64) NOT NULL,
    definition jsonb DEFAULT '{}'::jsonb NOT NULL,
    published_at timestamp with time zone,
    published_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT graph_versions_version_number_check CHECK ((version_number > 0))
);

-- next statement

CREATE TABLE public.human_review_decisions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    review_node_run_id uuid NOT NULL,
    review_artifact_id uuid NOT NULL,
    review_kind character varying(32) NOT NULL,
    subject_fingerprint character varying(64) NOT NULL,
    shot_version_at_decision integer NOT NULL,
    decision character varying(16) NOT NULL,
    reason text NOT NULL,
    actor_id uuid NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character varying(64) NOT NULL,
    supersedes_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_human_review_decision_value CHECK (decision IN ('approved','rejected','demo_confirmed'))
);

-- next statement

CREATE TABLE public.instance_bootstrap_state (
    singleton_id integer NOT NULL,
    owner_user_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_instance_bootstrap_state_singleton CHECK ((singleton_id = 1))
);

-- next statement

CREATE SEQUENCE public.instance_bootstrap_state_singleton_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

-- next statement

ALTER SEQUENCE public.instance_bootstrap_state_singleton_id_seq OWNED BY public.instance_bootstrap_state.singleton_id;

-- next statement

CREATE TABLE public.key_rotation_audits (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    actor_label character varying(120) NOT NULL,
    primary_key_version character varying(80) NOT NULL,
    scanned_count integer NOT NULL,
    reencrypted_count integer NOT NULL,
    occurred_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.knowledge_entries (
    allow_ai boolean DEFAULT true NOT NULL,
    ai_permission_revision integer DEFAULT 1 NOT NULL,
    id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    kind character varying(24) NOT NULL,
    current_revision_id uuid,
    publication_status character varying(16) DEFAULT 'draft'::character varying NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    withdrawn_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_knowledge_entry_kind CHECK (kind IN ('summary','person','place','event','timeline','cultural_clue')),
    CONSTRAINT ck_knowledge_entry_status CHECK (publication_status IN ('draft','published','withdrawn')),
    CONSTRAINT ck_knowledge_entry_version CHECK ((version > 0)),
    CONSTRAINT ck_knowledge_entry_withdrawn CHECK ((((publication_status)::text = 'withdrawn'::text) = (withdrawn_at IS NOT NULL)))
);

-- next statement

CREATE TABLE public.knowledge_revisions (
    tags jsonb DEFAULT '[]'::jsonb NOT NULL,
    id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    entry_id uuid NOT NULL,
    number integer NOT NULL,
    title character varying(240) NOT NULL,
    body jsonb NOT NULL,
    content_hash character(64) NOT NULL,
    allowed_uses jsonb NOT NULL,
    public_source_notes jsonb NOT NULL,
    operation character varying(16) NOT NULL,
    publication_status character varying(16) NOT NULL,
    expected_entry_version integer NOT NULL,
    result_entry_version integer NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    search_text text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_knowledge_expected_version CHECK ((expected_entry_version > 0)),
    CONSTRAINT ck_knowledge_operation_status CHECK (((((operation)::text = 'save_draft'::text) AND ((publication_status)::text = 'draft'::text)) OR (((operation)::text = 'publish'::text) AND ((publication_status)::text = 'published'::text)) OR (((operation)::text = 'withdraw'::text) AND ((publication_status)::text = 'withdrawn'::text)))),
    CONSTRAINT ck_knowledge_result_increment CHECK ((result_entry_version = (expected_entry_version + 1))),
    CONSTRAINT ck_knowledge_result_version CHECK ((result_entry_version > 1)),
    CONSTRAINT ck_knowledge_revision_number CHECK ((number > 0)),
    CONSTRAINT ck_knowledge_revision_operation CHECK (operation IN ('save_draft','publish','withdraw')),
    CONSTRAINT ck_knowledge_revision_status CHECK (publication_status IN ('draft','published','withdrawn'))
);

-- next statement

CREATE TABLE public.knowledge_source_links (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    research_revision_id uuid NOT NULL,
    knowledge_revision_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.node_runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    graph_version_id uuid NOT NULL,
    graph_node_id uuid NOT NULL,
    parent_run_id uuid,
    attempt_no integer DEFAULT 1 NOT NULL,
    idempotency_key character varying(160) NOT NULL,
    input_hash character(64) NOT NULL,
    status public.node_run_status DEFAULT 'queued'::public.node_run_status NOT NULL,
    input_snapshot jsonb NOT NULL,
    output_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    error_code character varying(80),
    error_summary text,
    started_at timestamp with time zone,
    finished_at timestamp with time zone,
    cancellation_requested_at timestamp with time zone,
    provider_cost numeric(20,6) DEFAULT '0'::numeric NOT NULL,
    platform_cost numeric(20,6) DEFAULT '0'::numeric NOT NULL,
    avoided_cost_estimate numeric(20,6) DEFAULT '0'::numeric NOT NULL,
    result_artifact_id uuid,
    reused_from_run_id uuid,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    next_attempt_at timestamp with time zone,
    CONSTRAINT ck_node_runs_cached_reused CHECK ((((status)::text <> 'cached'::text) OR (reused_from_run_id IS NOT NULL))),
    CONSTRAINT ck_node_runs_cached_zero_cost CHECK ((((status)::text <> 'cached'::text) OR ((provider_cost = (0)::numeric) AND (platform_cost = (0)::numeric)))),
    CONSTRAINT ck_node_runs_completed_artifact CHECK ((((status)::text <> ALL (ARRAY['completed'::text, 'cached'::text, 'completed_after_cancel'::text])) OR (result_artifact_id IS NOT NULL))),
    CONSTRAINT node_runs_attempt_no_check CHECK ((attempt_no > 0)),
    CONSTRAINT node_runs_avoided_cost_estimate_check CHECK ((avoided_cost_estimate >= (0)::numeric)),
    CONSTRAINT node_runs_platform_cost_check CHECK ((platform_cost >= (0)::numeric)),
    CONSTRAINT node_runs_provider_cost_check CHECK ((provider_cost >= (0)::numeric))
);

-- next statement

CREATE TABLE public.outbox_dead_letters (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    outbox_event_id uuid NOT NULL,
    event_id uuid NOT NULL,
    project_id uuid,
    topic character varying(120) NOT NULL,
    payload jsonb NOT NULL,
    attempt_count integer NOT NULL,
    last_error_summary text NOT NULL,
    dead_lettered_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.outbox_events (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    event_id uuid NOT NULL,
    project_id uuid,
    topic character varying(120) NOT NULL,
    schema_version integer NOT NULL,
    payload jsonb NOT NULL,
    status public.outbox_status DEFAULT 'pending'::public.outbox_status NOT NULL,
    attempt_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    leased_until timestamp with time zone,
    locked_by character varying(120),
    published_at timestamp with time zone,
    last_error_summary text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT outbox_events_attempt_count_check CHECK ((attempt_count >= 0)),
    CONSTRAINT outbox_events_schema_version_check CHECK ((schema_version > 0))
);

-- next statement

CREATE TABLE public.production_command_authorizations (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    shot_id uuid,
    command_key character varying(200) NOT NULL,
    request_hash character varying(64) NOT NULL,
    body jsonb NOT NULL,
    profile_version integer NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    status character varying(16) NOT NULL,
    node_run_id uuid,
    asset_id uuid,
    explicit_director_delegation boolean DEFAULT false NOT NULL,
    CONSTRAINT ck_command_auth_profile_version CHECK ((profile_version > 0)),
    CONSTRAINT ck_command_auth_receipt CHECK (((((status)::text = 'accepted'::text) AND (node_run_id IS NOT NULL)) OR (((status)::text <> 'accepted'::text) AND (node_run_id IS NULL)))),
    CONSTRAINT ck_command_auth_status CHECK (status IN ('approved','accepted','revoked')),
    CONSTRAINT ck_command_auth_target CHECK ((((shot_id IS NOT NULL) AND (asset_id IS NULL)) OR ((shot_id IS NULL) AND (asset_id IS NOT NULL))))
);

-- next statement

CREATE TABLE public.production_graphs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    scope_type character varying(16) NOT NULL,
    scope_entity_id uuid NOT NULL,
    template_key character varying(80) NOT NULL,
    status public.graph_status DEFAULT 'draft'::public.graph_status NOT NULL,
    current_version_id uuid,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    CONSTRAINT production_graphs_scope_type_check CHECK (scope_type IN ('shot','episode','shot_experiment','project','asset')),
    CONSTRAINT production_graphs_version_check CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.production_model_profiles (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    project_id uuid,
    name character varying(120) NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    is_default boolean DEFAULT false NOT NULL,
    bindings json DEFAULT '{}'::json NOT NULL,
    created_by uuid NOT NULL,
    updated_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    media_config_version smallint DEFAULT '2'::smallint NOT NULL,
    image_model_binding_id uuid,
    video_model_binding_id uuid,
    voice_model_binding_id uuid,
    voice_options jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT ck_model_profile_media_config_version CHECK ((media_config_version = ANY (ARRAY[1, 2]))),
    CONSTRAINT ck_model_profile_workspace_media_empty CHECK (((project_id IS NOT NULL) OR ((image_model_binding_id IS NULL) AND (video_model_binding_id IS NULL) AND (voice_model_binding_id IS NULL) AND (voice_options = '{}'::jsonb))))
);

-- next statement

CREATE TABLE public.project_creative_profiles (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    start_type character varying(16) DEFAULT 'FREE'::character varying NOT NULL,
    created_from_template_key character varying(80),
    template_version character varying(40),
    template_contract_hash character varying(64),
    retired_director_autonomy character varying(16),
    selected_genre character varying(80),
    selected_style_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    selected_skill_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    selected_shot_language character varying(80),
    asset_slot_requirements jsonb DEFAULT '{}'::jsonb NOT NULL,
    strategy_snapshot jsonb DEFAULT '{}'::jsonb NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.project_egress_policy_heads (
    project_id uuid NOT NULL,
    current_revision_id uuid NOT NULL,
    revision integer NOT NULL,
    CONSTRAINT ck_egress_head_revision CHECK ((revision > 0))
);

-- next statement

CREATE TABLE public.project_egress_policy_revisions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    revision integer NOT NULL,
    origin_expected_revision integer NOT NULL,
    mode character varying(16) NOT NULL,
    policy_data jsonb NOT NULL,
    policy_hash character(64) NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_egress_policy_mode CHECK (mode IN ('current','local_only','allowlisted')),
    CONSTRAINT ck_egress_policy_origin CHECK ((origin_expected_revision >= 0)),
    CONSTRAINT ck_egress_policy_revision CHECK ((revision > 0))
);

-- next statement

CREATE TABLE public.project_file_revisions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    file_id uuid NOT NULL,
    number integer NOT NULL,
    filename character varying(260) NOT NULL,
    object_key character varying(500) NOT NULL,
    content_hash character(64) NOT NULL,
    byte_size integer NOT NULL,
    mime_type character varying(120) NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    status character varying(16) NOT NULL,
    error_code character varying(80),
    parser_version character varying(80),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    attempt integer DEFAULT 1 NOT NULL,
    current_extraction_id uuid,
    processor_profile_revision character varying(64),
    current_analysis_id uuid,
    CONSTRAINT ck_project_file_revision_attempt CHECK ((attempt > 0)),
    CONSTRAINT ck_project_file_revision_number CHECK ((number > 0)),
    CONSTRAINT ck_project_file_revision_profile CHECK (((processor_profile_revision IS NULL) OR (length((processor_profile_revision)::text) = 64))),
    CONSTRAINT ck_project_file_revision_size CHECK ((byte_size >= 0)),
    CONSTRAINT ck_project_file_revision_status CHECK (status IN ('pending','parsed','failed'))
);

-- next statement

CREATE TABLE public.project_files (
    allow_ai boolean DEFAULT true NOT NULL,
    ai_permission_revision integer DEFAULT 1 NOT NULL,
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    filename character varying(260) NOT NULL,
    content_version integer NOT NULL,
    version integer NOT NULL,
    detached_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_project_files_content_version CHECK ((content_version > 0)),
    CONSTRAINT ck_project_files_version CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.project_knowledge_references (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    knowledge_entry_id uuid NOT NULL,
    knowledge_revision_id uuid NOT NULL,
    allowed_use character varying(40) NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    detached_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_project_knowledge_reference_version CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.project_provider_bindings (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    purpose character varying(40) NOT NULL,
    model_binding_id uuid NOT NULL,
    updated_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    selection_strategy character varying(32) DEFAULT 'explicit_binding'::character varying NOT NULL
);

-- next statement

CREATE TABLE public.project_public_asset_links (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    publication_id uuid NOT NULL,
    source_asset_version_id uuid NOT NULL,
    local_label character varying(160) DEFAULT ''::character varying NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    detached_at timestamp with time zone,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_public_link_version CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.projects (
    allow_external_cloud boolean DEFAULT false NOT NULL,
    external_cloud_revision integer DEFAULT 1 NOT NULL,
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    workspace_id uuid NOT NULL,
    name character varying(160) NOT NULL,
    stage public.project_stage DEFAULT 'draft'::public.project_stage NOT NULL,
    aspect_ratio character varying(8) NOT NULL,
    target_platform character varying(40) DEFAULT 'general'::character varying NOT NULL,
    style_bible jsonb DEFAULT '{}'::jsonb NOT NULL,
    budget_limit numeric(20,6) NOT NULL,
    budget_currency character(3) DEFAULT 'USD'::bpchar NOT NULL,
    provider_dispatch_frozen boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    deleted_at timestamp with time zone,
    work_type character varying(32),
    creative_goal text DEFAULT ''::text NOT NULL,
    audience text DEFAULT ''::text NOT NULL,
    planned_duration_seconds numeric(12,3),
    planned_episode_count integer,
    CONSTRAINT ck_projects_aspect CHECK (aspect_ratio IN ('9:16','16:9')),
    CONSTRAINT ck_projects_audience_length CHECK ((length(audience) <= 2000)),
    CONSTRAINT ck_projects_budget CHECK ((budget_limit >= (0)::numeric)),
    CONSTRAINT ck_projects_creative_goal_length CHECK ((length(creative_goal) <= 16000)),
    CONSTRAINT ck_projects_episode_plan CHECK (((planned_episode_count IS NULL) OR ((planned_episode_count > 0) AND ((work_type IS NULL) OR (((work_type)::text = 'single_comic'::text) AND (planned_episode_count = 1)) OR (((work_type)::text = 'serial_comic'::text) AND (planned_episode_count >= 2)))))),
    CONSTRAINT ck_projects_planned_duration CHECK (((planned_duration_seconds IS NULL) OR ((planned_duration_seconds > (0)::numeric) AND (planned_duration_seconds < (1000000000)::numeric)))),
    CONSTRAINT ck_projects_version CHECK ((version > 0)),
    CONSTRAINT ck_projects_work_type CHECK (work_type IS NULL OR work_type IN ('animation_promo','single_comic','serial_comic'))
);

-- next statement

CREATE TABLE public.provider_availability_evidence (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    connection_revision_id uuid NOT NULL,
    credential_revision_id uuid,
    remote_model_id character varying(240) NOT NULL,
    verifier_kind character varying(60) NOT NULL,
    status character varying(32) NOT NULL,
    listed_model_ids_json json,
    error_code character varying(100),
    checked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_provider_availability_evidence_status CHECK (status IN ('visible','not_visible','auth_failed','forbidden','region_unavailable','temporary_error','not_supported'))
);

-- next statement

CREATE TABLE public.provider_capability_evidence (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    capability character varying(60) NOT NULL,
    model_id character varying(160),
    status character varying(40) NOT NULL,
    evidence_level character varying(40) NOT NULL,
    http_status integer,
    provider_request_id character varying(200),
    reference_artifact_id uuid,
    remote_query_kind character varying(20),
    request_fingerprint character varying(64) NOT NULL,
    provider_cost numeric(20,6),
    currency character varying(3) DEFAULT 'USD'::character varying NOT NULL,
    cost_status character varying(32) DEFAULT 'not_reported'::character varying NOT NULL,
    error_code character varying(100),
    tested_at timestamp with time zone DEFAULT now() NOT NULL,
    created_by uuid NOT NULL,
    model_binding_id uuid,
    capability_manifest_hash character varying(64),
    credential_revision integer,
    discovered_model_ids json DEFAULT '[]'::json NOT NULL,
    connection_revision_id uuid
);

-- next statement

CREATE TABLE public.provider_connection_revisions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    connection_id uuid NOT NULL,
    revision_no integer DEFAULT 1 NOT NULL,
    provider_type character varying(40) NOT NULL,
    protocol_profile character varying(80) NOT NULL,
    base_url character varying(240) NOT NULL,
    credential_revision_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    gateway_ref json,
    auth_mode character varying(20) DEFAULT 'bearer'::character varying NOT NULL,
    CONSTRAINT ck_provider_connection_revision_positive CHECK ((revision_no > 0)),
    CONSTRAINT ck_provider_connection_revisions_auth_mode CHECK (((((auth_mode)::text = 'bearer'::text) AND (credential_revision_id IS NOT NULL)) OR (((auth_mode)::text = 'none'::text) AND (credential_revision_id IS NULL) AND ((provider_type)::text = 'openai_compatible_media'::text))))
);

-- next statement

CREATE TABLE public.provider_connections (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    provider_type character varying(40) NOT NULL,
    display_name character varying(120) NOT NULL,
    base_url character varying(240) NOT NULL,
    protocol_profile character varying(80) NOT NULL,
    credential_id uuid,
    credential_revision integer DEFAULT 1 NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    verification_status character varying(40) DEFAULT 'unverified'::character varying NOT NULL,
    verified_at timestamp with time zone,
    created_by uuid NOT NULL,
    updated_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    gateway_ref json,
    auth_mode character varying(20) DEFAULT 'bearer'::character varying NOT NULL,
    CONSTRAINT ck_provider_connections_auth_mode CHECK (((((auth_mode)::text = 'bearer'::text) AND (credential_id IS NOT NULL)) OR (((auth_mode)::text = 'none'::text) AND (credential_id IS NULL) AND ((provider_type)::text = 'openai_compatible_media'::text))))
);

-- next statement

CREATE TABLE public.provider_destination_revisions (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    binding_ref character varying(200) NOT NULL,
    revision integer NOT NULL,
    origin_expected_revision integer DEFAULT 0 NOT NULL,
    upstream_origin text NOT NULL,
    processing_location character varying(16) NOT NULL,
    purposes jsonb NOT NULL,
    declaration_hash character(64) NOT NULL,
    configuration_hash character(64) NOT NULL,
    route_manifest jsonb NOT NULL,
    location_evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_destination_location CHECK (processing_location IN ('local','external','unknown')),
    CONSTRAINT ck_destination_origin_revision CHECK ((origin_expected_revision >= 0)),
    CONSTRAINT ck_destination_revision CHECK ((revision > 0))
);

-- next statement

CREATE TABLE public.provider_model_availability (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    connection_revision_id uuid NOT NULL,
    credential_revision_id uuid,
    remote_model_id character varying(240) NOT NULL,
    effective_status character varying(32) NOT NULL,
    positive_evidence_id uuid,
    latest_evidence_id uuid NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_provider_model_availability_status CHECK (effective_status IN ('visible','not_checked','not_visible','auth_failed','forbidden','region_unavailable','not_supported'))
);

-- next statement

CREATE TABLE public.provider_model_bindings (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    media_type character varying(20) NOT NULL,
    model_id character varying(160) NOT NULL,
    purpose character varying(40) NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    documented boolean DEFAULT true NOT NULL,
    contract_tested boolean DEFAULT true NOT NULL,
    account_verified boolean DEFAULT false NOT NULL,
    quality_gated boolean DEFAULT false NOT NULL,
    created_by uuid NOT NULL,
    updated_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    catalog_entry_id uuid,
    capability_manifest_hash character varying(64),
    remote_resource_kind character varying(20),
    remote_resource_id character varying(240),
    invoke_model_value character varying(160)
);

-- next statement

CREATE TABLE public.provider_model_catalog_entries (
    id uuid NOT NULL,
    provider_type character varying(40) NOT NULL,
    protocol_profile character varying(80) NOT NULL,
    model_id character varying(160) NOT NULL,
    model_revision character varying(120) NOT NULL,
    display_name character varying(160) NOT NULL,
    media_kind character varying(20) NOT NULL,
    lifecycle character varying(20) DEFAULT 'active'::character varying NOT NULL,
    catalog_source character varying(32) DEFAULT 'official_static'::character varying NOT NULL,
    capability_manifest_json json NOT NULL,
    option_schema_json json DEFAULT '{}'::json NOT NULL,
    pricing_snapshot_json json DEFAULT '{}'::json NOT NULL,
    documented_at date,
    contract_manifest_hash character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.provider_operations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    node_run_id uuid,
    attempt_no integer DEFAULT 1 NOT NULL,
    purpose public.provider_operation_purpose DEFAULT 'primary'::public.provider_operation_purpose NOT NULL,
    operation_kind character varying(80) NOT NULL,
    actual_provider character varying(64) NOT NULL,
    actual_model character varying(120) NOT NULL,
    provider_operation_id character varying(200),
    request_fingerprint character(64) NOT NULL,
    status public.provider_operation_status DEFAULT 'created'::public.provider_operation_status NOT NULL,
    request_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    response_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    token_usage jsonb DEFAULT '{}'::jsonb NOT NULL,
    submitted_at timestamp with time zone,
    completed_at timestamp with time zone,
    last_polled_at timestamp with time zone,
    cancel_requested_at timestamp with time zone,
    provider_cost numeric(20,6),
    currency character(3) DEFAULT 'USD'::bpchar NOT NULL,
    error_code character varying(100),
    error_summary text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    remote_secondary_id character varying(200),
    protocol_profile character varying(80),
    connection_id uuid,
    model_binding_id uuid,
    catalog_entry_id uuid,
    capability_manifest_hash character varying(64),
    selection_plan json,
    resume_token json,
    execution_path_version character varying(32),
    provider_connection_revision_id uuid,
    credential_revision_id uuid,
    CONSTRAINT provider_operations_attempt_no_check CHECK ((attempt_no > 0))
);

-- next statement

CREATE TABLE public.provider_quality_evidence (
    id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    model_binding_id uuid NOT NULL,
    node_run_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    evidence_kind character varying(40) NOT NULL,
    policy_id character varying(100) NOT NULL,
    score numeric(10,6),
    approved_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.public_asset_publication_items (
    id uuid NOT NULL,
    publication_id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    source_project_id uuid NOT NULL,
    source_asset_version_id uuid NOT NULL,
    source_reference_id uuid NOT NULL,
    artifact_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.public_asset_publications (
    id uuid NOT NULL,
    owner_user_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    source_project_id uuid NOT NULL,
    source_asset_id uuid NOT NULL,
    source_asset_version_id uuid NOT NULL,
    kind character varying(40) NOT NULL,
    safe_name character varying(160) NOT NULL,
    safe_description text DEFAULT ''::text NOT NULL,
    safe_metadata jsonb NOT NULL,
    publication_hash character(64) NOT NULL,
    status character varying(16) DEFAULT 'available'::character varying NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    withdrawn_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_public_asset_publication_revision CHECK ((revision > 0)),
    CONSTRAINT ck_public_asset_publication_status CHECK (status IN ('available','restricted','withdrawn')),
    CONSTRAINT ck_public_asset_publication_withdrawn CHECK ((((status)::text = 'withdrawn'::text) = (withdrawn_at IS NOT NULL)))
);

-- next statement

CREATE TABLE public.repair_requests (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    created_by uuid NOT NULL,
    option character varying(40) NOT NULL,
    plan_schema_version integer DEFAULT 1 NOT NULL,
    plan_hash character(64) NOT NULL,
    annotation_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    annotation_summary jsonb DEFAULT '{}'::jsonb NOT NULL,
    source_formal_artifact_id uuid,
    input_fingerprint character(64) NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    closed_reason character varying(120),
    closed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_repair_request_option CHECK (option IN ('rerun_video','regenerate_keyframe_then_video'))
);

-- next statement

CREATE TABLE public.repair_steps (
    id uuid NOT NULL,
    repair_request_id uuid NOT NULL,
    project_id uuid NOT NULL,
    ordinal integer NOT NULL,
    stage character varying(40) NOT NULL,
    plan_fingerprint character(64),
    command_key character varying(200),
    node_run_id uuid,
    confirmed_by uuid,
    confirmed_at timestamp with time zone,
    adopted_artifact_id uuid,
    review_decision_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.research_analyses (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    file_revision_id uuid NOT NULL,
    source_extraction_id uuid NOT NULL,
    coverage jsonb NOT NULL,
    category_outcomes jsonb NOT NULL,
    manifest_hash character(64) NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    completed_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.research_analysis_invocations (
    analysis_id uuid NOT NULL,
    project_id uuid NOT NULL,
    invocation_id uuid NOT NULL,
    ordinal integer NOT NULL,
    CONSTRAINT ck_research_analysis_invocation_ordinal CHECK ((ordinal >= 0))
);

-- next statement

CREATE TABLE public.research_analysis_results (
    analysis_id uuid NOT NULL,
    project_id uuid NOT NULL,
    research_revision_id uuid NOT NULL,
    category character varying(24) NOT NULL,
    ordinal integer NOT NULL,
    CONSTRAINT ck_research_analysis_result_category CHECK (category IN ('summary','person','place','event','timeline','cultural_clue')),
    CONSTRAINT ck_research_analysis_result_ordinal CHECK ((ordinal >= 0))
);

-- next statement

CREATE TABLE public.research_citations (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    research_revision_id uuid NOT NULL,
    source_fragment_id uuid NOT NULL,
    file_revision_id uuid NOT NULL,
    claim_key character varying(120) DEFAULT 'root'::character varying NOT NULL,
    locator_override jsonb,
    quoted_text text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_research_citation_claim_key CHECK (((claim_key)::text <> ''::text))
);

-- next statement

CREATE TABLE public.research_result_revisions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    result_id uuid NOT NULL,
    number integer NOT NULL,
    origin character varying(16) NOT NULL,
    body jsonb NOT NULL,
    content_hash character(64) NOT NULL,
    verification character varying(16) DEFAULT 'unverified'::character varying NOT NULL,
    base_revision_id uuid,
    restores_revision_id uuid,
    accepts_revision_id uuid,
    applied_result_version integer,
    origin_invocation_id uuid,
    output_item_key character varying(120),
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    search_text text DEFAULT ''::text NOT NULL,
    CONSTRAINT ck_research_revision_accepts_origin CHECK (((((origin)::text = 'accept'::text) AND (accepts_revision_id IS NOT NULL)) OR (((origin)::text <> 'accept'::text) AND (accepts_revision_id IS NULL)))),
    CONSTRAINT ck_research_revision_applied_version CHECK (((applied_result_version IS NULL) OR (applied_result_version > 1))),
    CONSTRAINT ck_research_revision_invocation_origin CHECK (((((origin)::text = 'model'::text) AND (origin_invocation_id IS NOT NULL) AND (output_item_key IS NOT NULL)) OR (((origin)::text <> 'model'::text) AND (origin_invocation_id IS NULL) AND (output_item_key IS NULL)))),
    CONSTRAINT ck_research_revision_number CHECK ((number > 0)),
    CONSTRAINT ck_research_revision_origin CHECK (origin IN ('user','model','restore','accept')),
    CONSTRAINT ck_research_revision_restores_origin CHECK (((((origin)::text = 'restore'::text) AND (restores_revision_id IS NOT NULL)) OR (((origin)::text <> 'restore'::text) AND (restores_revision_id IS NULL)))),
    CONSTRAINT ck_research_revision_verification CHECK (verification IN ('unverified','corroborated','user_asserted'))
);

-- next statement

CREATE TABLE public.research_results (
    allow_ai boolean DEFAULT true NOT NULL,
    ai_permission_revision integer DEFAULT 1 NOT NULL,
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    kind character varying(24) NOT NULL,
    current_revision_id uuid,
    version integer DEFAULT 1 NOT NULL,
    archived_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_research_result_kind CHECK (kind IN ('summary','person','place','event','timeline','cultural_clue')),
    CONSTRAINT ck_research_result_version CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.review_annotations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    artifact_id uuid,
    created_by uuid NOT NULL,
    time_start numeric(10,3),
    time_end numeric(10,3),
    note text NOT NULL,
    severity character varying(20) DEFAULT 'note'::character varying NOT NULL,
    status character varying(20) DEFAULT 'open'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_at timestamp with time zone,
    target_kind character varying(24) DEFAULT 'shot'::character varying NOT NULL,
    x numeric(8,6),
    y numeric(8,6),
    width numeric(8,6),
    height numeric(8,6),
    CONSTRAINT ck_review_annotation_end_nonnegative CHECK (((time_end IS NULL) OR (time_end >= (0)::numeric))),
    CONSTRAINT ck_review_annotation_height_normalized CHECK (((height IS NULL) OR ((height >= (0)::numeric) AND (height <= (1)::numeric)))),
    CONSTRAINT ck_review_annotation_range CHECK (((time_end IS NULL) OR (time_start IS NULL) OR (time_end >= time_start))),
    CONSTRAINT ck_review_annotation_region_x_bounds CHECK (((x IS NULL) OR (width IS NULL) OR ((x + width) <= (1)::numeric))),
    CONSTRAINT ck_review_annotation_region_y_bounds CHECK (((y IS NULL) OR (height IS NULL) OR ((y + height) <= (1)::numeric))),
    CONSTRAINT ck_review_annotation_start_nonnegative CHECK (((time_start IS NULL) OR (time_start >= (0)::numeric))),
    CONSTRAINT ck_review_annotation_target_kind CHECK (target_kind IN ('shot', 'video_time', 'image_point', 'image_region')),
    CONSTRAINT ck_review_annotation_width_normalized CHECK (((width IS NULL) OR ((width >= (0)::numeric) AND (width <= (1)::numeric)))),
    CONSTRAINT ck_review_annotation_x_normalized CHECK (((x IS NULL) OR ((x >= (0)::numeric) AND (x <= (1)::numeric)))),
    CONSTRAINT ck_review_annotation_y_normalized CHECK (((y IS NULL) OR ((y >= (0)::numeric) AND (y <= (1)::numeric))))
);

-- next statement

CREATE TABLE public.scene_merge_history (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    episode_id uuid NOT NULL,
    kept_scene_id uuid NOT NULL,
    absorbed_scene_id uuid NOT NULL,
    actor_id uuid NOT NULL,
    preview_fingerprint character(64) NOT NULL,
    before jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.scenes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    episode_id uuid NOT NULL,
    scene_number integer NOT NULL,
    location_name character varying(160) NOT NULL,
    time_of_day character varying(40) NOT NULL,
    synopsis text DEFAULT ''::text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    design_state json DEFAULT '{}'::json NOT NULL,
    CONSTRAINT scenes_scene_number_check CHECK ((scene_number > 0))
);

-- next statement

CREATE TABLE public.script_documents (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    filename character varying(260) NOT NULL,
    content_hash character varying(64) NOT NULL,
    raw_text text NOT NULL,
    format character varying(16) DEFAULT 'md'::character varying NOT NULL,
    imported_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL
);

-- next statement

CREATE TABLE public.shot_change_proposals (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    created_by uuid NOT NULL,
    idempotency_key character varying(160) NOT NULL,
    summary text NOT NULL,
    base_shot_version integer NOT NULL,
    replacement_payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    affected_node_keys jsonb DEFAULT '[]'::jsonb NOT NULL,
    reusable_artifact_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    status character varying(24) DEFAULT 'awaiting_confirmation'::character varying NOT NULL,
    confirmed_revision_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    confirmed_at timestamp with time zone,
    CONSTRAINT ck_shot_change_proposal_base_version_positive CHECK ((base_shot_version > 0))
);

-- next statement

CREATE TABLE public.shot_human_locks (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    locked boolean DEFAULT true NOT NULL,
    locked_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

-- next statement

CREATE TABLE public.shot_reference_bindings (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    shot_id uuid NOT NULL,
    experiment_branch_id uuid,
    stage character varying(16) DEFAULT 'both'::character varying NOT NULL,
    asset_id uuid,
    asset_version_id uuid,
    artifact_id uuid,
    resolution_mode character varying(24) DEFAULT 'current_formal'::character varying NOT NULL,
    purpose character varying(40) NOT NULL,
    label character varying(160) DEFAULT ''::character varying NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    public_asset_link_id uuid,
    publication_item_id uuid,
    CONSTRAINT ck_shot_reference_binding_current_formal CHECK ((((resolution_mode)::text <> 'current_formal'::text) OR (asset_id IS NOT NULL))),
    CONSTRAINT ck_shot_reference_binding_direct_artifact CHECK ((((resolution_mode)::text <> 'direct_artifact'::text) OR (artifact_id IS NOT NULL))),
    CONSTRAINT ck_shot_reference_binding_pinned_version CHECK ((((resolution_mode)::text <> 'pinned_version'::text) OR (asset_version_id IS NOT NULL))),
    CONSTRAINT ck_shot_reference_binding_public_pair CHECK (((public_asset_link_id IS NULL) = (publication_item_id IS NULL))),
    CONSTRAINT ck_shot_reference_binding_purpose CHECK (purpose IN ('identity', 'clothing', 'scene_layout', 'scene_lighting', 'style', 'action', 'pose', 'camera_language', 'audio_rhythm', 'first_frame', 'last_frame', 'generic_reference')),
    CONSTRAINT ck_shot_reference_binding_resolution_mode CHECK (resolution_mode IN ('current_formal', 'pinned_version', 'direct_artifact', 'public_link')),
    CONSTRAINT ck_shot_reference_binding_source CHECK (((public_asset_link_id IS NOT NULL) OR (asset_id IS NOT NULL) OR (asset_version_id IS NOT NULL) OR (artifact_id IS NOT NULL))),
    CONSTRAINT ck_shot_reference_binding_stage CHECK (stage IN ('image', 'video', 'both'))
);

-- next statement

CREATE TABLE public.shots (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    project_id uuid NOT NULL,
    scene_id uuid NOT NULL,
    shot_number integer NOT NULL,
    shot_type character varying(40) NOT NULL,
    camera_move character varying(80) DEFAULT 'static'::character varying NOT NULL,
    visual_description text NOT NULL,
    dialogue text DEFAULT ''::text NOT NULL,
    duration_seconds numeric(8,3) DEFAULT '3'::numeric NOT NULL,
    status character varying(20) DEFAULT 'draft'::character varying NOT NULL,
    sort_order integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    director_state json DEFAULT '{}'::json NOT NULL,
    image_prompt text DEFAULT ''::text NOT NULL,
    video_prompt text DEFAULT ''::text NOT NULL,
    formal_keyframe_artifact_id uuid,
    formal_video_artifact_id uuid,
    formal_composite_artifact_id uuid,
    CONSTRAINT shots_shot_number_check CHECK ((shot_number > 0))
);

-- next statement

CREATE TABLE public.source_extractions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    file_id uuid NOT NULL,
    file_revision_id uuid NOT NULL,
    attempt integer NOT NULL,
    parser_key character varying(80) NOT NULL,
    parser_version character varying(80) NOT NULL,
    content_hash character(64) NOT NULL,
    extraction_schema_version integer NOT NULL,
    coverage jsonb NOT NULL,
    processor_evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    completed_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_source_extraction_attempt CHECK ((attempt > 0)),
    CONSTRAINT ck_source_extraction_schema_version CHECK ((extraction_schema_version > 0))
);

-- next statement

CREATE TABLE public.source_fragments (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    extraction_id uuid NOT NULL,
    file_revision_id uuid NOT NULL,
    ordinal integer NOT NULL,
    locator_kind character varying(24) NOT NULL,
    locator jsonb NOT NULL,
    text_content text DEFAULT ''::text NOT NULL,
    content_hash character(64) NOT NULL,
    extraction_method character varying(24) NOT NULL,
    processor_ref character varying(80) NOT NULL,
    evidence_meta jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_source_fragment_extraction_method CHECK (extraction_method IN ('native_text','ocr','transcript','visual_input','metadata')),
    CONSTRAINT ck_source_fragment_locator_kind CHECK (locator_kind IN ('paragraph','page_region','image_region','time_range','table_cells')),
    CONSTRAINT ck_source_fragment_ordinal CHECK ((ordinal >= 0))
);

-- next statement

CREATE TABLE public.source_use_revisions (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    subject_id uuid NOT NULL,
    number integer NOT NULL,
    origin_expected_version integer NOT NULL,
    result_version integer NOT NULL,
    state character varying(16) NOT NULL,
    allowed_uses jsonb NOT NULL,
    statement text NOT NULL,
    evidence_note text DEFAULT ''::text NOT NULL,
    content_hash character(64) NOT NULL,
    request_key character varying(160) NOT NULL,
    request_hash character(64) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_source_use_origin_version CHECK ((origin_expected_version > 0)),
    CONSTRAINT ck_source_use_result_version CHECK ((result_version = (origin_expected_version + 1))),
    CONSTRAINT ck_source_use_revision_number CHECK ((number > 0)),
    CONSTRAINT ck_source_use_state CHECK (state IN ('unreviewed','declared','revoked'))
);

-- next statement

CREATE TABLE public.source_use_subjects (
    id uuid NOT NULL,
    project_id uuid NOT NULL,
    file_revision_id uuid,
    artifact_id uuid,
    current_revision_id uuid,
    version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_source_subject_one_source CHECK (((file_revision_id IS NULL) <> (artifact_id IS NULL))),
    CONSTRAINT ck_source_subject_version CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.user_project_preferences (
    user_id uuid NOT NULL,
    project_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    workspace_state json DEFAULT '{}'::json NOT NULL
);

-- next statement

CREATE TABLE public.users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    email character varying(320) NOT NULL,
    display_name character varying(120) NOT NULL,
    password_hash text NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    CONSTRAINT ck_users_version_positive CHECK ((version > 0))
);

-- next statement

CREATE TABLE public.workspaces (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    owner_user_id uuid NOT NULL,
    name character varying(120) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    version integer DEFAULT 1 NOT NULL,
    CONSTRAINT ck_workspaces_version_positive CHECK ((version > 0))
);

-- next statement

ALTER TABLE ONLY public.instance_bootstrap_state ALTER COLUMN singleton_id SET DEFAULT nextval('public.instance_bootstrap_state_singleton_id_seq'::regclass);

-- next statement

ALTER TABLE ONLY director_runtime_checkpoints.checkpoint_blobs
    ADD CONSTRAINT checkpoint_blobs_pkey PRIMARY KEY (thread_id, checkpoint_ns, channel, version);

-- next statement

ALTER TABLE ONLY director_runtime_checkpoints.checkpoint_migrations
    ADD CONSTRAINT checkpoint_migrations_pkey PRIMARY KEY (v);

-- next statement

ALTER TABLE ONLY director_runtime_checkpoints.checkpoint_writes
    ADD CONSTRAINT checkpoint_writes_pkey PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx);

-- next statement

ALTER TABLE ONLY director_runtime_checkpoints.checkpoints
    ADD CONSTRAINT checkpoints_pkey PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id);

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.artifact_source_uses
    ADD CONSTRAINT artifact_source_uses_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_object_key_key UNIQUE (object_key);

-- next statement

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.asset_tag_links
    ADD CONSTRAINT asset_tag_links_pkey PRIMARY KEY (asset_id, tag_id);

-- next statement

ALTER TABLE ONLY public.asset_tags
    ADD CONSTRAINT asset_tags_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT asset_version_references_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT asset_versions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT assets_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.canvas_revisions
    ADD CONSTRAINT canvas_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_board_states
    ADD CONSTRAINT director_board_states_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT director_business_flow_instances_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT director_business_flow_step_attempts_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_steps
    ADD CONSTRAINT director_business_flow_steps_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_inbox
    ADD CONSTRAINT director_inbox_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_invocations
    ADD CONSTRAINT director_invocations_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_master_run_control_receipts
    ADD CONSTRAINT director_master_run_control_receipts_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT director_master_run_plans_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT director_master_runs_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT director_messages_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_proposal_items
    ADD CONSTRAINT director_proposal_items_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_proposals
    ADD CONSTRAINT director_proposals_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_runtime_controls
    ADD CONSTRAINT director_runtime_controls_pkey PRIMARY KEY (runtime_execution_id);

-- next statement

ALTER TABLE ONLY public.director_runtime_signal_claims
    ADD CONSTRAINT director_runtime_signal_claims_pkey PRIMARY KEY (signal_id, runtime_execution_id);

-- next statement

ALTER TABLE ONLY public.director_runtime_wakeups
    ADD CONSTRAINT director_runtime_wakeups_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_threads
    ADD CONSTRAINT director_threads_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_tool_calls
    ADD CONSTRAINT director_tool_calls_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT director_turns_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.director_wakeups
    ADD CONSTRAINT director_wakeups_pkey PRIMARY KEY (inbox_id);

-- next statement

ALTER TABLE ONLY public.edit_sessions
    ADD CONSTRAINT edit_sessions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.encrypted_provider_credentials
    ADD CONSTRAINT encrypted_provider_credentials_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.episodes
    ADD CONSTRAINT episodes_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.event_log
    ADD CONSTRAINT event_log_event_id_key UNIQUE (event_id);

-- next statement

ALTER TABLE ONLY public.event_log
    ADD CONSTRAINT event_log_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.experiment_branches
    ADD CONSTRAINT experiment_branches_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.export_items
    ADD CONSTRAINT export_items_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT exports_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_graph_version_id_downstream_node_id_input_port__key UNIQUE (graph_version_id, downstream_node_id, input_port, "position");

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_graph_version_id_upstream_node_id_output_port_d_key UNIQUE (graph_version_id, upstream_node_id, output_port, downstream_node_id, input_port, "position");

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.graph_nodes
    ADD CONSTRAINT graph_nodes_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.graph_versions
    ADD CONSTRAINT graph_versions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.instance_bootstrap_state
    ADD CONSTRAINT instance_bootstrap_state_owner_user_id_key UNIQUE (owner_user_id);

-- next statement

ALTER TABLE ONLY public.instance_bootstrap_state
    ADD CONSTRAINT instance_bootstrap_state_pkey PRIMARY KEY (singleton_id);

-- next statement

ALTER TABLE ONLY public.key_rotation_audits
    ADD CONSTRAINT key_rotation_audits_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.knowledge_entries
    ADD CONSTRAINT knowledge_entries_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT knowledge_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT knowledge_source_links_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_graph_node_id_attempt_no_key UNIQUE (graph_node_id, attempt_no);

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.outbox_dead_letters
    ADD CONSTRAINT outbox_dead_letters_outbox_event_id_key UNIQUE (outbox_event_id);

-- next statement

ALTER TABLE ONLY public.outbox_dead_letters
    ADD CONSTRAINT outbox_dead_letters_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.outbox_events
    ADD CONSTRAINT outbox_events_event_id_key UNIQUE (event_id);

-- next statement

ALTER TABLE ONLY public.outbox_events
    ADD CONSTRAINT outbox_events_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.research_analysis_invocations
    ADD CONSTRAINT pk_research_analysis_invocation PRIMARY KEY (analysis_id, invocation_id);

-- next statement

ALTER TABLE ONLY public.research_analysis_results
    ADD CONSTRAINT pk_research_analysis_result PRIMARY KEY (analysis_id, research_revision_id);

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT production_command_authorizations_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.production_graphs
    ADD CONSTRAINT production_graphs_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT production_model_profiles_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_creative_profiles
    ADD CONSTRAINT project_creative_profiles_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_egress_policy_heads
    ADD CONSTRAINT project_egress_policy_heads_pkey PRIMARY KEY (project_id);

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT project_egress_policy_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT project_file_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_files
    ADD CONSTRAINT project_files_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_knowledge_references
    ADD CONSTRAINT project_knowledge_references_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT project_provider_bindings_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT project_public_asset_links_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_availability_evidence
    ADD CONSTRAINT provider_availability_evidence_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT provider_capability_evidence_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_connection_revisions
    ADD CONSTRAINT provider_connection_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_connections
    ADD CONSTRAINT provider_connections_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT provider_destination_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT provider_model_bindings_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_model_catalog_entries
    ADD CONSTRAINT provider_model_catalog_entries_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT provider_operations_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.public_asset_publication_items
    ADD CONSTRAINT public_asset_publication_items_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT public_asset_publications_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT repair_requests_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.research_analyses
    ADD CONSTRAINT research_analyses_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.research_citations
    ADD CONSTRAINT research_citations_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT research_result_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.research_results
    ADD CONSTRAINT research_results_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.review_annotations
    ADD CONSTRAINT review_annotations_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.scene_merge_history
    ADD CONSTRAINT scene_merge_history_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.scenes
    ADD CONSTRAINT scenes_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.script_documents
    ADD CONSTRAINT script_documents_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT shot_change_proposals_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.shot_human_locks
    ADD CONSTRAINT shot_human_locks_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT shots_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.source_extractions
    ADD CONSTRAINT source_extractions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.source_fragments
    ADD CONSTRAINT source_fragments_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT source_use_revisions_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.source_use_subjects
    ADD CONSTRAINT source_use_subjects_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT uq_artifact_reference_token_hash UNIQUE (token_hash);

-- next statement

ALTER TABLE ONLY public.artifact_source_uses
    ADD CONSTRAINT uq_artifact_source_use UNIQUE (artifact_id, source_subject_id, input_role);

-- next statement

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT uq_artifacts_project_hash_type UNIQUE (project_id, content_hash, artifact_type);

-- next statement

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT uq_asset_name UNIQUE (project_id, kind, name);

-- next statement

ALTER TABLE ONLY public.asset_tags
    ADD CONSTRAINT uq_asset_tag_project_name UNIQUE (project_id, normalized_name);

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT uq_asset_version_number UNIQUE (asset_id, version_number);

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT uq_asset_version_reference_artifact UNIQUE (asset_version_id, artifact_id);

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT uq_asset_version_reference_scope UNIQUE (id, asset_version_id, artifact_id, project_id);

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT uq_asset_version_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.canvas_revisions
    ADD CONSTRAINT uq_canvas_revision_number UNIQUE (shot_id, revision_number);

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT uq_command_auth_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT uq_destination_binding_origin UNIQUE (workspace_id, binding_ref, origin_expected_revision);

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT uq_destination_binding_revision UNIQUE (workspace_id, binding_ref, revision);

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT uq_destination_workspace_scope UNIQUE (id, workspace_id);

-- next statement

ALTER TABLE ONLY public.director_board_states
    ADD CONSTRAINT uq_director_board_shot UNIQUE (shot_id);

-- next statement

ALTER TABLE ONLY public.director_inbox
    ADD CONSTRAINT uq_director_inbox_event UNIQUE (consumer_id, event_id);

-- next statement

ALTER TABLE ONLY public.director_invocations
    ADD CONSTRAINT uq_director_invocation_key UNIQUE (turn_id, invocation_key);

-- next statement

ALTER TABLE ONLY public.director_invocations
    ADD CONSTRAINT uq_director_invocation_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT uq_director_message_turn_ordinal UNIQUE (turn_id, ordinal);

-- next statement

ALTER TABLE ONLY public.director_proposal_items
    ADD CONSTRAINT uq_director_proposal_item_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.director_runtime_controls
    ADD CONSTRAINT uq_director_runtime_control_execution_scope UNIQUE (runtime_execution_id, project_id);

-- next statement

ALTER TABLE ONLY public.director_runtime_controls
    ADD CONSTRAINT uq_director_runtime_control_turn UNIQUE (turn_id);

-- next statement

ALTER TABLE ONLY public.director_runtime_wakeups
    ADD CONSTRAINT uq_director_runtime_wakeup_dedupe UNIQUE (project_id, dedupe_key);

-- next statement

ALTER TABLE ONLY public.director_threads
    ADD CONSTRAINT uq_director_thread_project UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.director_threads
    ADD CONSTRAINT uq_director_thread_scope UNIQUE (project_id, scope_type, scope_entity_id);

-- next statement

ALTER TABLE ONLY public.director_tool_calls
    ADD CONSTRAINT uq_director_tool_call_id UNIQUE (turn_id, call_id);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_origin_identity UNIQUE (id, project_id, workspace_id, actor_id, thread_id, turn_kind);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_plan_scope UNIQUE (id, master_run_id, plan_revision, project_id);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_run_scope UNIQUE (id, master_run_id, project_id);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_runtime_execution UNIQUE (runtime_execution_id);

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT uq_director_turn_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.edit_sessions
    ADD CONSTRAINT uq_edit_sessions_id_project UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT uq_egress_policy_origin UNIQUE (project_id, origin_expected_revision);

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT uq_egress_policy_revision UNIQUE (project_id, revision);

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT uq_egress_policy_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.encrypted_provider_credentials
    ADD CONSTRAINT uq_encrypted_provider_credential_identity UNIQUE (id, workspace_id, provider);

-- next statement

ALTER TABLE ONLY public.encrypted_provider_credentials
    ADD CONSTRAINT uq_encrypted_provider_credential_revision UNIQUE (workspace_id, provider, revision_no);

-- next statement

ALTER TABLE ONLY public.episodes
    ADD CONSTRAINT uq_episode_num UNIQUE (project_id, episode_number);

-- next statement

ALTER TABLE ONLY public.experiment_branches
    ADD CONSTRAINT uq_experiment_branch_idempotency UNIQUE (project_id, idempotency_key);

-- next statement

ALTER TABLE ONLY public.export_items
    ADD CONSTRAINT uq_export_item_ordinal UNIQUE (export_id, ordinal);

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT uq_flow_attempt_command UNIQUE (project_id, command_key);

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT uq_flow_attempt_step_no UNIQUE (step_id, attempt_no);

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT uq_flow_attempt_turn_identity UNIQUE (id, supervisor_run_id, plan_revision, project_id, scope_type, scope_entity_id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT uq_flow_instance_plan_identity UNIQUE (id, supervisor_run_id, plan_id, plan_revision, project_id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT uq_flow_instance_run_plan_flow UNIQUE (supervisor_run_id, plan_id, flow_key);

-- next statement

ALTER TABLE ONLY public.director_business_flow_steps
    ADD CONSTRAINT uq_flow_step_attempt_identity UNIQUE (id, instance_id, supervisor_run_id, plan_id, plan_revision, project_id, scope_type, scope_entity_id);

-- next statement

ALTER TABLE ONLY public.director_business_flow_steps
    ADD CONSTRAINT uq_flow_step_instance_key UNIQUE (instance_id, step_key);

-- next statement

ALTER TABLE ONLY public.graph_nodes
    ADD CONSTRAINT uq_graph_nodes_version_key UNIQUE (graph_version_id, node_key);

-- next statement

ALTER TABLE ONLY public.graph_versions
    ADD CONSTRAINT uq_graph_versions_definition_hash UNIQUE (graph_id, definition_hash);

-- next statement

ALTER TABLE ONLY public.graph_versions
    ADD CONSTRAINT uq_graph_versions_graph_version UNIQUE (graph_id, version_number);

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT uq_human_review_decision_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.knowledge_entries
    ADD CONSTRAINT uq_knowledge_entry_owner UNIQUE (id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT uq_knowledge_revision_number UNIQUE (entry_id, number);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT uq_knowledge_revision_owner UNIQUE (id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT uq_knowledge_revision_request UNIQUE (owner_user_id, request_key);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT uq_knowledge_revision_result UNIQUE (entry_id, result_entry_version);

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT uq_knowledge_revision_scope UNIQUE (id, entry_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT uq_knowledge_source_link UNIQUE (knowledge_revision_id, research_revision_id);

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT uq_master_run_origin UNIQUE (project_id, origin_turn_id);

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT uq_master_run_owner UNIQUE (id, project_id, workspace_id, actor_id);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_decision UNIQUE (project_id, decision_ref);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_hash UNIQUE (master_run_id, plan_hash);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_revision UNIQUE (master_run_id, revision);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_revision_identity UNIQUE (id, revision, master_run_id, project_id);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_revision_scope UNIQUE (master_run_id, revision, project_id);

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT uq_master_run_plan_scope UNIQUE (id, master_run_id, project_id);

-- next statement

ALTER TABLE ONLY public.director_master_run_control_receipts
    ADD CONSTRAINT uq_master_run_receipt_key UNIQUE (master_run_id, expected_revision, operation);

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT uq_master_run_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT uq_model_profile_project UNIQUE (project_id);

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT uq_model_profile_workspace_name UNIQUE (workspace_id, name, project_id);

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT uq_node_run_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT uq_node_runs_idempotency UNIQUE (project_id, idempotency_key);

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT uq_production_authorized_command UNIQUE (project_id, command_key);

-- next statement

ALTER TABLE ONLY public.production_graphs
    ADD CONSTRAINT uq_production_graphs_scope UNIQUE (project_id, scope_type, scope_entity_id);

-- next statement

ALTER TABLE ONLY public.project_creative_profiles
    ADD CONSTRAINT uq_project_creative_profile_project UNIQUE (project_id);

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT uq_project_file_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT uq_project_file_revision_number UNIQUE (file_id, number);

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT uq_project_file_revision_scope UNIQUE (id, file_id, project_id);

-- next statement

ALTER TABLE ONLY public.project_files
    ADD CONSTRAINT uq_project_file_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.project_knowledge_references
    ADD CONSTRAINT uq_project_knowledge_reference UNIQUE (project_id, knowledge_revision_id, allowed_use);

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT uq_project_provider_binding UNIQUE (project_id, purpose);

-- next statement

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT uq_projects_id_workspace UNIQUE (id, workspace_id);

-- next statement

ALTER TABLE ONLY public.provider_model_catalog_entries
    ADD CONSTRAINT uq_provider_catalog_entry_revision UNIQUE (provider_type, protocol_profile, model_id, model_revision);

-- next statement

ALTER TABLE ONLY public.provider_connection_revisions
    ADD CONSTRAINT uq_provider_connection_revision_no UNIQUE (connection_id, revision_no);

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT uq_provider_model_availability_identity UNIQUE NULLS NOT DISTINCT (connection_revision_id, credential_revision_id, remote_model_id);

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT uq_provider_model_binding_revision UNIQUE (connection_id, media_type, model_id, purpose, catalog_entry_id);

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT uq_provider_model_binding_workspace UNIQUE (workspace_id, id);

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT uq_provider_quality_evidence_run UNIQUE (model_binding_id, node_run_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT uq_public_asset_publication_owner UNIQUE (id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT uq_public_asset_publication_scope UNIQUE (id, source_project_id, workspace_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT uq_public_asset_publication_version UNIQUE (source_asset_version_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT uq_public_asset_publication_version_owner UNIQUE (id, source_asset_version_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publication_items
    ADD CONSTRAINT uq_public_item_reference UNIQUE (publication_id, source_reference_id);

-- next statement

ALTER TABLE ONLY public.public_asset_publication_items
    ADD CONSTRAINT uq_public_item_scope UNIQUE (id, publication_id, artifact_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_base UNIQUE (id, project_id, publication_id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_owner_scope UNIQUE (id, project_id, publication_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_project_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_publication UNIQUE (project_id, publication_id);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT uq_public_link_version_scope UNIQUE (id, project_id, publication_id, source_asset_version_id);

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT uq_repair_request_key UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT uq_repair_step_ordinal UNIQUE (repair_request_id, ordinal);

-- next statement

ALTER TABLE ONLY public.research_analysis_invocations
    ADD CONSTRAINT uq_research_analysis_invocation_ordinal UNIQUE (analysis_id, ordinal);

-- next statement

ALTER TABLE ONLY public.research_analyses
    ADD CONSTRAINT uq_research_analysis_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.research_analysis_results
    ADD CONSTRAINT uq_research_analysis_result_ordinal UNIQUE (analysis_id, category, ordinal);

-- next statement

ALTER TABLE ONLY public.research_analyses
    ADD CONSTRAINT uq_research_analysis_revision_scope UNIQUE (id, file_revision_id, project_id);

-- next statement

ALTER TABLE ONLY public.research_analyses
    ADD CONSTRAINT uq_research_analysis_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.research_citations
    ADD CONSTRAINT uq_research_citation_claim UNIQUE (research_revision_id, claim_key, source_fragment_id);

-- next statement

ALTER TABLE ONLY public.research_results
    ADD CONSTRAINT uq_research_result_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_applied UNIQUE (result_id, applied_result_version);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_applied_scope UNIQUE (id, result_id, project_id, applied_result_version);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_number UNIQUE (result_id, number);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_project UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT uq_research_revision_scope UNIQUE (id, result_id, project_id);

-- next statement

ALTER TABLE ONLY public.scenes
    ADD CONSTRAINT uq_scene_num UNIQUE (episode_id, scene_number);

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT uq_shot_change_proposal_idempotency UNIQUE (project_id, idempotency_key);

-- next statement

ALTER TABLE ONLY public.shot_human_locks
    ADD CONSTRAINT uq_shot_lock UNIQUE (project_id, shot_id);

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT uq_shot_num UNIQUE (scene_id, shot_number);

-- next statement

ALTER TABLE ONLY public.source_extractions
    ADD CONSTRAINT uq_source_extraction_attempt UNIQUE (file_revision_id, attempt);

-- next statement

ALTER TABLE ONLY public.source_extractions
    ADD CONSTRAINT uq_source_extraction_scope UNIQUE (id, file_revision_id, project_id);

-- next statement

ALTER TABLE ONLY public.source_fragments
    ADD CONSTRAINT uq_source_fragment_ordinal UNIQUE (extraction_id, ordinal);

-- next statement

ALTER TABLE ONLY public.source_fragments
    ADD CONSTRAINT uq_source_fragment_scope UNIQUE (id, file_revision_id, project_id);

-- next statement

ALTER TABLE ONLY public.source_use_subjects
    ADD CONSTRAINT uq_source_subject_scope UNIQUE (id, project_id);

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT uq_source_use_origin UNIQUE (subject_id, origin_expected_version);

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT uq_source_use_request UNIQUE (project_id, request_key);

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT uq_source_use_revision UNIQUE (subject_id, number);

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT uq_source_use_revision_scope UNIQUE (id, subject_id, project_id);

-- next statement

ALTER TABLE ONLY public.users
    ADD CONSTRAINT uq_users_email UNIQUE (email);

-- next statement

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT uq_workspaces_id_owner UNIQUE (id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT uq_workspaces_owner_name UNIQUE (owner_user_id, name);

-- next statement

ALTER TABLE ONLY public.user_project_preferences
    ADD CONSTRAINT user_project_preferences_pkey PRIMARY KEY (user_id, project_id);

-- next statement

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

-- next statement

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT workspaces_pkey PRIMARY KEY (id);

-- next statement

CREATE INDEX checkpoint_blobs_thread_id_idx ON director_runtime_checkpoints.checkpoint_blobs USING btree (thread_id);

-- next statement

CREATE INDEX checkpoint_writes_thread_id_idx ON director_runtime_checkpoints.checkpoint_writes USING btree (thread_id);

-- next statement

CREATE INDEX checkpoints_thread_id_idx ON director_runtime_checkpoints.checkpoints USING btree (thread_id);

-- next statement

CREATE INDEX idx_artifacts_project_state ON public.artifacts USING btree (project_id, storage_state);

-- next statement

CREATE INDEX idx_asset_versions_project_asset ON public.asset_versions USING btree (project_id, asset_id, version_number);

-- next statement

CREATE INDEX idx_canvas_revisions_project_shot ON public.canvas_revisions USING btree (project_id, shot_id, revision_number);

-- next statement

CREATE INDEX idx_director_wakeups_due ON public.director_wakeups USING btree (next_attempt_at, inbox_id) WHERE ((completed_at IS NULL) AND (dead_letter_at IS NULL));

-- next statement

CREATE INDEX idx_event_log_project_occurred ON public.event_log USING btree (project_id, occurred_at);

-- next statement

CREATE INDEX idx_experiment_branches_project ON public.experiment_branches USING btree (project_id, created_at);

-- next statement

CREATE INDEX idx_graph_edges_downstream ON public.graph_edges USING btree (graph_version_id, downstream_node_id, input_port, "position");

-- next statement

CREATE INDEX idx_node_runs_cache_lookup ON public.node_runs USING btree (project_id, graph_node_id, input_hash, status, finished_at DESC);

-- next statement

CREATE INDEX idx_node_runs_queued_order ON public.node_runs USING btree (created_at, id) WHERE ((status = 'queued'::public.node_run_status) OR ((status = 'cancel_requested'::public.node_run_status) AND (started_at IS NULL)));

-- next statement

CREATE INDEX idx_node_runs_reused_from ON public.node_runs USING btree (reused_from_run_id) WHERE (reused_from_run_id IS NOT NULL);

-- next statement

CREATE INDEX idx_node_runs_shot_trace_index ON public.node_runs USING btree (project_id, ((input_snapshot ->> 'shot_id'::text)), created_at DESC, id DESC);

-- next statement

CREATE INDEX idx_outbox_events_node_run_enqueue ON public.outbox_events USING btree (project_id, ((payload ->> 'node_run_id'::text)), ((payload ->> 'dispatch_generation'::text))) WHERE ((topic)::text = 'node_run.enqueue'::text);

-- next statement

CREATE INDEX idx_outbox_events_unpublished ON public.outbox_events USING btree (status, next_attempt_at) WHERE (status <> 'published'::public.outbox_status);

-- next statement

CREATE INDEX idx_projects_workspace_stage ON public.projects USING btree (workspace_id, stage);

-- next statement

CREATE INDEX idx_repair_requests_project_shot ON public.repair_requests USING btree (project_id, shot_id, created_at);

-- next statement

CREATE INDEX idx_repair_steps_request ON public.repair_steps USING btree (repair_request_id, ordinal);

-- next statement

CREATE INDEX idx_review_annotations_project_shot ON public.review_annotations USING btree (project_id, shot_id, created_at);

-- next statement

CREATE INDEX idx_shot_change_proposals_project_shot ON public.shot_change_proposals USING btree (project_id, shot_id, created_at);

-- next statement

CREATE INDEX idx_shots_project_scene ON public.shots USING btree (project_id, scene_id, shot_number);

-- next statement

CREATE INDEX ix_artifact_source_use_project ON public.artifact_source_uses USING btree (project_id, artifact_id);

-- next statement

CREATE INDEX ix_asset_version_references_version ON public.asset_version_references USING btree (asset_version_id);

-- next statement

CREATE INDEX ix_assets_current_version_id ON public.assets USING btree (current_version_id);

-- next statement

CREATE INDEX ix_command_auth_asset ON public.production_command_authorizations USING btree (asset_id);

-- next statement

CREATE INDEX ix_destination_binding ON public.provider_destination_revisions USING btree (workspace_id, binding_ref, revision);

-- next statement

CREATE INDEX ix_director_messages_thread ON public.director_messages USING btree (thread_id);

-- next statement

CREATE INDEX ix_director_proposal_items_proposal ON public.director_proposal_items USING btree (proposal_id);

-- next statement

CREATE INDEX ix_director_proposals_scope ON public.director_proposals USING btree (scope_type, scope_entity_id);

-- next statement

CREATE INDEX ix_director_runtime_wakeups_pending ON public.director_runtime_wakeups USING btree (next_attempt_at, id) WHERE ((completed_at IS NULL) AND (dead_letter_at IS NULL));

-- next statement

CREATE INDEX ix_director_tool_calls_turn_step ON public.director_tool_calls USING btree (turn_id, step);

-- next statement

CREATE INDEX ix_director_turns_origin ON public.director_turns USING btree (origin_agent_turn_id);

-- next statement

CREATE INDEX ix_director_turns_scope ON public.director_turns USING btree (project_id, scope_type, scope_entity_id);

-- next statement

CREATE INDEX ix_director_turns_status ON public.director_turns USING btree (project_id, status, updated_at);

-- next statement

CREATE INDEX ix_director_turns_thread ON public.director_turns USING btree (thread_id, created_at);

-- next statement

CREATE INDEX ix_edit_sessions_project_episode ON public.edit_sessions USING btree (project_id, episode_id, id);

-- next statement

CREATE INDEX ix_egress_policy_project ON public.project_egress_policy_revisions USING btree (project_id, revision);

-- next statement

CREATE INDEX ix_encrypted_provider_credential_supersedes_id ON public.encrypted_provider_credentials USING btree (supersedes_id);

-- next statement

CREATE INDEX ix_exports_project_episode_created ON public.exports USING btree (project_id, episode_id, created_at, id);

-- next statement

CREATE INDEX ix_exports_render_node_run ON public.exports USING btree (render_node_run_id);

-- next statement

CREATE INDEX ix_exports_session_timeline ON public.exports USING btree (edit_session_id, timeline_version);

-- next statement

CREATE INDEX ix_flow_attempts_project_status ON public.director_business_flow_step_attempts USING btree (project_id, status, updated_at, id);

-- next statement

CREATE INDEX ix_flow_instances_active ON public.director_business_flow_instances USING btree (updated_at, id) WHERE status NOT IN ('succeeded','failed','cancelled');

-- next statement

CREATE INDEX ix_flow_instances_run_status ON public.director_business_flow_instances USING btree (project_id, supervisor_run_id, status);

-- next statement

CREATE INDEX ix_flow_steps_instance_status ON public.director_business_flow_steps USING btree (instance_id, status, step_key);

-- next statement

CREATE INDEX ix_human_review_decisions_lookup ON public.human_review_decisions USING btree (project_id, shot_id, artifact_id, review_kind);

-- next statement

CREATE INDEX ix_knowledge_entry_owner ON public.knowledge_entries USING btree (owner_user_id, publication_status, kind, id);

-- next statement

CREATE INDEX ix_knowledge_revision_entry ON public.knowledge_revisions USING btree (owner_user_id, entry_id, number);

-- next statement

CREATE INDEX ix_knowledge_revision_search ON public.knowledge_revisions USING gin (search_text public.gin_trgm_ops);

-- next statement

CREATE INDEX ix_master_run_plan_run ON public.director_master_run_plans USING btree (project_id, master_run_id, created_at, id);

-- next statement

CREATE INDEX ix_master_run_receipt_run ON public.director_master_run_control_receipts USING btree (project_id, master_run_id, created_at, id);

-- next statement

CREATE INDEX ix_master_run_status ON public.director_master_runs USING btree (project_id, status, updated_at, id);

-- next statement

CREATE INDEX ix_master_run_thread ON public.director_master_runs USING btree (source_thread_id, created_at, id);

-- next statement

CREATE INDEX ix_model_profile_image_model_binding_id ON public.production_model_profiles USING btree (image_model_binding_id) WHERE (image_model_binding_id IS NOT NULL);

-- next statement

CREATE INDEX ix_model_profile_video_model_binding_id ON public.production_model_profiles USING btree (video_model_binding_id) WHERE (video_model_binding_id IS NOT NULL);

-- next statement

CREATE INDEX ix_model_profile_voice_model_binding_id ON public.production_model_profiles USING btree (voice_model_binding_id) WHERE (voice_model_binding_id IS NOT NULL);

-- next statement

CREATE INDEX ix_production_model_profiles_workspace_id ON public.production_model_profiles USING btree (workspace_id);

-- next statement

CREATE INDEX ix_project_file_revision_hash ON public.project_file_revisions USING btree (project_id, content_hash);

-- next statement

CREATE INDEX ix_project_file_revision_pending ON public.project_file_revisions USING btree (id) WHERE ((status)::text = 'pending'::text);

-- next statement

CREATE INDEX ix_project_files_project ON public.project_files USING btree (project_id, created_at);

-- next statement

CREATE INDEX ix_project_knowledge_reference_project ON public.project_knowledge_references USING btree (project_id, detached_at, id);

-- next statement

CREATE INDEX ix_provider_capability_evidence_model_binding_id ON public.provider_capability_evidence USING btree (model_binding_id);

-- next statement

CREATE INDEX ix_provider_connection_revisions_connection_id ON public.provider_connection_revisions USING btree (connection_id);

-- next statement

CREATE INDEX ix_provider_model_bindings_catalog_entry_id ON public.provider_model_bindings USING btree (catalog_entry_id);

-- next statement

CREATE INDEX ix_provider_operations_catalog_entry_id ON public.provider_operations USING btree (catalog_entry_id);

-- next statement

CREATE INDEX ix_provider_operations_connection_id ON public.provider_operations USING btree (connection_id);

-- next statement

CREATE INDEX ix_provider_operations_connection_revision_id ON public.provider_operations USING btree (provider_connection_revision_id);

-- next statement

CREATE INDEX ix_provider_operations_credential_revision_id ON public.provider_operations USING btree (credential_revision_id);

-- next statement

CREATE INDEX ix_provider_operations_model_binding_id ON public.provider_operations USING btree (model_binding_id);

-- next statement

CREATE INDEX ix_public_asset_publication_owner ON public.public_asset_publications USING btree (owner_user_id, status, kind, id);

-- next statement

CREATE INDEX ix_public_link_project ON public.project_public_asset_links USING btree (project_id, detached_at, id);

-- next statement

CREATE INDEX ix_research_analysis_revision ON public.research_analyses USING btree (project_id, file_revision_id, completed_at, id);

-- next statement

CREATE INDEX ix_research_citation_fragment ON public.research_citations USING btree (project_id, file_revision_id, research_revision_id);

-- next statement

CREATE INDEX ix_research_result_project ON public.research_results USING btree (project_id, kind, archived_at, id);

-- next statement

CREATE INDEX ix_research_revision_result ON public.research_result_revisions USING btree (project_id, result_id, number);

-- next statement

CREATE INDEX ix_research_revision_search ON public.research_result_revisions USING gin (search_text public.gin_trgm_ops);

-- next statement

CREATE INDEX ix_scene_merge_history_episode ON public.scene_merge_history USING btree (project_id, episode_id, created_at);

-- next statement

CREATE INDEX ix_shot_reference_bindings_shot ON public.shot_reference_bindings USING btree (shot_id);

-- next statement

CREATE INDEX ix_shots_formal_composite_artifact_id ON public.shots USING btree (formal_composite_artifact_id);

-- next statement

CREATE INDEX ix_shots_formal_keyframe_artifact_id ON public.shots USING btree (formal_keyframe_artifact_id);

-- next statement

CREATE INDEX ix_shots_formal_video_artifact_id ON public.shots USING btree (formal_video_artifact_id);

-- next statement

CREATE INDEX ix_source_extraction_revision ON public.source_extractions USING btree (project_id, file_revision_id, created_at, id);

-- next statement

CREATE INDEX ix_source_fragment_revision ON public.source_fragments USING btree (project_id, file_revision_id, ordinal);

-- next statement

CREATE INDEX ix_source_subject_project ON public.source_use_subjects USING btree (project_id, created_at, id);

-- next statement

CREATE INDEX ix_source_use_revision_subject ON public.source_use_revisions USING btree (project_id, subject_id, number);

-- next statement

CREATE UNIQUE INDEX uq_asset_version_adoption_key ON public.asset_versions USING btree (project_id, adoption_request_key) WHERE (adoption_request_key IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_asset_version_creation_key ON public.asset_versions USING btree (project_id, creation_request_key) WHERE (creation_request_key IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_assets_project_creation_request ON public.assets USING btree (project_id, creation_request_key) WHERE (creation_request_key IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_exports_project_format_idempotency ON public.exports USING btree (project_id, format, idempotency_key) WHERE (idempotency_key IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_flow_attempt_active_step ON public.director_business_flow_step_attempts USING btree (step_id) WHERE status IN ('pending','running','waiting_user','waiting_execution','unknown_submission') OR unresolved_external;

-- next statement

CREATE UNIQUE INDEX uq_model_profile_workspace_default ON public.production_model_profiles USING btree (workspace_id) WHERE (is_default AND (project_id IS NULL));

-- next statement

CREATE UNIQUE INDEX uq_model_profile_workspace_name_null_project ON public.production_model_profiles USING btree (workspace_id, name) WHERE (project_id IS NULL);

-- next statement

CREATE UNIQUE INDEX uq_project_file_acceptance_attempt ON public.event_log USING btree (project_id, aggregate_id, ((payload ->> 'accepted_attempt'::text))) WHERE (((event_type)::text = 'project_file.extraction_requested'::text) AND (schema_version = 2));

-- next statement

CREATE UNIQUE INDEX uq_project_file_acceptance_key ON public.event_log USING btree (project_id, aggregate_id, ((payload ->> 'request_key'::text))) WHERE (((event_type)::text = 'project_file.extraction_requested'::text) AND (schema_version = 2));

-- next statement

CREATE UNIQUE INDEX uq_projects_workspace_name ON public.projects USING btree (workspace_id, name) WHERE (deleted_at IS NULL);

-- next statement

CREATE UNIQUE INDEX uq_provider_operations_node_run ON public.provider_operations USING btree (node_run_id) WHERE (node_run_id IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_provider_operations_remote ON public.provider_operations USING btree (actual_provider, provider_operation_id) WHERE (provider_operation_id IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_research_revision_invocation_item ON public.research_result_revisions USING btree (origin_invocation_id, output_item_key) WHERE (origin_invocation_id IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_source_subject_artifact ON public.source_use_subjects USING btree (artifact_id) WHERE (artifact_id IS NOT NULL);

-- next statement

CREATE UNIQUE INDEX uq_source_subject_file ON public.source_use_subjects USING btree (file_revision_id) WHERE (file_revision_id IS NOT NULL);

-- next statement

CREATE TRIGGER knowledge_entry_guard BEFORE UPDATE ON public.knowledge_entries FOR EACH ROW EXECUTE FUNCTION app.knowledge_entry_guard();

-- next statement

CREATE TRIGGER knowledge_revision_search_text BEFORE INSERT ON public.knowledge_revisions FOR EACH ROW EXECUTE FUNCTION app.knowledge_revision_search_text();

-- next statement

CREATE TRIGGER provider_availability_evidence_immutable BEFORE DELETE OR UPDATE ON public.provider_availability_evidence FOR EACH ROW EXECUTE FUNCTION app.reject_model_history_mutation();

-- next statement

CREATE TRIGGER research_result_current_guard BEFORE UPDATE ON public.research_results FOR EACH ROW EXECUTE FUNCTION app.research_result_current_guard();

-- next statement

CREATE TRIGGER research_revision_search_text BEFORE INSERT ON public.research_result_revisions FOR EACH ROW EXECUTE FUNCTION app.research_revision_search_text();

-- next statement

CREATE TRIGGER trg_provider_operation_reject_cached BEFORE INSERT OR UPDATE OF node_run_id ON public.provider_operations FOR EACH ROW EXECUTE FUNCTION app.reject_provider_operation_for_cached_run();

-- next statement

CREATE CONSTRAINT TRIGGER validate_cross_context_provenance AFTER INSERT ON public.artifact_source_uses DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((((new.source_access_kind)::text <> 'private'::text) AND ((new.input_role)::text ~~ 'context:%'::text))) EXECUTE FUNCTION app.validate_cross_context_provenance();

-- next statement

CREATE TRIGGER validate_public_render_provenance BEFORE INSERT ON public.artifact_source_uses FOR EACH ROW WHEN ((((new.source_access_kind)::text = 'private'::text) OR ((new.input_role)::text !~~ 'context:%'::text))) EXECUTE FUNCTION app.validate_public_render_provenance();

-- next statement

CREATE TRIGGER workbench_terminal_notice AFTER UPDATE OF status ON public.node_runs FOR EACH ROW EXECUTE FUNCTION app.emit_workbench_terminal_notice();

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_created_by_run_id_fkey FOREIGN KEY (created_by_run_id) REFERENCES public.node_runs(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_created_by_user_id_fkey FOREIGN KEY (created_by_user_id) REFERENCES public.users(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT artifact_reference_tokens_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.asset_tag_links
    ADD CONSTRAINT asset_tag_links_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.asset_tag_links
    ADD CONSTRAINT asset_tag_links_tag_id_fkey FOREIGN KEY (tag_id) REFERENCES public.asset_tags(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.asset_tags
    ADD CONSTRAINT asset_tags_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT asset_version_references_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT asset_version_references_asset_version_id_fkey FOREIGN KEY (asset_version_id) REFERENCES public.asset_versions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.asset_version_references
    ADD CONSTRAINT asset_version_references_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT asset_versions_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT asset_versions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT asset_versions_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT assets_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.canvas_revisions
    ADD CONSTRAINT canvas_revisions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.canvas_revisions
    ADD CONSTRAINT canvas_revisions_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.canvas_revisions
    ADD CONSTRAINT canvas_revisions_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_board_states
    ADD CONSTRAINT director_board_states_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_board_states
    ADD CONSTRAINT director_board_states_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_board_states
    ADD CONSTRAINT director_board_states_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT director_business_flow_instances_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT director_business_flow_step_attempts_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_business_flow_steps
    ADD CONSTRAINT director_business_flow_steps_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_inbox
    ADD CONSTRAINT director_inbox_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.event_log(event_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_inbox
    ADD CONSTRAINT director_inbox_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_master_run_control_receipts
    ADD CONSTRAINT director_master_run_control_receipts_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT director_master_run_plans_created_by_actor_id_fkey FOREIGN KEY (created_by_actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT director_master_runs_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT director_messages_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT director_messages_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT director_messages_thread_id_fkey FOREIGN KEY (thread_id) REFERENCES public.director_threads(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_proposal_items
    ADD CONSTRAINT director_proposal_items_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_proposal_items
    ADD CONSTRAINT director_proposal_items_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.director_proposals(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_proposals
    ADD CONSTRAINT director_proposals_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_proposals
    ADD CONSTRAINT director_proposals_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_proposals
    ADD CONSTRAINT director_proposals_thread_id_fkey FOREIGN KEY (thread_id) REFERENCES public.director_threads(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_threads
    ADD CONSTRAINT director_threads_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_threads
    ADD CONSTRAINT director_threads_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT director_turns_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT director_turns_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT director_turns_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.director_proposals(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT director_turns_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_wakeups
    ADD CONSTRAINT director_wakeups_inbox_id_fkey FOREIGN KEY (inbox_id) REFERENCES public.director_inbox(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_wakeups
    ADD CONSTRAINT director_wakeups_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.edit_sessions
    ADD CONSTRAINT edit_sessions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.edit_sessions
    ADD CONSTRAINT edit_sessions_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.encrypted_provider_credentials
    ADD CONSTRAINT encrypted_provider_credentials_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.episodes
    ADD CONSTRAINT episodes_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.event_log
    ADD CONSTRAINT event_log_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.event_log
    ADD CONSTRAINT event_log_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.experiment_branches
    ADD CONSTRAINT experiment_branches_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.experiment_branches
    ADD CONSTRAINT experiment_branches_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.experiment_branches
    ADD CONSTRAINT experiment_branches_source_shot_id_fkey FOREIGN KEY (source_shot_id) REFERENCES public.shots(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.export_items
    ADD CONSTRAINT export_items_export_id_fkey FOREIGN KEY (export_id) REFERENCES public.exports(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.export_items
    ADD CONSTRAINT export_items_source_artifact_id_fkey FOREIGN KEY (source_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT exports_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT exports_requested_by_fkey FOREIGN KEY (requested_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT exports_result_artifact_id_fkey FOREIGN KEY (result_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT fk_artifact_reference_token_item FOREIGN KEY (publication_item_id, publication_id, artifact_id, owner_user_id) REFERENCES public.public_asset_publication_items(id, publication_id, artifact_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT fk_artifact_reference_token_link FOREIGN KEY (public_asset_link_id, project_id) REFERENCES public.project_public_asset_links(id, project_id);

-- next statement

ALTER TABLE ONLY public.artifact_reference_tokens
    ADD CONSTRAINT fk_artifact_reference_token_publication FOREIGN KEY (publication_id, project_id, workspace_id, owner_user_id) REFERENCES public.public_asset_publications(id, source_project_id, workspace_id, owner_user_id);

-- next statement

ALTER TABLE ONLY public.artifact_source_uses
    ADD CONSTRAINT fk_artifact_source_use_revision FOREIGN KEY (source_revision_id, source_subject_id, source_project_id) REFERENCES public.source_use_revisions(id, subject_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_artifacts_produced_by_run FOREIGN KEY (produced_by_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.asset_versions
    ADD CONSTRAINT fk_asset_version_public_base FOREIGN KEY (base_public_asset_link_id, project_id, base_publication_id) REFERENCES public.project_public_asset_links(id, project_id, publication_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.assets
    ADD CONSTRAINT fk_assets_current_version FOREIGN KEY (current_version_id) REFERENCES public.asset_versions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT fk_command_auth_asset FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_invocations
    ADD CONSTRAINT fk_director_invocation_turn_scope FOREIGN KEY (turn_id, project_id) REFERENCES public.director_turns(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_messages
    ADD CONSTRAINT fk_director_message_turn_scope FOREIGN KEY (turn_id, project_id) REFERENCES public.director_turns(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_runtime_controls
    ADD CONSTRAINT fk_director_runtime_control_turn_scope FOREIGN KEY (turn_id, project_id) REFERENCES public.director_turns(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_runtime_signal_claims
    ADD CONSTRAINT fk_director_runtime_signal_execution_scope FOREIGN KEY (runtime_execution_id, project_id) REFERENCES public.director_runtime_controls(runtime_execution_id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_runtime_wakeups
    ADD CONSTRAINT fk_director_runtime_wakeup_execution_scope FOREIGN KEY (runtime_execution_id, project_id) REFERENCES public.director_runtime_controls(runtime_execution_id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_tool_calls
    ADD CONSTRAINT fk_director_tool_call_turn_scope FOREIGN KEY (turn_id, project_id) REFERENCES public.director_turns(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT fk_director_turn_flow_attempt FOREIGN KEY (business_flow_step_attempt_id, master_run_id, plan_revision, project_id, scope_type, scope_entity_id) REFERENCES public.director_business_flow_step_attempts(id, supervisor_run_id, plan_revision, project_id, scope_type, scope_entity_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT fk_director_turn_master_plan FOREIGN KEY (master_run_id, plan_revision, project_id) REFERENCES public.director_master_run_plans(master_run_id, revision, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT fk_director_turn_master_run FOREIGN KEY (master_run_id, project_id) REFERENCES public.director_master_runs(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT fk_director_turn_origin_scope FOREIGN KEY (origin_agent_turn_id, project_id) REFERENCES public.director_turns(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.director_turns
    ADD CONSTRAINT fk_director_turn_thread_scope FOREIGN KEY (thread_id, project_id) REFERENCES public.director_threads(id, project_id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.edit_sessions
    ADD CONSTRAINT fk_edit_sessions_episode FOREIGN KEY (episode_id) REFERENCES public.episodes(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_egress_policy_heads
    ADD CONSTRAINT fk_egress_head_revision FOREIGN KEY (current_revision_id, project_id) REFERENCES public.project_egress_policy_revisions(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.encrypted_provider_credentials
    ADD CONSTRAINT fk_encrypted_provider_credential_supersedes_identity FOREIGN KEY (supersedes_id, workspace_id, provider) REFERENCES public.encrypted_provider_credentials(id, workspace_id, provider) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT fk_exports_edit_session FOREIGN KEY (edit_session_id, project_id) REFERENCES public.edit_sessions(id, project_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT fk_exports_episode FOREIGN KEY (episode_id) REFERENCES public.episodes(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.exports
    ADD CONSTRAINT fk_exports_render_node_run FOREIGN KEY (render_node_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT fk_flow_attempt_authorization FOREIGN KEY (authorization_ref, project_id) REFERENCES public.production_command_authorizations(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT fk_flow_attempt_node_run FOREIGN KEY (node_run_id, project_id) REFERENCES public.node_runs(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_step_attempts
    ADD CONSTRAINT fk_flow_attempt_step FOREIGN KEY (step_id, instance_id, supervisor_run_id, plan_id, plan_revision, project_id, scope_type, scope_entity_id) REFERENCES public.director_business_flow_steps(id, instance_id, supervisor_run_id, plan_id, plan_revision, project_id, scope_type, scope_entity_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT fk_flow_instance_plan FOREIGN KEY (plan_id, plan_revision, supervisor_run_id, project_id) REFERENCES public.director_master_run_plans(id, revision, master_run_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT fk_flow_instance_run FOREIGN KEY (supervisor_run_id, project_id) REFERENCES public.director_master_runs(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_instances
    ADD CONSTRAINT fk_flow_instance_turn FOREIGN KEY (created_by_turn_id, supervisor_run_id, plan_revision, project_id) REFERENCES public.director_turns(id, master_run_id, plan_revision, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_business_flow_steps
    ADD CONSTRAINT fk_flow_step_instance FOREIGN KEY (instance_id, supervisor_run_id, plan_id, plan_revision, project_id) REFERENCES public.director_business_flow_instances(id, supervisor_run_id, plan_id, plan_revision, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.graph_nodes
    ADD CONSTRAINT fk_graph_nodes_latest_successful_run FOREIGN KEY (latest_successful_run_id) REFERENCES public.node_runs(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.knowledge_entries
    ADD CONSTRAINT fk_knowledge_entry_current_revision FOREIGN KEY (current_revision_id, id, owner_user_id) REFERENCES public.knowledge_revisions(id, entry_id, owner_user_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.knowledge_entries
    ADD CONSTRAINT fk_knowledge_entry_workspace FOREIGN KEY (workspace_id, owner_user_id) REFERENCES public.workspaces(id, owner_user_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.knowledge_revisions
    ADD CONSTRAINT fk_knowledge_revision_entry FOREIGN KEY (entry_id, owner_user_id) REFERENCES public.knowledge_entries(id, owner_user_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT fk_knowledge_source_project FOREIGN KEY (project_id, workspace_id) REFERENCES public.projects(id, workspace_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT fk_knowledge_source_research FOREIGN KEY (research_revision_id, project_id) REFERENCES public.research_result_revisions(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT fk_knowledge_source_revision FOREIGN KEY (knowledge_revision_id, owner_user_id) REFERENCES public.knowledge_revisions(id, owner_user_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.knowledge_source_links
    ADD CONSTRAINT fk_knowledge_source_workspace FOREIGN KEY (workspace_id, owner_user_id) REFERENCES public.workspaces(id, owner_user_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT fk_master_run_current_plan FOREIGN KEY (current_plan_id, id, project_id) REFERENCES public.director_master_run_plans(id, master_run_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT fk_master_run_origin_turn FOREIGN KEY (origin_turn_id, project_id, workspace_id, actor_id, source_thread_id, origin_turn_kind) REFERENCES public.director_turns(id, project_id, workspace_id, actor_id, thread_id, turn_kind) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT fk_master_run_plan_decision FOREIGN KEY (decision_ref, project_id) REFERENCES public.director_proposal_items(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT fk_master_run_plan_run FOREIGN KEY (master_run_id, project_id) REFERENCES public.director_master_runs(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_run_plans
    ADD CONSTRAINT fk_master_run_plan_turn FOREIGN KEY (created_by_turn_id, master_run_id, project_id) REFERENCES public.director_turns(id, master_run_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT fk_master_run_project_scope FOREIGN KEY (project_id, workspace_id) REFERENCES public.projects(id, workspace_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.director_master_run_control_receipts
    ADD CONSTRAINT fk_master_run_receipt_run FOREIGN KEY (master_run_id, project_id) REFERENCES public.director_master_runs(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.director_master_runs
    ADD CONSTRAINT fk_master_run_thread_scope FOREIGN KEY (source_thread_id, project_id) REFERENCES public.director_threads(id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT fk_model_profile_image_binding FOREIGN KEY (workspace_id, image_model_binding_id) REFERENCES public.provider_model_bindings(workspace_id, id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT fk_model_profile_video_binding FOREIGN KEY (workspace_id, video_model_binding_id) REFERENCES public.provider_model_bindings(workspace_id, id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT fk_model_profile_voice_binding FOREIGN KEY (workspace_id, voice_model_binding_id) REFERENCES public.provider_model_bindings(workspace_id, id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT fk_node_runs_result_artifact FOREIGN KEY (result_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT fk_project_file_revision_current_analysis FOREIGN KEY (current_analysis_id, id, project_id) REFERENCES public.research_analyses(id, file_revision_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT fk_project_file_revision_current_extraction FOREIGN KEY (current_extraction_id, id, project_id) REFERENCES public.source_extractions(id, file_revision_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_file_revisions
    ADD CONSTRAINT fk_project_file_revision_scope FOREIGN KEY (file_id, project_id) REFERENCES public.project_files(id, project_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_knowledge_references
    ADD CONSTRAINT fk_project_knowledge_reference_project FOREIGN KEY (project_id, workspace_id) REFERENCES public.projects(id, workspace_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_knowledge_references
    ADD CONSTRAINT fk_project_knowledge_reference_revision FOREIGN KEY (knowledge_revision_id, knowledge_entry_id, owner_user_id) REFERENCES public.knowledge_revisions(id, entry_id, owner_user_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_knowledge_references
    ADD CONSTRAINT fk_project_knowledge_reference_workspace FOREIGN KEY (workspace_id, owner_user_id) REFERENCES public.workspaces(id, owner_user_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT fk_provider_capability_evidence_connection_revision FOREIGN KEY (connection_revision_id) REFERENCES public.provider_connection_revisions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT fk_provider_capability_evidence_model_binding FOREIGN KEY (model_binding_id) REFERENCES public.provider_model_bindings(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_connection_revisions
    ADD CONSTRAINT fk_provider_connection_revision_connection FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_connection_revisions
    ADD CONSTRAINT fk_provider_connection_revision_credential FOREIGN KEY (credential_revision_id) REFERENCES public.encrypted_provider_credentials(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT fk_provider_model_bindings_catalog_entry FOREIGN KEY (catalog_entry_id) REFERENCES public.provider_model_catalog_entries(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT fk_provider_operations_catalog_entry FOREIGN KEY (catalog_entry_id) REFERENCES public.provider_model_catalog_entries(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT fk_provider_operations_connection FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT fk_provider_operations_connection_revision FOREIGN KEY (provider_connection_revision_id) REFERENCES public.provider_connection_revisions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT fk_provider_operations_credential_revision FOREIGN KEY (credential_revision_id) REFERENCES public.encrypted_provider_credentials(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT fk_provider_operations_model_binding FOREIGN KEY (model_binding_id) REFERENCES public.provider_model_bindings(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT fk_public_asset_publication_project FOREIGN KEY (source_project_id, workspace_id) REFERENCES public.projects(id, workspace_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT fk_public_asset_publication_version FOREIGN KEY (source_asset_version_id, source_project_id) REFERENCES public.asset_versions(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.public_asset_publications
    ADD CONSTRAINT fk_public_asset_publication_workspace FOREIGN KEY (workspace_id, owner_user_id) REFERENCES public.workspaces(id, owner_user_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.public_asset_publication_items
    ADD CONSTRAINT fk_public_item_publication FOREIGN KEY (publication_id, source_asset_version_id, owner_user_id) REFERENCES public.public_asset_publications(id, source_asset_version_id, owner_user_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.public_asset_publication_items
    ADD CONSTRAINT fk_public_item_reference FOREIGN KEY (source_reference_id, source_asset_version_id, artifact_id, source_project_id) REFERENCES public.asset_version_references(id, asset_version_id, artifact_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT fk_public_link_project FOREIGN KEY (project_id, workspace_id) REFERENCES public.projects(id, workspace_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT fk_public_link_publication FOREIGN KEY (publication_id, source_asset_version_id, owner_user_id) REFERENCES public.public_asset_publications(id, source_asset_version_id, owner_user_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.project_public_asset_links
    ADD CONSTRAINT fk_public_link_workspace FOREIGN KEY (workspace_id, owner_user_id) REFERENCES public.workspaces(id, owner_user_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.research_analyses
    ADD CONSTRAINT fk_research_analysis_extraction FOREIGN KEY (source_extraction_id, file_revision_id, project_id) REFERENCES public.source_extractions(id, file_revision_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_analysis_invocations
    ADD CONSTRAINT fk_research_analysis_invocation_analysis FOREIGN KEY (analysis_id, project_id) REFERENCES public.research_analyses(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_analysis_invocations
    ADD CONSTRAINT fk_research_analysis_invocation_invocation FOREIGN KEY (invocation_id, project_id) REFERENCES public.director_invocations(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_analysis_results
    ADD CONSTRAINT fk_research_analysis_result_analysis FOREIGN KEY (analysis_id, project_id) REFERENCES public.research_analyses(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_analysis_results
    ADD CONSTRAINT fk_research_analysis_result_revision FOREIGN KEY (research_revision_id, project_id) REFERENCES public.research_result_revisions(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_citations
    ADD CONSTRAINT fk_research_citation_fragment FOREIGN KEY (source_fragment_id, file_revision_id, project_id) REFERENCES public.source_fragments(id, file_revision_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_citations
    ADD CONSTRAINT fk_research_citation_revision FOREIGN KEY (research_revision_id, project_id) REFERENCES public.research_result_revisions(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_results
    ADD CONSTRAINT fk_research_result_current_revision FOREIGN KEY (current_revision_id, id, project_id) REFERENCES public.research_result_revisions(id, result_id, project_id) DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT fk_research_revision_accepts FOREIGN KEY (accepts_revision_id, result_id, project_id) REFERENCES public.research_result_revisions(id, result_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT fk_research_revision_base FOREIGN KEY (base_revision_id, result_id, project_id) REFERENCES public.research_result_revisions(id, result_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT fk_research_revision_invocation FOREIGN KEY (origin_invocation_id, project_id) REFERENCES public.director_invocations(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT fk_research_revision_restores FOREIGN KEY (restores_revision_id, result_id, project_id) REFERENCES public.research_result_revisions(id, result_id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.research_result_revisions
    ADD CONSTRAINT fk_research_revision_result FOREIGN KEY (result_id, project_id) REFERENCES public.research_results(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.shot_human_locks
    ADD CONSTRAINT fk_shot_human_locks_shot FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT fk_shot_reference_binding_public_link FOREIGN KEY (public_asset_link_id, project_id) REFERENCES public.project_public_asset_links(id, project_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT fk_shots_formal_composite_artifact FOREIGN KEY (formal_composite_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT fk_shots_formal_keyframe_artifact FOREIGN KEY (formal_keyframe_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT fk_shots_formal_video_artifact FOREIGN KEY (formal_video_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.source_extractions
    ADD CONSTRAINT fk_source_extraction_revision_scope FOREIGN KEY (file_revision_id, file_id, project_id) REFERENCES public.project_file_revisions(id, file_id, project_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.source_fragments
    ADD CONSTRAINT fk_source_fragment_extraction_scope FOREIGN KEY (extraction_id, file_revision_id, project_id) REFERENCES public.source_extractions(id, file_revision_id, project_id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.source_use_revisions
    ADD CONSTRAINT fk_source_use_revision_subject FOREIGN KEY (subject_id, project_id) REFERENCES public.source_use_subjects(id, project_id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED;

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_downstream_node_id_fkey FOREIGN KEY (downstream_node_id) REFERENCES public.graph_nodes(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_graph_version_id_fkey FOREIGN KEY (graph_version_id) REFERENCES public.graph_versions(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.graph_edges
    ADD CONSTRAINT graph_edges_upstream_node_id_fkey FOREIGN KEY (upstream_node_id) REFERENCES public.graph_nodes(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.graph_nodes
    ADD CONSTRAINT graph_nodes_graph_version_id_fkey FOREIGN KEY (graph_version_id) REFERENCES public.graph_versions(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.graph_versions
    ADD CONSTRAINT graph_versions_graph_id_fkey FOREIGN KEY (graph_id) REFERENCES public.production_graphs(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.graph_versions
    ADD CONSTRAINT graph_versions_published_by_fkey FOREIGN KEY (published_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_review_artifact_id_fkey FOREIGN KEY (review_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_review_node_run_id_fkey FOREIGN KEY (review_node_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.human_review_decisions
    ADD CONSTRAINT human_review_decisions_supersedes_id_fkey FOREIGN KEY (supersedes_id) REFERENCES public.human_review_decisions(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.instance_bootstrap_state
    ADD CONSTRAINT instance_bootstrap_state_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_graph_node_id_fkey FOREIGN KEY (graph_node_id) REFERENCES public.graph_nodes(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_graph_version_id_fkey FOREIGN KEY (graph_version_id) REFERENCES public.graph_versions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_parent_run_id_fkey FOREIGN KEY (parent_run_id) REFERENCES public.node_runs(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.node_runs
    ADD CONSTRAINT node_runs_reused_from_run_id_fkey FOREIGN KEY (reused_from_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.outbox_dead_letters
    ADD CONSTRAINT outbox_dead_letters_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.outbox_events
    ADD CONSTRAINT outbox_events_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT production_command_authorizations_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT production_command_authorizations_node_run_id_fkey FOREIGN KEY (node_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT production_command_authorizations_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.production_command_authorizations
    ADD CONSTRAINT production_command_authorizations_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.production_graphs
    ADD CONSTRAINT production_graphs_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_graphs
    ADD CONSTRAINT production_graphs_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT production_model_profiles_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT production_model_profiles_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT production_model_profiles_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.production_model_profiles
    ADD CONSTRAINT production_model_profiles_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.project_creative_profiles
    ADD CONSTRAINT project_creative_profiles_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.project_egress_policy_heads
    ADD CONSTRAINT project_egress_policy_heads_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT project_egress_policy_revisions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_egress_policy_revisions
    ADD CONSTRAINT project_egress_policy_revisions_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_files
    ADD CONSTRAINT project_files_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT project_provider_bindings_model_binding_id_fkey FOREIGN KEY (model_binding_id) REFERENCES public.provider_model_bindings(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT project_provider_bindings_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT project_provider_bindings_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.project_provider_bindings
    ADD CONSTRAINT project_provider_bindings_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.projects
    ADD CONSTRAINT projects_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_availability_evidence
    ADD CONSTRAINT provider_availability_evidence_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_availability_evidence
    ADD CONSTRAINT provider_availability_evidence_connection_revision_id_fkey FOREIGN KEY (connection_revision_id) REFERENCES public.provider_connection_revisions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_availability_evidence
    ADD CONSTRAINT provider_availability_evidence_credential_revision_id_fkey FOREIGN KEY (credential_revision_id) REFERENCES public.encrypted_provider_credentials(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_availability_evidence
    ADD CONSTRAINT provider_availability_evidence_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT provider_capability_evidence_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT provider_capability_evidence_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT provider_capability_evidence_reference_artifact_id_fkey FOREIGN KEY (reference_artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_capability_evidence
    ADD CONSTRAINT provider_capability_evidence_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_connections
    ADD CONSTRAINT provider_connections_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_connections
    ADD CONSTRAINT provider_connections_credential_id_fkey FOREIGN KEY (credential_id) REFERENCES public.encrypted_provider_credentials(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_connections
    ADD CONSTRAINT provider_connections_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_connections
    ADD CONSTRAINT provider_connections_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT provider_destination_revisions_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_destination_revisions
    ADD CONSTRAINT provider_destination_revisions_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_connection_revision_id_fkey FOREIGN KEY (connection_revision_id) REFERENCES public.provider_connection_revisions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_credential_revision_id_fkey FOREIGN KEY (credential_revision_id) REFERENCES public.encrypted_provider_credentials(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_latest_evidence_id_fkey FOREIGN KEY (latest_evidence_id) REFERENCES public.provider_availability_evidence(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_positive_evidence_id_fkey FOREIGN KEY (positive_evidence_id) REFERENCES public.provider_availability_evidence(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_availability
    ADD CONSTRAINT provider_model_availability_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT provider_model_bindings_connection_id_fkey FOREIGN KEY (connection_id) REFERENCES public.provider_connections(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT provider_model_bindings_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT provider_model_bindings_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_model_bindings
    ADD CONSTRAINT provider_model_bindings_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_operations
    ADD CONSTRAINT provider_operations_node_run_id_fkey FOREIGN KEY (node_run_id) REFERENCES public.node_runs(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_approved_by_fkey FOREIGN KEY (approved_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_model_binding_id_fkey FOREIGN KEY (model_binding_id) REFERENCES public.provider_model_bindings(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_node_run_id_fkey FOREIGN KEY (node_run_id) REFERENCES public.node_runs(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.provider_quality_evidence
    ADD CONSTRAINT provider_quality_evidence_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspaces(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT repair_requests_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT repair_requests_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT repair_requests_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.repair_requests
    ADD CONSTRAINT repair_requests_source_formal_artifact_id_fkey FOREIGN KEY (source_formal_artifact_id) REFERENCES public.artifacts(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_adopted_artifact_id_fkey FOREIGN KEY (adopted_artifact_id) REFERENCES public.artifacts(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_confirmed_by_fkey FOREIGN KEY (confirmed_by) REFERENCES public.users(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_node_run_id_fkey FOREIGN KEY (node_run_id) REFERENCES public.node_runs(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_repair_request_id_fkey FOREIGN KEY (repair_request_id) REFERENCES public.repair_requests(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.repair_steps
    ADD CONSTRAINT repair_steps_review_decision_id_fkey FOREIGN KEY (review_decision_id) REFERENCES public.human_review_decisions(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.research_results
    ADD CONSTRAINT research_results_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.review_annotations
    ADD CONSTRAINT review_annotations_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.review_annotations
    ADD CONSTRAINT review_annotations_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.review_annotations
    ADD CONSTRAINT review_annotations_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.review_annotations
    ADD CONSTRAINT review_annotations_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.scene_merge_history
    ADD CONSTRAINT scene_merge_history_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.scenes
    ADD CONSTRAINT scenes_episode_id_fkey FOREIGN KEY (episode_id) REFERENCES public.episodes(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.script_documents
    ADD CONSTRAINT script_documents_imported_by_fkey FOREIGN KEY (imported_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.script_documents
    ADD CONSTRAINT script_documents_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT shot_change_proposals_confirmed_revision_id_fkey FOREIGN KEY (confirmed_revision_id) REFERENCES public.canvas_revisions(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT shot_change_proposals_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT shot_change_proposals_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_change_proposals
    ADD CONSTRAINT shot_change_proposals_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_human_locks
    ADD CONSTRAINT shot_human_locks_locked_by_fkey FOREIGN KEY (locked_by) REFERENCES public.users(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.shot_human_locks
    ADD CONSTRAINT shot_human_locks_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_artifact_id_fkey FOREIGN KEY (artifact_id) REFERENCES public.artifacts(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_asset_id_fkey FOREIGN KEY (asset_id) REFERENCES public.assets(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_asset_version_id_fkey FOREIGN KEY (asset_version_id) REFERENCES public.asset_versions(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_shot_experiment_id_fkey FOREIGN KEY (experiment_branch_id) REFERENCES public.experiment_branches(id) ON DELETE SET NULL;

-- next statement

ALTER TABLE ONLY public.shot_reference_bindings
    ADD CONSTRAINT shot_reference_bindings_shot_id_fkey FOREIGN KEY (shot_id) REFERENCES public.shots(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT shots_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.shots
    ADD CONSTRAINT shots_scene_id_fkey FOREIGN KEY (scene_id) REFERENCES public.scenes(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.source_use_subjects
    ADD CONSTRAINT source_use_subjects_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE RESTRICT;

-- next statement

ALTER TABLE ONLY public.user_project_preferences
    ADD CONSTRAINT user_project_preferences_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.user_project_preferences
    ADD CONSTRAINT user_project_preferences_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

-- next statement

ALTER TABLE ONLY public.workspaces
    ADD CONSTRAINT workspaces_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;

-- next statement

CREATE FUNCTION app.protect_retained_row() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'TRUNCATE' OR pg_trigger_depth() = 1 THEN
            RAISE EXCEPTION 'History in % cannot be modified', TG_TABLE_NAME USING ERRCODE = '42501';
        END IF;
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END;
    $$;

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.artifact_source_uses
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.director_master_run_control_receipts
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.director_master_run_plans
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.instance_bootstrap_state
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.key_rotation_audits
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.knowledge_revisions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.knowledge_source_links
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.project_egress_policy_revisions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.provider_destination_revisions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.public_asset_publication_items
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.research_analyses
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.research_analysis_invocations
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.research_analysis_results
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.research_citations
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.research_result_revisions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.scene_merge_history
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.source_extractions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.source_fragments
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.source_use_revisions
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.director_business_flow_instances
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.director_business_flow_step_attempts
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.director_business_flow_steps
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.director_master_runs
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.knowledge_entries
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.project_egress_policy_heads
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.project_knowledge_references
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.project_public_asset_links
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.public_asset_publications
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.research_results
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_row BEFORE DELETE ON public.source_use_subjects
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

DO $$
DECLARE guarded_table regclass;
BEGIN
    FOR guarded_table IN
        SELECT t.tgrelid::regclass FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND t.tgname IN ('protect_retained_row', 'provider_availability_evidence_immutable')
    LOOP
        EXECUTE format(
            'CREATE TRIGGER protect_retained_truncate BEFORE TRUNCATE ON %s '
            'FOR EACH STATEMENT EXECUTE FUNCTION app.protect_retained_row()',
            guarded_table
        );
    END LOOP;
END $$;

-- next statement

INSERT INTO director_runtime_checkpoints.checkpoint_migrations (v) SELECT generate_series(0, 9);

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('fc4e78a3-98a2-4628-8043-9f5a63b7dc33', 'agnes', 'agnes_cn_v1', 'agnes-image-2.1-flash', 'v3', 'Agnes Image Flash', 'image', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "Agnes Image Flash", "documented_at": "2026-08-19", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-08-19", "media_kind": "image", "model_id": "agnes-image-2.1-flash", "model_revision": "v3", "operations": {"image.generate": {"capabilities": ["image.t2i", "image.i2i"], "exclusive_groups": [], "operation": "image.generate", "output_constraints": {"aspect_ratio": "9:16", "height": 1312, "response_format": "url", "size": "1K", "width": 736}, "reference_constraints": {"reference_image": {"max": 1, "min": 0}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "agnes_cn_v1", "provider_type": "agnes"}', '{"namespace": "", "options": {}}', '{}', '2026-08-19', 'dee74a67d40756264a3b872c06704de215aeb484be70a01f4bca5b3077c46625', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('75a3b3f0-be47-458c-80b1-2ddc01122115', 'volcengine', 'ark_cn_v1', 'doubao-seedream-4-0-250828', 'v3', 'Seedream 4.0', 'image', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "Seedream 4.0", "documented_at": "2026-08-10", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-08-10", "media_kind": "image", "model_id": "doubao-seedream-4-0-250828", "model_revision": "v3", "operations": {"image.generate": {"capabilities": ["image.t2i", "image.i2i"], "exclusive_groups": [], "operation": "image.generate", "output_constraints": {"response_format": "url", "size": "2048x2048", "watermark": false}, "reference_constraints": {"reference_image": {"max": 1, "min": 0}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "ark_cn_v1", "provider_type": "volcengine"}', '{"namespace": "", "options": {}}', '{}', '2026-08-10', '7a5e1e29fdbbb26a1a78f5aa8a2faf903ca094e89a387d0dbe389cfb5c423372', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('38855489-49c3-413a-94d1-8b5180e59139', 'volcengine', 'ark_cn_v1', 'doubao-seedance-1-0-pro-250528', 'v2', 'Seedance 1.0 Pro', 'video', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "Seedance 1.0 Pro", "documented_at": "2026-08-10", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-08-10", "media_kind": "video", "model_id": "doubao-seedance-1-0-pro-250528", "model_revision": "v2", "operations": {"video.generate": {"capabilities": ["video.i2v.first_frame"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {}, "reference_constraints": {"first_frame": {"max": 1, "min": 1}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "ark_cn_v1", "provider_type": "volcengine"}', '{"namespace": "", "options": {}}', '{}', '2026-08-10', 'a2dd844b76fb0288b1f85d82935f42c0435421e35c6d4c576ad8ea7ab99f6b40', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('382eafe2-59f1-4a40-ae82-8a8c65423ad6', 'volcengine', 'ark_cn_v1', 'doubao-seedance-2-0-260128', 'v3', 'Seedance 2.0', 'video', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "Seedance 2.0", "documented_at": "2026-08-17", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-08-17", "media_kind": "video", "model_id": "doubao-seedance-2-0-260128", "model_revision": "v3", "operations": {"video.generate": {"capabilities": ["video.i2v.first_frame"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {}, "reference_constraints": {"first_frame": {"max": 1, "min": 1}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "ark_cn_v1", "provider_type": "volcengine"}', '{"namespace": "", "options": {}}', '{}', '2026-08-17', 'e3c3cf3d1761a1d9afaba94fc90537b6ceac4af75e7e8f986781504a27935169', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('035ad51d-e897-4bf8-ba36-ab950a2b7fac', 'minimax', 'minimax_cn_v1', 'image-01', 'v3', 'MiniMax Image 01', 'image', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "MiniMax Image 01", "documented_at": "2026-08-13", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-08-13", "media_kind": "image", "model_id": "image-01", "model_revision": "v3", "operations": {"image.generate": {"capabilities": ["image.i2i"], "exclusive_groups": [], "operation": "image.generate", "output_constraints": {"aspect_ratio": "1:1", "n": 1, "response_format": "url", "size": "1024x1024"}, "reference_constraints": {"reference_image": {"max": 1, "min": 1}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "minimax_cn_v1", "provider_type": "minimax"}', '{"namespace": "", "options": {}}', '{}', '2026-08-13', '82fd2ab4186f236c6cd2a2a81134cc205715d3d72ad43a8a8c187a9331530184', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('aa7777ca-198f-4b05-bf41-bf23cd8e2db7', 'minimax', 'minimax_cn_v1', 'MiniMax-H3', 'v4', 'MiniMax H3', 'video', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "MiniMax H3", "documented_at": "2026-09-29", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-29", "media_kind": "video", "model_id": "MiniMax-H3", "model_revision": "v4", "operations": {"video.generate": {"capabilities": ["video.i2v.first_frame", "video.t2v"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {"modes": {"first_frame": {"aspect_ratio": "adaptive", "duration_seconds": 5, "native_audio": false, "resolution": "768P"}, "text_to_video": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true, "resolution": "2K"}}}, "reference_constraints": {"first_frame": {"max": 1, "min": 0}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "minimax_cn_v1", "provider_type": "minimax"}', '{"namespace": "", "options": {}}', '{}', '2026-09-29', 'd396524de99e0d65868f8291caaf1acf14c7f5383e15e77a277cf37b7bb4c3a6', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('a5b9dbb9-b34c-4155-b042-293a1557dcd9', 'openai_compatible_media', 'openai_media_v1', '@contract/openai-image-v1', 'v2', 'OpenAI 兼容图像协议', 'image', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "OpenAI \u517c\u5bb9\u56fe\u50cf\u534f\u8bae", "documented_at": "2026-09-21", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-21", "media_kind": "image", "model_id": "@contract/openai-image-v1", "model_revision": "v2", "operations": {"image.generate": {"capabilities": ["image.t2i", "image.i2i"], "exclusive_groups": [], "operation": "image.generate", "output_constraints": {"response_format": "url", "size": "1024x1024"}, "reference_constraints": {"reference_image": {"max": 1, "min": 0}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_media_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-09-21', '09e7622821d252b4725dd776d4f3158e40fe8593fa2cb50e5a001fdc1fe2da82', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('b21e8998-dc24-4355-a639-09c9b555b65c', 'openai_compatible_media', 'openai_media_v1', '@contract/openai-video-v1', 'v2', 'OpenAI 兼容异步视频协议', 'video', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "OpenAI \u517c\u5bb9\u5f02\u6b65\u89c6\u9891\u534f\u8bae", "documented_at": "2026-09-21", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-21", "media_kind": "video", "model_id": "@contract/openai-video-v1", "model_revision": "v2", "operations": {"video.generate": {"capabilities": ["video.i2v.first_frame"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {"aspect_ratio": "9:16", "duration_seconds": 5, "native_audio": false, "resolution": "720x1280"}, "reference_constraints": {"first_frame": {"max": 1, "min": 1}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_media_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-09-21', '406bb69bc6751d14477450ab558986ddbb6c0f7857364a463fcc9930e7f74bda', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('8bff396b-3259-4339-9f2b-1d86ed2d752f', 'openai_compatible_media', 'openai_media_v1', '@contract/sglang-h3-t2v-v1', 'v2', 'SGLang H3 文生视频 (T2VA)', 'video', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "SGLang H3 \u6587\u751f\u89c6\u9891 (T2VA)", "documented_at": "2026-09-29", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-29", "media_kind": "video", "model_id": "@contract/sglang-h3-t2v-v1", "model_revision": "v2", "operations": {"video.generate": {"capabilities": ["video.t2v"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {"duration_seconds": 5, "native_audio": false}, "reference_constraints": {}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_media_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-09-29', 'fc42a93fad6e20c85ee0df1298bfc1090a75fc374b4242540eada94545b88f3a', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('f72f3f4b-c569-46ac-a7b5-54dcae1a7763', 'openai_compatible_media', 'openai_media_v1', '@contract/sglang-h3-ref2va-v1', 'v3', 'SGLang H3 多素材参考 (Ref2VA)', 'video', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "SGLang H3 \u591a\u7d20\u6750\u53c2\u8003 (Ref2VA)", "documented_at": "2026-09-30", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-30-ref2va-v2", "media_kind": "video", "model_id": "@contract/sglang-h3-ref2va-v1", "model_revision": "v3", "operations": {"video.generate": {"capabilities": ["video.reference.image", "video.reference.video", "video.reference.audio"], "exclusive_groups": [{"members": [["reference_image", "reference_video", "reference_audio"]], "name": "ref2va"}], "operation": "video.generate", "output_constraints": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true}, "reference_constraints": {"reference_audio": {"max": 3, "min": 0}, "reference_image": {"max": 9, "min": 0}, "reference_video": {"max": 3, "min": 0}}, "reference_media_limits": {"durations": {"reference_audio": {"maximum_seconds": 15, "minimum_seconds": 2, "total_maximum_seconds": 15}, "reference_video": {"maximum_seconds": 15, "minimum_seconds": 2, "total_maximum_seconds": 15}}, "maximum_files": 12}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_media_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-09-30', 'fbde96af7d7417b11dc6c6831185fd37e2885ef603c8916875a79deb009af467', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('be921751-7edc-4473-932e-0d6473f14955', 'openai_compatible_media', 'openai_media_v1', '@contract/sglang-h3-fl2va-v1', 'v2', 'SGLang H3 文生/首尾帧 (FL2VA)', 'video', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "SGLang H3 \u6587\u751f/\u9996\u5c3e\u5e27 (FL2VA)", "documented_at": "2026-09-30", "evidence": {"current_contract": {"checked_at": "2026-10-07", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-09-30-fl2va", "media_kind": "video", "model_id": "@contract/sglang-h3-fl2va-v1", "model_revision": "v2", "operations": {"video.generate": {"capabilities": ["video.t2v", "video.i2v.first_frame", "video.i2v.last_frame"], "exclusive_groups": [], "operation": "video.generate", "output_constraints": {"modes": {"first_frame": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true}, "first_last_frame": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true}, "last_frame": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true}, "text_to_video": {"aspect_ratio": {"allowed": ["9:16", "16:9"]}, "duration_seconds": 5, "native_audio": true}}}, "reference_constraints": {"first_frame": {"max": 1, "min": 0}, "last_frame": {"max": 1, "min": 0}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_media_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-09-30', 'bcdf3c3fc38b403ae260b7fdfef0f2cd68d22fd0125fd2bce6ffe7acf818b394', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('cd05e625-9f45-47f1-9a4c-d6b523388124', 'openai_compatible_media', 'openai_images_v2', '@contract/openai-images-v2', 'v1', '通用 Images：单张 1024×1024 文生图', 'image', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "\u901a\u7528 Images\uff1a\u5355\u5f20 1024\u00d71024 \u6587\u751f\u56fe", "documented_at": "2026-10-27", "evidence": {"protocol_fixture": {"checked_at": "2026-10-27", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit/test_generic_images_protocol.py"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-10-27", "media_kind": "image", "model_id": "@contract/openai-images-v2", "model_revision": "v1", "operations": {"image.generate": {"capabilities": ["image.t2i"], "exclusive_groups": [], "operation": "image.generate", "output_constraints": {"aspect_ratio": "1:1", "num_outputs": 1, "size": "1024x1024"}, "reference_constraints": {}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_images_v2", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-10-27', 'b5b5a38cdd88b3537cd849a2f4bf60ef9bafb4a7c4199829a7bb110d886d1583', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('f7c1a831-8696-46d0-8213-8cc07e0c8cc9', 'agnes', 'agnes_cn_v1', 'agnes-image-2.5-flash', 'cn-2026-11-03-r1', 'agnes-image-2.5-flash', 'image', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "agnes-image-2.5-flash", "documented_at": "2026-11-03", "documented_features": ["product_subset.cn_generate_only"], "evidence": {"/operations/image.generate/capabilities": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-image-25-flash"}, "/operations/image.generate/input_contracts": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-image-25-flash"}, "/operations/image.generate/output_options": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-image-25-flash"}, "compiler_contract": {"checked_at": "2026-11-03", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit/test_agnes_flash_release.py"}, "official_cn_request": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-image-25-flash"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-11-03", "media_kind": "image", "model_id": "agnes-image-2.5-flash", "model_revision": "cn-2026-11-03-r1", "operations": {"image.generate": {"capabilities": ["image.t2i", "image.i2i"], "input_contracts": {"reference": {"input_slots": {"reference_image": {"maximum": 1, "media_types": ["image/*"]}}, "maximum_total_references": 1, "minimum_total_references": 1}, "text": {"input_slots": {}, "maximum_total_references": 0}}, "operation": "image.generate", "output_options": {"aspect_ratio": {"default": "1:1", "enum": ["1:1", "3:4", "4:3", "16:9", "9:16", "2:3", "3:2", "21:9"], "type": "string"}, "response_format": {"default": "url", "enum": ["url"], "type": "string"}, "size": {"default": "1K", "enum": ["1K", "2K", "3K", "4K"], "type": "string"}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "agnes_cn_v1", "provider_type": "agnes"}', '{"namespace": "", "options": {}}', '{}', '2026-11-03', '4fdecca2e373dcfe062449b0d5b98ef7252124985b10e9101635a299959b4f0f', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('a13c8fa8-cd6a-4875-9621-7ae471be4f44', 'agnes', 'agnes_cn_v1', 'agnes-video-2.5-flash', 'cn-2026-11-03-r1', 'agnes-video-2.5-flash', 'video', 'active', 'official_static', '{"catalog_source": "official_static", "display_name": "agnes-video-2.5-flash", "documented_at": "2026-11-03", "documented_features": ["product_subset.cn_generate_only"], "evidence": {"/operations/video.generate/capabilities": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash"}, "/operations/video.generate/input_contracts": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash"}, "/operations/video.generate/output_options": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash"}, "compiler_contract": {"checked_at": "2026-11-03", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit/test_agnes_flash_release.py"}, "official_cn_request": {"checked_at": "2026-11-03", "source_type": "official_api_doc", "source_url": "https://wiki.agnes-ai.cn/zh-Hans/docs/agnes-video-25-flash"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-11-03", "media_kind": "video", "model_id": "agnes-video-2.5-flash", "model_revision": "cn-2026-11-03-r1", "operations": {"video.generate": {"capabilities": ["video.t2v", "video.i2v.first_frame", "video.i2v.last_frame", "video.reference.image", "video.reference.audio"], "input_contracts": {"frame": {"input_slots": {"first_frame": {"maximum": 1, "media_types": ["image/*"]}, "last_frame": {"maximum": 1, "media_types": ["image/*"]}}, "minimum_total_references": 1}, "reference": {"input_slots": {"reference_audio": {"maximum": 3, "media_types": ["audio/*"]}, "reference_image": {"maximum": 5, "media_types": ["image/*"]}}, "maximum_total_references": 8, "minimum_total_references": 1}, "text": {"input_slots": {}, "maximum_total_references": 0}}, "operation": "video.generate", "output_options": {"aspect_ratio": {"default": "16:9", "enum": ["21:9", "16:9", "4:3", "1:1", "3:4", "9:16"], "type": "string"}, "duration_seconds": {"default": 5, "maximum": 12, "minimum": 4, "type": "integer"}, "resolution": {"default": "720P", "enum": ["720P"], "type": "string"}}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "agnes_cn_v1", "provider_type": "agnes"}', '{"namespace": "", "options": {}}', '{}', '2026-11-03', '506490d642a58c314ec5feb5c2b5599e9c64352ce4bbf9c70a1cadae1346049e', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

INSERT INTO public.provider_model_catalog_entries (id, provider_type, protocol_profile, model_id, model_revision, display_name, media_kind, lifecycle, catalog_source, capability_manifest_json, option_schema_json, pricing_snapshot_json, documented_at, contract_manifest_hash, created_at, updated_at) VALUES ('371d5f08-6e22-4f3a-af8e-79342681bf28', 'openai_compatible_media', 'openai_speech_v1', '@contract/openai-speech-wav', 'v1', '通用语音合成：文本转 WAV', 'voice', 'active', 'protocol_contract', '{"catalog_source": "protocol_contract", "display_name": "\u901a\u7528\u8bed\u97f3\u5408\u6210\uff1a\u6587\u672c\u8f6c WAV", "documented_at": "2026-11-24", "evidence": {"protocol_fixture": {"checked_at": "2026-11-24", "source_type": "contract_fixture", "source_url": "repository:backend/tests/unit/test_speech_runtime.py"}}, "implementation_status": "contract_tested", "lifecycle": "active", "manifest_version": "2026-11-24", "media_kind": "voice", "model_id": "@contract/openai-speech-wav", "model_revision": "v1", "operations": {"voice.generate": {"capabilities": ["voice.generate"], "exclusive_groups": [], "operation": "voice.generate", "output_constraints": {"response_format": "wav"}, "reference_constraints": {}}}, "option_schema": {"namespace": "", "options": {}}, "protocol_profile": "openai_speech_v1", "provider_type": "openai_compatible_media"}', '{"namespace": "", "options": {}}', '{}', '2026-11-24', 'e4fbf65a2fa0bb84e92b6a41e4c954906157178a769db8f63a00cdc18510856b', '2026-12-04 03:08:27.372472+00', '2026-12-04 03:08:27.372472+00');

-- next statement

CREATE TABLE public.knowledge_originals (
    revision_id uuid PRIMARY KEY REFERENCES public.knowledge_revisions(id) ON DELETE RESTRICT,
    filename character varying(260) NOT NULL,
    mime_type character varying(160) NOT NULL,
    byte_size integer NOT NULL,
    content_hash character(64) NOT NULL,
    object_key text NOT NULL,
    parser_version character varying(80) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_knowledge_original_size CHECK (byte_size > 0)
);

-- next statement

CREATE TRIGGER protect_retained_row BEFORE UPDATE OR DELETE ON public.knowledge_originals
    FOR EACH ROW EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TRIGGER protect_retained_truncate BEFORE TRUNCATE ON public.knowledge_originals
    FOR EACH STATEMENT EXECUTE FUNCTION app.protect_retained_row();

-- next statement

CREATE TABLE public.library_search_chunks (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    project_id uuid REFERENCES public.projects(id) ON DELETE RESTRICT,
    kind character varying(24) NOT NULL,
    source_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    extraction_id uuid REFERENCES public.source_extractions(id) ON DELETE RESTRICT,
    ordinal integer NOT NULL,
    title character varying(260) NOT NULL,
    tags jsonb NOT NULL,
    locator jsonb NOT NULL,
    content_hash character(64) NOT NULL,
    text_content text NOT NULL,
    search_text text NOT NULL,
    CONSTRAINT ck_library_search_chunk_scope CHECK (
        (project_id IS NULL AND kind IN ('knowledge', 'public_asset'))
        OR (project_id IS NOT NULL AND kind IN ('project_file', 'research'))
    ),
    CONSTRAINT ck_library_search_chunk_extraction CHECK (
        (extraction_id IS NOT NULL) = (kind = 'project_file')
    ),
    CONSTRAINT ck_library_search_chunk_ordinal CHECK (ordinal >= 0)
);

-- next statement

CREATE INDEX ix_library_search_owner_project ON public.library_search_chunks (owner_id, project_id, kind);

-- next statement

CREATE INDEX ix_library_search_revision ON public.library_search_chunks (source_id, revision_id, ordinal);

-- next statement

CREATE INDEX ix_library_search_trgm ON public.library_search_chunks USING gin (search_text public.gin_trgm_ops);

-- next statement

CREATE TABLE public.library_search_embeddings (
    chunk_id uuid REFERENCES public.library_search_chunks(id) ON DELETE CASCADE,
    model_key character varying(200) NOT NULL,
    dimensions integer NOT NULL,
    "values" real[] NOT NULL,
    PRIMARY KEY (chunk_id, model_key),
    CONSTRAINT ck_library_embedding_dimensions CHECK (dimensions BETWEEN 1 AND 16000)
);

-- next statement

CREATE INDEX ix_library_embedding_model
    ON public.library_search_embeddings (model_key, dimensions, chunk_id);

-- next statement

CREATE TABLE public.library_embedding_cursors (
    id uuid PRIMARY KEY,
    after_chunk_id uuid
);
