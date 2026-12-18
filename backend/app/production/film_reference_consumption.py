"""Check original media consumption without granting reuse or reading media bytes."""

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.production_film import CompleteFilmGenerationFacts
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.film_image_references import matches_film_image_references
from app.production.planned_selection import PlannedTechnicalSelection
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    media_completion_grants,
    media_context_completion_evidence,
)


async def proved_film_image_consumption(
    session: AsyncSession,
    *,
    selection: dict[str, object],
    generation_receipt: dict[str, object],
    facts: CompleteFilmGenerationFacts,
    episode_number: int,
    generation_key: str,
) -> bool:
    """Demand the selected candidate, its own result and its own successful operation."""
    if not facts.pinned_image_references or not facts.wire_fingerprint:
        return False
    try:
        selected = PlannedTechnicalSelection.model_validate(selection)
    except ValidationError:
        return False
    origin = selected.origin_execution
    if (
        selected.stage != "video" or not selected.execution.same_run(origin)
        or generation_receipt.get("execution") != origin.model_dump(mode="json")
        or generation_receipt.get("node_run_id") != str(selected.candidate_node_run_id)
        or generation_receipt.get("shot_id") != str(selected.shot_id)
        or generation_receipt.get("input_shot_version") != selected.input_shot_version
        or generation_receipt.get("stage") != "video"
    ):
        return False
    row = (await session.execute(
        select(NodeRun, ProviderOperation, Artifact.content_hash)
        .join(ProviderOperation, ProviderOperation.node_run_id == NodeRun.id)
        .join(Artifact, Artifact.id == NodeRun.result_artifact_id)
        .where(
            NodeRun.project_id == origin.project_id,
            NodeRun.created_by == origin.actor_id,
            NodeRun.id == selected.candidate_node_run_id,
            NodeRun.input_hash == selected.candidate_input_hash,
            NodeRun.result_artifact_id == selected.artifact_id,
            NodeRun.status == "completed",
            ProviderOperation.attempt_no == NodeRun.attempt_no,
            ProviderOperation.purpose == "primary",
            ProviderOperation.operation_kind == "video.generate",
            ProviderOperation.status == "succeeded",
            ProviderOperation.completed_at.is_not(None),
            Artifact.project_id == origin.project_id,
            Artifact.artifact_type == "video",
        )
        .execution_options(populate_existing=True)
    )).one_or_none()
    if row is None:
        return False
    run, operation, result_hash = row
    snapshot = run.input_snapshot
    request = operation.request_summary
    if not all(isinstance(item, dict) for item in (snapshot, request, run.output_summary)):
        return False
    if (
        result_hash != selected.artifact_hash
        or run.output_summary.get("artifact_id") != str(selected.artifact_id)
        or run.output_summary.get("content_hash") != selected.artifact_hash
        or snapshot.get("planned_execution") != origin.model_dump(mode="json")
        or snapshot.get("shot_id") != str(selected.shot_id)
        or snapshot.get("confirmed_compiler_wire_fingerprint") != facts.wire_fingerprint
        or not matches_film_image_references(
            snapshot.get("workbench_plan"), facts.pinned_image_references,
        )
        or request.get("execution_identity") != snapshot.get("execution_identity")
        or operation.model_binding_id != facts.binding_id
        or operation.provider_connection_revision_id != facts.connection_revision_id
        or operation.credential_revision_id != facts.credential_revision_id
        or operation.capability_manifest_hash != facts.manifest_hash
        or request.get("egress_admission") != facts.egress.model_dump(mode="json")
    ):
        return False
    try:
        grants = media_completion_grants(snapshot, request)
        context = media_context_completion_evidence(snapshot, request, node_run_id=run.id)
    except ValidationAppError:
        return False
    return (
        context is not None
        and context.episode_number == episode_number and context.generation_key == generation_key
        and [(grant.artifact_id, grant.content_hash, grant.role) for grant in grants]
        == [(pin.artifact_id, pin.fingerprint, "reference_image")
            for pin in facts.pinned_image_references]
    )
