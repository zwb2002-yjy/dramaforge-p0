"""Approved film speech uses the existing shot voice NodeRun and its original receipt."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import Asset, AssetVersion, Shot
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_facts import ACTIVE_NODE_RUN_STATUSES, IN_FLIGHT_PROVIDER_STATUSES
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGenerationFacts,
)
from app.execution.experiment_nodes import queue_branch_nodes
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.media_egress import media_egress_preview
from app.providers.voice_config import freeze_project_voice
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import media_execution_hash
from app.shared.voice import VoiceCommandSelection


class PlannedVoiceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    stage: Literal["voice"] = "voice"
    execution: PlannedExecution
    origin_execution: PlannedExecution
    shot_id: UUID
    input_shot_version: int = Field(ge=1)
    candidate_node_run_id: UUID
    candidate_input_hash: str
    artifact_id: UUID
    artifact_hash: str


def _stale() -> ConflictError:
    return ConflictError(
        "配音的镜头、角色、对白或批准身份已变化，请重新确认。",
        details={"code": "PLANNED_EXECUTION_STALE"},
    )


async def preview_film_voice(
    session: AsyncSession, *, project: Project,
    generation: CompleteFilmDraftGeneration, shot_id: UUID | None,
    exclude_node_run_id: UUID | None = None,
) -> CompleteFilmGenerationFacts:
    body = generation.execution
    if not isinstance(body, CompleteFilmDraftVoiceExecution) or shot_id is None:
        raise _stale()
    shot = await session.scalar(select(Shot).where(
        Shot.id == shot_id, Shot.project_id == project.id,
    ).with_for_update(read=True))
    if shot is None:
        raise _stale()
    occupied = await session.scalar(select(NodeRun.id).join(
        GraphNode, GraphNode.id == NodeRun.graph_node_id,
    ).outerjoin(ProviderOperation, ProviderOperation.node_run_id == NodeRun.id).where(
        NodeRun.project_id == project.id, GraphNode.node_type == "voice",
        NodeRun.input_snapshot["shot_id"].as_string() == str(shot_id),
        NodeRun.id != exclude_node_run_id,
        or_(
            NodeRun.status.in_(ACTIVE_NODE_RUN_STATUSES),
            ProviderOperation.status.in_({*IN_FLIGHT_PROVIDER_STATUSES, "unknown_submission"}),
        ),
    ).limit(1))
    if occupied is not None:
        raise ConflictError(
            "此镜头仍有待结束或待核对的原配音任务。",
            details={"code": "COMPLETE_FILM_GENERATION_SLOT_OCCUPIED"},
        )
    participants = (shot.director_state or {}).get("production_participations", [])
    if not isinstance(participants, list):
        raise _stale()
    speakers = [item for item in participants if isinstance(item, dict)
                and item.get("dialogue_role") == "speaking"]
    character = await session.scalar(select(AssetVersion.id).join(
        Asset, Asset.id == AssetVersion.asset_id,
    ).where(
        AssetVersion.id == body.speaker_asset_version_id,
        Asset.project_id == project.id, Asset.kind == "character",
    ))
    if character is None or len(speakers) != 1 or speakers[0].get("asset_version_id") != str(
        body.speaker_asset_version_id,
    ):
        raise ValidationAppError("配音须绑定当前镜头唯一说话角色的已采用版本。")
    spec = await freeze_project_voice(
        session, project_id=project.id, director_state=dict(shot.director_state or {}),
        voice_selection=VoiceCommandSelection(
            binding_id=body.requested_binding_id, voice_id=body.voice_id,
            rate_percent=body.rate_percent,
        ),
    )
    if spec.model_id is None or spec.manifest_hash is None or spec.connection_revision_id is None:
        raise _stale()
    egress = await media_egress_preview(
        session, project=project, binding_id=body.requested_binding_id,
        purpose="voice_generation", text_count=1, lock=True,
    )
    if egress.blockers or not egress.source_eligibility.allowed:
        raise ValidationAppError(
            "当前模型或外发策略不允许这次配音。",
            details={"code": egress.blockers[0] if egress.blockers else "SOURCE_USE_BLOCKED"},
        )
    return CompleteFilmGenerationFacts(
        model_id=spec.model_id, model_revision=None,
        binding_id=body.requested_binding_id,
        connection_revision_id=spec.connection_revision_id, credential_revision_id=None,
        manifest_hash=spec.manifest_hash, effective_prompt=body.prompt,
        wire_fingerprint=media_execution_hash({
            "execution": body.model_dump(mode="json"),
            "voice_execution": spec.model_dump(mode="json"),
            "egress": egress.model_dump(mode="json"),
        }),
        egress=egress, voice_execution=spec,
    )


async def queue_film_voice(
    session: AsyncSession, *, scope: PlannedExecution, generation: CompleteFilmDraftGeneration,
    facts: CompleteFilmGenerationFacts, shot_id: UUID, shot_version: int,
    story: dict[str, object],
) -> dict[str, object]:
    body = generation.execution
    if not isinstance(body, CompleteFilmDraftVoiceExecution):
        raise _stale()
    shot = await session.scalar(select(Shot).where(
        Shot.id == shot_id, Shot.project_id == scope.project_id,
    ).with_for_update())
    if shot is None or shot.version != shot_version or shot.dialogue.strip() != body.prompt:
        raise _stale()
    project = await session.get(Project, scope.project_id)
    if project is None or await preview_film_voice(
        session, project=project, generation=generation, shot_id=shot_id,
    ) != facts.model_copy(update={"context_sources": ()}):
        raise _stale()
    # The persisted BusinessFlow attempt owns idempotency and the cumulative operation ceiling.
    # This transaction also commits its NodeRun receipt before any provider dispatch.
    [run_id] = await queue_branch_nodes(
        session, project_id=scope.project_id, shot_id=shot_id, user_id=scope.actor_id,
        node_keys=["voice"], force=True, voice_selection=VoiceCommandSelection(
            binding_id=body.requested_binding_id, voice_id=body.voice_id,
            rate_percent=body.rate_percent,
        ),
    )
    run = await session.get(NodeRun, run_id)
    if run is None or run.input_snapshot.get("voice_execution") != (
        facts.voice_execution.model_dump(mode="json") if facts.voice_execution else None
    ):
        raise _stale()
    run.input_snapshot = {
        **run.input_snapshot, "planned_execution": scope.model_dump(mode="json"),
        "input_shot_version": shot_version, "film_generation": generation.model_dump(mode="json"),
        "egress": facts.egress.model_dump(mode="json"),
    }
    await session.flush()
    return {
        "node_run_id": str(run.id), "execution": scope.model_dump(mode="json"),
        "stage": "voice", "shot_id": str(shot_id), "input_shot_version": shot_version,
        "story": story,
    }


async def observe_film_voice(
    session: AsyncSession, *, scope: PlannedExecution, origin: PlannedExecution,
    shot_id: UUID, shot_version: int, node_run_id: UUID,
) -> PlannedVoiceSelection | None:
    run = await session.scalar(select(NodeRun).where(
        NodeRun.id == node_run_id, NodeRun.project_id == scope.project_id,
    ).with_for_update(read=True).execution_options(populate_existing=True))
    if run is None or not scope.same_run(origin) or (
        run.input_snapshot.get("planned_execution") != origin.model_dump(mode="json")
        or run.input_snapshot.get("shot_id") != str(shot_id)
        or run.input_snapshot.get("input_shot_version") != shot_version
    ):
        raise _stale()
    operation = await session.scalar(select(ProviderOperation).where(
        ProviderOperation.node_run_id == run.id,
    ).order_by(ProviderOperation.attempt_no.desc()).limit(1).with_for_update(read=True))
    if operation is not None and (
        operation.status == "unknown_submission"
        or operation.status == "submission_started" and not operation.provider_operation_id
    ):
        raise ConflictError(
            "原配音提交结果待核对。", details={"code": "PROVIDER_SUBMISSION_UNKNOWN"},
        )
    if run.status in {"queued", "running", "cancel_requested"}:
        return None
    if run.status not in {"completed", "cached", "completed_after_cancel"}:
        raise _stale()
    artifact = await session.scalar(select(Artifact).where(
        Artifact.id == run.result_artifact_id, Artifact.project_id == scope.project_id,
        Artifact.artifact_type == "audio", Artifact.mime_type == "audio/wav",
        Artifact.storage_state == "available", Artifact.deleted_at.is_(None),
        Artifact.byte_size > 0, Artifact.duration_seconds > 0,
    ).with_for_update(read=True))
    node = await session.get(GraphNode, run.graph_node_id)
    if (
        artifact is None or node is None or node.node_type != "voice"
        or operation is None or operation.status != "succeeded"
        or operation.operation_kind != "voice.generate"
        or operation.response_summary.get("voice_execution")
        != run.input_snapshot.get("voice_execution")
        or artifact.produced_by_run_id not in {run.id, run.reused_from_run_id}
        or run.output_summary.get("artifact_id") != str(artifact.id)
        or run.output_summary.get("content_hash") != artifact.content_hash
    ):
        raise _stale()
    return PlannedVoiceSelection(
        execution=scope, origin_execution=origin, shot_id=shot_id,
        input_shot_version=shot_version, candidate_node_run_id=run.id,
        candidate_input_hash=run.input_hash, artifact_id=artifact.id,
        artifact_hash=artifact.content_hash,
    )


async def require_film_voice(session: AsyncSession, evidence: PlannedVoiceSelection) -> None:
    current = await observe_film_voice(
        session, scope=evidence.execution, origin=evidence.origin_execution,
        shot_id=evidence.shot_id, shot_version=evidence.input_shot_version,
        node_run_id=evidence.candidate_node_run_id,
    )
    if current != evidence:
        raise _stale()
