"""Complete the same derived-source edges for each local film deliverable."""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.source_use_models import ArtifactSourceUse
from app.contracts.render_context import RenderContextSourceEvidence
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    RENDER_CONTEXT_SOURCE_EVIDENCE,
    ContextSourceEdge,
    context_source_edges,
)


def _denied() -> ValidationAppError:
    return ValidationAppError(
        "本地成片的派生来源回执不一致。", details={"code": "RENDER_CONTEXT_SOURCE_CHANGED"},
    )


def read_render_context(
    run: NodeRun, operation: ProviderOperation | None = None,
) -> RenderContextSourceEvidence | None:
    snapshot = run.input_snapshot or {}
    raw = snapshot.get(RENDER_CONTEXT_SOURCE_EVIDENCE)
    if operation is not None and (
        operation.node_run_id != run.id
        or (operation.request_summary or {}).get(RENDER_CONTEXT_SOURCE_EVIDENCE) != raw
    ):
        raise _denied()
    if raw is None:
        return None
    try:
        evidence = RenderContextSourceEvidence.model_validate(raw)
    except ValidationError as exc:
        raise _denied() from exc
    if (
        evidence.project_id != run.project_id or evidence.actor_id != run.created_by
        or (evidence.execution.model_dump(mode="json") if evidence.execution else None)
        != snapshot.get("planned_execution")
        or str(evidence.edit_session_id) != snapshot.get("edit_session_id")
        or evidence.timeline_version != snapshot.get("timeline_version")
        or evidence.timeline_hash != snapshot.get("timeline_hash")
    ):
        raise _denied()
    return evidence


async def complete_render_context_grants(
    session: AsyncSession, *, run: NodeRun, operation: ProviderOperation, artifact: Artifact,
) -> None:
    """Keep immutable source evidence on a new result, or compare before byte reuse."""
    current = read_render_context(run, operation)
    if artifact.project_id != run.project_id:
        raise _denied()
    if artifact.produced_by_run_id == run.id and current is None:
        return
    original = current
    if artifact.produced_by_run_id != run.id:
        producer = (
            await session.get(NodeRun, artifact.produced_by_run_id)
            if artifact.produced_by_run_id is not None else None
        )
        if producer is not None and producer.project_id != run.project_id:
            raise _denied()
        original = read_render_context(producer) if producer is not None else None
        if current is None and original is None:
            return
        if (
            producer is None or current is None or original is None
            or current.source_basis_hash != original.source_basis_hash
            or current.grants != original.grants
        ):
            raise _denied()
        marker = await session.scalar(select(ProviderOperation).where(
            ProviderOperation.node_run_id == producer.id,
            ProviderOperation.operation_kind.in_(("final_film.compose", "edit_session.compose")),
            ProviderOperation.status == "succeeded",
        ).order_by(ProviderOperation.attempt_no.desc()).limit(1))
        if marker is None or read_render_context(producer, marker) != original:
            raise _denied()
    assert original is not None
    expected = context_source_edges(original.grants, project_id=run.project_id)
    existing = list(await session.scalars(select(ArtifactSourceUse).where(
        ArtifactSourceUse.project_id == run.project_id,
        ArtifactSourceUse.artifact_id == artifact.id,
        ArtifactSourceUse.input_role.like("context:%"),
    )))
    if existing or artifact.produced_by_run_id != run.id:
        actual = {
            (edge.input_role, edge.source_subject_id): (
                edge.source_revision_id, edge.source_project_id,
                edge.source_access_kind, edge.access_basis,
            )
            for edge in existing
            if edge.consumer_node_run_id == artifact.produced_by_run_id
        }
        if actual != expected or len(actual) != len(existing):
            raise _denied()
        return
    _insert_context_edges(session, artifact, run, expected)
    await session.flush()


def _insert_context_edges(
    session: AsyncSession, artifact: Artifact, run: NodeRun,
    edges: dict[tuple[str, UUID], ContextSourceEdge],
) -> None:
    session.add_all([
        ArtifactSourceUse(
            project_id=run.project_id, artifact_id=artifact.id,
            source_subject_id=subject, source_project_id=edge.project_id,
            source_revision_id=edge.revision_id, input_role=role, consumer_node_run_id=run.id,
            source_access_kind=edge.access_kind, access_basis=edge.access_basis,
        )
        for (role, subject), edge in edges.items()
    ])
