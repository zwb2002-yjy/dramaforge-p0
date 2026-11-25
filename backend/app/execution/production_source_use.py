"""Freeze production inputs and commit their edges with the original result."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import read_verified_production_sources
from app.assets.source_use import vision_source_revisions
from app.assets.source_use_models import ArtifactSourceUse, SourceUseRevision, SourceUseSubject
from app.execution.artifact_lineage import get_or_create_artifact
from app.execution.models import Artifact, NodeRun
from app.shared.production_source_evidence import (
    MAX_PRODUCTION_INPUTS,
    PRODUCTION_SOURCE_GRANTS,
    ExecutionIdentityReference,
    ProductionSourceGrant,
    production_references_match,
    production_source_error,
    serialized_grants,
)
from app.storage.minio_store import StoredObject


async def freeze_media_production_sources(
    session: AsyncSession,
    *,
    project_id: UUID,
    references: Sequence[ExecutionIdentityReference],
    allow_undeclared: bool,
) -> list[dict[str, Any]]:
    """Freeze source revisions while the caller holds the production admission lock."""
    artifact_ids = {ref.artifact_id for ref in references}
    if not artifact_ids:
        return []
    if len(references) > MAX_PRODUCTION_INPUTS:
        raise production_source_error()
    media = {
        row.id: row
        for row in await session.scalars(
            select(Artifact).where(
                Artifact.project_id == project_id,
                Artifact.id.in_(artifact_ids),
                Artifact.storage_state == "available",
                Artifact.deleted_at.is_(None),
            )
        )
    }
    if set(media) != artifact_ids:
        raise production_source_error()
    verified = await read_verified_production_sources(session, project_id, artifact_ids)
    if set(verified) != artifact_ids:
        raise production_source_error()
    revisions_by_artifact: dict[UUID, dict[UUID, UUID]] = {}
    for artifact_id in artifact_ids:
        if allow_undeclared and not verified[artifact_id]:
            subject = await session.scalar(
                select(SourceUseSubject.id).where(
                    SourceUseSubject.project_id == project_id,
                    SourceUseSubject.artifact_id == artifact_id,
                )
            )
            inherited = await session.scalar(
                select(ArtifactSourceUse.id)
                .where(
                    ArtifactSourceUse.project_id == project_id,
                    ArtifactSourceUse.artifact_id == artifact_id,
                )
                .limit(1)
            )
            if subject is None and inherited is None:
                revisions_by_artifact[artifact_id] = {}
                continue
        revisions = await vision_source_revisions(
            session,
            project_id=project_id,
            artifact_ids=[artifact_id],
            required_uses=frozenset({"external_processing", "creation"}),
        )
        rows = (
            (
                await session.execute(
                    select(SourceUseRevision.subject_id, SourceUseRevision.id).where(
                        SourceUseRevision.project_id == project_id,
                        SourceUseRevision.id.in_([UUID(revision) for revision in revisions]),
                    )
                )
            )
            .tuples()
            .all()
        )
        if len(rows) != len(revisions) or len({subject for subject, _ in rows}) != len(rows):
            raise production_source_error()
        revisions_by_artifact[artifact_id] = dict(rows)
    grants = [
        ProductionSourceGrant(
            artifact_id=ref.artifact_id,
            content_hash=media[ref.artifact_id].content_hash,
            role=ref.role,
            input_role=f"reference:{index}",
            source_revisions=revisions_by_artifact[ref.artifact_id],
        )
        for index, ref in enumerate(references)
    ]
    if not production_references_match(list(references), grants) or any(
        media[ref.artifact_id].mime_type != ref.mime_type for ref in references
    ):
        raise production_source_error()
    return serialized_grants(grants)


async def _record_production_source_uses(
    session: AsyncSession,
    *,
    run: NodeRun,
    artifact: Artifact,
    grants: Sequence[ProductionSourceGrant],
) -> None:
    """Write the frozen declaration edges only for the just-inserted result's producer."""
    if (
        artifact.produced_by_run_id != run.id
        or artifact.project_id != run.project_id
        or any(grant.artifact_id == artifact.id for grant in grants)
    ):
        raise production_source_error()
    session.add_all(
        [
            ArtifactSourceUse(
                project_id=run.project_id,
                artifact_id=artifact.id,
                source_subject_id=subject_id,
                source_project_id=run.project_id,
                source_revision_id=revision_id,
                consumer_node_run_id=run.id,
                input_role=grant.input_role,
            )
            for grant in grants
            for subject_id, revision_id in grant.source_revisions.items()
        ]
    )
    await session.flush()


async def _require_same_production_sources(
    session: AsyncSession,
    *,
    run: NodeRun,
    artifact: Artifact,
    grants: Sequence[ProductionSourceGrant],
) -> None:
    """Byte deduplication may reuse an original result, never replace its input facts."""
    if artifact.storage_state != "available" or artifact.deleted_at is not None:
        raise production_source_error()
    if artifact.produced_by_run_id == run.id or not grants:
        return
    producer = (
        await session.get(NodeRun, artifact.produced_by_run_id)
        if artifact.produced_by_run_id
        else None
    )
    if (
        producer is None
        or producer.project_id != run.project_id
        or producer.input_snapshot.get(PRODUCTION_SOURCE_GRANTS) != serialized_grants(grants)
        or artifact.id
        not in await read_verified_production_sources(session, run.project_id, [artifact.id])
    ):
        raise production_source_error()


async def persist_production_artifact(
    session: AsyncSession,
    *,
    run: NodeRun,
    artifact_type: str,
    stored: StoredObject,
    grants: Sequence[ProductionSourceGrant],
) -> Artifact:
    """Bind a production result and its original declaration edges in the caller's transaction."""

    async def record_sources(artifact: Artifact) -> None:
        await _record_production_source_uses(session, run=run, artifact=artifact, grants=grants)

    artifact = await get_or_create_artifact(
        session,
        project_id=run.project_id,
        artifact_type=artifact_type,
        object_key=stored.object_key,
        content_hash=stored.content_hash,
        mime_type=stored.mime_type,
        byte_size=stored.byte_size,
        produced_by_run_id=run.id,
        preserve_original_producer=True,
        on_insert=record_sources if grants else None,
    )
    await _require_same_production_sources(session, run=run, artifact=artifact, grants=grants)
    return artifact
