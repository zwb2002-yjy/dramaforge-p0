-- SQLite: call only after the existing fixed public member resolver authorized
-- this exact consumer link, artifact and byte hash. This query reads no bytes.
WITH RECURSIVE chain(id,depth) AS (
    SELECT :artifact,0
    UNION
    SELECT subject.artifact_id,chain.depth+1 FROM chain
    JOIN artifact_source_uses edge ON edge.artifact_id=chain.id
    JOIN source_use_subjects subject ON subject.id=edge.source_subject_id
      AND subject.project_id=edge.source_project_id
    WHERE subject.artifact_id IS NOT NULL AND chain.depth<33
), artifacts AS (SELECT id,depth FROM chain LIMIT 1025),
subjects(id) AS (
    SELECT subject.id FROM artifacts JOIN source_use_subjects subject ON subject.artifact_id=artifacts.id
    UNION
    SELECT edge.source_subject_id FROM artifacts JOIN artifact_source_uses edge ON edge.artifact_id=artifacts.id
    LIMIT 1025
), grants AS (
    SELECT subject.project_id AS source_project_id, need.id AS subject_id, revision.id AS revision_id,
           revision.state,revision.allowed_uses
    FROM subjects need
    LEFT JOIN source_use_subjects subject ON subject.id=need.id
    LEFT JOIN source_use_revisions revision ON revision.id=subject.current_revision_id
      AND revision.subject_id=subject.id AND revision.project_id=subject.project_id
)
SELECT source_project_id,subject_id,revision_id FROM grants
WHERE (SELECT count(*) FROM artifacts) BETWEEN 1 AND 1024
  AND (SELECT count(*) FROM subjects) BETWEEN 1 AND 1024
  AND NOT EXISTS (SELECT 1 FROM artifacts WHERE depth>32)
  AND NOT EXISTS (
    SELECT 1 FROM grants g WHERE g.state IS NOT 'declared' OR EXISTS (
      SELECT 1 FROM json_each(:uses) required WHERE NOT EXISTS (
        SELECT 1 FROM json_each(g.allowed_uses) declared WHERE declared.value=required.value
      )
    )
  )
ORDER BY subject_id
