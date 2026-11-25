"""Record the actual production inputs and verify the original output's source edges."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.source_use_models import ArtifactSourceUse, SourceUseRevision, SourceUseSubject
from app.execution.artifact_lineage import get_or_create_artifact
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.providers.execution_identity import ExecutionIdentityReference
from app.shared.errors import ValidationAppError
from app.storage.minio_store import StoredObject

PRODUCTION_SOURCE_GRANTS = "production_source_evidence"
_COMPLETED = ("completed", "completed_after_cancel")
_GENERATION_OPERATIONS = {"keyframe": "keyframe.generate", "video": "video.generate"}
_MAX_INPUTS = 1000


class ProductionSourceGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    role: str = Field(min_length=1, max_length=80)
    input_role: str = Field(min_length=1, max_length=40)
    source_revisions: dict[UUID, UUID] = Field(max_length=1024)
    segment_run_id: UUID | None = None


_GRANTS = TypeAdapter(list[ProductionSourceGrant])
_REFERENCES = TypeAdapter(list[ExecutionIdentityReference])


def _denied() -> ValidationAppError:
    return ValidationAppError(
        "生产产物的来源证据不完整",
        details={"code": "PRODUCTION_SOURCE_EVIDENCE_INVALID"},
    )


def serialized_grants(grants: Sequence[ProductionSourceGrant]) -> list[dict[str, Any]]:
    return [grant.model_dump(mode="json", exclude_none=True) for grant in grants]


def _load_grants(raw: object) -> list[ProductionSourceGrant]:
    if not isinstance(raw, list) or len(raw) > _MAX_INPUTS:
        raise _denied()
    try:
        return _GRANTS.validate_python(raw)
    except ValidationError as exc:
        raise _denied() from exc


def _references(raw: object) -> list[ExecutionIdentityReference]:
    if not isinstance(raw, list) or len(raw) > _MAX_INPUTS:
        raise _denied()
    try:
        return _REFERENCES.validate_python(raw)
    except ValidationError as exc:
        raise _denied() from exc


def _bind_references(
    references: Sequence[ExecutionIdentityReference],
    grants: Sequence[ProductionSourceGrant],
) -> bool:
    return len(references) == len(grants) and all(
        grant.artifact_id == ref.artifact_id
        and grant.content_hash == ref.fingerprint
        and grant.role == ref.role
        and grant.input_role == f"reference:{index}"
        and grant.segment_run_id is None
        for index, (ref, grant) in enumerate(zip(references, grants, strict=True))
    )


async def freeze_media_production_sources(
    session: AsyncSession,
    *,
    project_id: UUID,
    references: Sequence[ExecutionIdentityReference],
    allow_undeclared: bool,
) -> list[dict[str, Any]]:
    """Freeze source revisions while the caller holds the production admission lock."""
    from app.assets.source_use import vision_source_revisions

    artifact_ids = {ref.artifact_id for ref in references}
    if not artifact_ids:
        return []
    if len(references) > _MAX_INPUTS:
        raise _denied()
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
        raise _denied()
    verified = await read_verified_production_sources(session, project_id, artifact_ids)
    if set(verified) != artifact_ids:
        raise _denied()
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
            raise _denied()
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
    if not _bind_references(references, grants) or any(
        media[ref.artifact_id].mime_type != ref.mime_type for ref in references
    ):
        raise _denied()
    return serialized_grants(grants)


def media_completion_grants(
    run: NodeRun, operation: ProviderOperation
) -> list[ProductionSourceGrant]:
    """Read persisted admission evidence, including when settling an original remote result."""
    if PRODUCTION_SOURCE_GRANTS not in run.input_snapshot and (
        PRODUCTION_SOURCE_GRANTS not in operation.request_summary
    ):
        # Historical submissions may still settle their original result.
        return []
    raw = run.input_snapshot.get(PRODUCTION_SOURCE_GRANTS)
    if raw != operation.request_summary.get(PRODUCTION_SOURCE_GRANTS):
        raise _denied()
    identity = run.input_snapshot.get("execution_identity")
    if not isinstance(identity, dict):
        raise _denied()
    grants = _load_grants(raw)
    if not _bind_references(_references(identity.get("resolved_references")), grants):
        raise _denied()
    return grants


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
        raise _denied()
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
        raise _denied()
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
        raise _denied()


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


def _matching_segments(run: NodeRun, grants: list[ProductionSourceGrant]) -> bool:
    runs = run.input_snapshot.get("segment_run_ids")
    outputs = run.output_summary.get("segments")
    if (
        not isinstance(runs, list)
        or not isinstance(outputs, list)
        or not 2 <= len(grants) == len(runs) == len(outputs) <= _MAX_INPUTS
        or len(set(str(item) for item in runs)) != len(runs)
        or run.input_snapshot.get("segment_count") != len(grants)
        or run.output_summary.get("segment_count") != len(grants)
    ):
        return False
    return all(
        grant.segment_run_id is not None
        and grant.input_role == f"segment:{index}"
        and grant.role == "voice_segment"
        and runs[index] == str(grant.segment_run_id)
        and outputs[index]
        == {
            "node_run_id": str(grant.segment_run_id),
            "artifact_id": str(grant.artifact_id),
            "content_hash": grant.content_hash,
        }
        for index, grant in enumerate(grants)
    )


async def _verify_segments(
    session: AsyncSession,
    run: NodeRun,
    grants: list[ProductionSourceGrant],
) -> bool:
    # Check the actual required edges, selected attempts and original cached producers.
    from app.execution.models import GraphEdge

    ids = [grant.segment_run_id for grant in grants]
    rows = (
        await session.execute(
            select(NodeRun, Artifact)
            .join(
                Artifact,
                Artifact.id == NodeRun.result_artifact_id,
            )
            .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
            .join(
                GraphEdge,
                GraphEdge.upstream_node_id == GraphNode.id,
            )
            .where(
                NodeRun.id.in_(ids),
                NodeRun.project_id == run.project_id,
                NodeRun.graph_version_id == run.graph_version_id,
                GraphNode.node_type == "voice",
                GraphEdge.graph_version_id == run.graph_version_id,
                GraphEdge.downstream_node_id == run.graph_node_id,
                GraphEdge.required.is_(True),
                Artifact.project_id == run.project_id,
                Artifact.artifact_type == "audio",
                Artifact.storage_state == "available",
                Artifact.deleted_at.is_(None),
            )
        )
    ).all()
    segments = {segment.id: (segment, artifact) for segment, artifact in rows}
    if set(segments) != set(ids):
        return False
    original_ids = {artifact.produced_by_run_id for _, artifact in rows}
    originals = {
        original.id: original
        for original in await session.scalars(
            select(NodeRun).where(
                NodeRun.project_id == run.project_id,
                NodeRun.id.in_(original_ids),
                NodeRun.status.in_(_COMPLETED),
            )
        )
    }
    for index, grant in enumerate(grants):
        assert grant.segment_run_id is not None
        segment, artifact = segments[grant.segment_run_id]
        origin = originals.get(artifact.produced_by_run_id) if artifact.produced_by_run_id else None
        if (
            origin is None
            or origin.result_artifact_id != artifact.id
            or origin.output_summary.get("artifact_id") != str(artifact.id)
            or origin.output_summary.get("content_hash") != artifact.content_hash
            or artifact.id != grant.artifact_id
            or artifact.content_hash != grant.content_hash
            or segment.input_snapshot.get("segment_index") != index
            or segment.input_snapshot.get("target") != run.input_snapshot.get("target")
            or segment.input_snapshot.get("plan_fingerprint")
            != run.input_snapshot.get("plan_fingerprint")
            or not (
                segment.status in _COMPLETED
                and artifact.produced_by_run_id == segment.id
                or segment.status == "cached"
                and segment.reused_from_run_id is not None
                and artifact.produced_by_run_id == segment.reused_from_run_id
            )
        ):
            return False
    return True


async def read_verified_production_sources(
    session: AsyncSession,
    project_id: UUID,
    artifact_ids: Collection[UUID],
) -> dict[UUID, tuple[UUID, ...]]:
    """Return matched production inputs. An omitted output has incomplete origin evidence."""
    from app.assets.from_artifact_service import _freezes_generated_model

    if not artifact_ids:
        return {}
    rows = (
        await session.execute(
            select(Artifact, NodeRun, GraphNode.node_type, ProviderOperation)
            .outerjoin(
                NodeRun,
                (NodeRun.id == Artifact.produced_by_run_id) & (NodeRun.project_id == project_id),
            )
            .outerjoin(
                GraphNode,
                (GraphNode.id == NodeRun.graph_node_id)
                & (GraphNode.graph_version_id == NodeRun.graph_version_id),
            )
            .outerjoin(
                ProviderOperation,
                (ProviderOperation.node_run_id == NodeRun.id)
                & (ProviderOperation.attempt_no == NodeRun.attempt_no)
                & (ProviderOperation.purpose == "primary"),
            )
            .where(Artifact.project_id == project_id, Artifact.id.in_(artifact_ids))
            .execution_options(populate_existing=True)
        )
    ).all()
    result: dict[UUID, tuple[UUID, ...]] = {}
    expected: dict[UUID, tuple[UUID, list[ProductionSourceGrant]]] = {}
    for artifact, run, node_type, operation in rows:
        if artifact.produced_by_run_id is None:
            result[artifact.id] = ()
            continue
        if run is None or node_type is None:
            continue
        identity = run.input_snapshot.get("execution_identity")
        is_media_generation = node_type in _GENERATION_OPERATIONS and (
            "execution_identity" in run.input_snapshot or operation is not None
        )
        if not is_media_generation and node_type != "voice_concat":
            result[artifact.id] = ()
            continue
        if (
            run.status not in _COMPLETED
            or run.result_artifact_id != artifact.id
            or run.output_summary.get("artifact_id") != str(artifact.id)
            or run.output_summary.get("content_hash") != artifact.content_hash
        ):
            continue
        try:
            if node_type == "voice_concat":
                grants = _load_grants(run.input_snapshot.get(PRODUCTION_SOURCE_GRANTS))
                if not _matching_segments(run, grants) or not await _verify_segments(
                    session, run, grants
                ):
                    continue
            else:
                if (
                    not isinstance(identity, dict)
                    or operation is None
                    or operation.operation_kind != _GENERATION_OPERATIONS[node_type]
                    or operation.status != "succeeded"
                    or operation.completed_at is None
                    or not _freezes_generated_model(artifact, run, operation)
                ):
                    continue
                refs = _references(identity.get("resolved_references"))
                grants = media_completion_grants(run, operation)
                if not _bind_references(refs, grants):
                    continue
        except ValidationAppError:
            continue
        expected[artifact.id] = (run.id, grants)
    if not expected:
        return result

    input_ids = {grant.artifact_id for _, grants in expected.values() for grant in grants}
    input_hashes: dict[UUID, str] = (
        dict(
            (
                await session.execute(
                    select(Artifact.id, Artifact.content_hash).where(
                        Artifact.project_id == project_id,
                        Artifact.id.in_(input_ids),
                        Artifact.storage_state == "available",
                        Artifact.deleted_at.is_(None),
                    )
                )
            )
            .tuples()
            .all()
        )
        if input_ids
        else {}
    )

    # The recorded edge set must be exactly the one committed with this original result.
    edges = (
        await session.execute(
            select(
                ArtifactSourceUse.artifact_id,
                ArtifactSourceUse.consumer_node_run_id,
                ArtifactSourceUse.input_role,
                ArtifactSourceUse.source_subject_id,
                ArtifactSourceUse.source_revision_id,
                ArtifactSourceUse.source_project_id,
                ArtifactSourceUse.source_access_kind,
            )
            .where(
                ArtifactSourceUse.project_id == project_id,
                ArtifactSourceUse.artifact_id.in_(expected),
            )
            .limit(1025)
        )
    ).all()
    if len(edges) > 1024:
        return result
    actual: dict[UUID, set[tuple[UUID, str, UUID, UUID, UUID, str]]] = {}
    for artifact_id, consumer, role, subject, revision, source_project, kind in edges:
        actual.setdefault(artifact_id, set()).add(
            (consumer, role, subject, revision, source_project, kind)
        )
    for artifact_id, (producer_id, grants) in expected.items():
        wanted = {
            (producer_id, grant.input_role, subject_id, revision_id, project_id, "private")
            for grant in grants
            for subject_id, revision_id in grant.source_revisions.items()
        }
        if actual.get(artifact_id, set()) == wanted and all(
            grant.artifact_id != artifact_id
            and input_hashes.get(grant.artifact_id) == grant.content_hash
            for grant in grants
        ):
            result[artifact_id] = tuple(dict.fromkeys(grant.artifact_id for grant in grants))
    return result
