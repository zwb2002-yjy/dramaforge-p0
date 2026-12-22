"""Approved film speech reuses the canonical voice runtime and durable receipts."""

from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import Asset, AssetVersion, Episode, ScriptDocument, Shot
from app.assets.script_import import script_narration_for_episode
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_facts import ACTIVE_NODE_RUN_STATUSES, IN_FLIGHT_PROVIDER_STATUSES
from app.contracts.production_film import (
    CompleteFilmDialogueSpeaker,
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGenerationFacts,
    CompleteFilmNarrationApproval,
    CompleteFilmNarrationExecution,
    CompleteFilmNarrationGeneration,
    FilmNarrationTarget,
)
from app.execution.experiment_nodes import queue_branch_nodes
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.media_egress import media_egress_preview
from app.production.models import GraphVersion, ProductionGraph
from app.production.service import GraphService
from app.providers.voice_config import freeze_project_voice
from app.runtime.scheduler import NodeRunScheduler
from app.shared.enums import GraphStatus
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import media_execution_hash
from app.shared.voice import VoiceCommandSelection


class _VoiceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    stage: Literal["voice"] = "voice"
    execution: PlannedExecution
    origin_execution: PlannedExecution
    candidate_node_run_id: UUID
    candidate_input_hash: str
    artifact_id: UUID
    artifact_hash: str


class PlannedVoiceSelection(_VoiceSelection):
    shot_id: UUID
    input_shot_version: int = Field(ge=1)


class PlannedNarrationSelection(_VoiceSelection):
    narration_target: FilmNarrationTarget


type FilmVoiceSelection = PlannedVoiceSelection | PlannedNarrationSelection

_NARRATION_GRAPH = "complete-film-narration-v1"
_NARRATION_DEFINITION: dict[str, object] = {
    "nodes": [{"key": "voice", "type": "voice", "cacheable": False}],
    "edges": [],
}


def read_film_voice_selection(raw: object) -> FilmVoiceSelection:
    if isinstance(raw, dict) and "narration_target" in raw:
        return PlannedNarrationSelection.model_validate(raw)
    return PlannedVoiceSelection.model_validate(raw)


def _narration_stale() -> ConflictError:
    return ConflictError(
        "旁白的剧本段、音轨或批准身份已变化，请重新确认。",
        details={"code": "PLANNED_EXECUTION_STALE"},
    )


def _stale() -> ConflictError:
    return ConflictError(
        "配音的镜头、角色、对白或批准身份已变化，请重新确认。",
        details={"code": "PLANNED_EXECUTION_STALE"},
    )


async def read_dialogue_speakers(
    session: AsyncSession, *, project_id: UUID, version_ids: set[UUID], lock: bool = False,
) -> dict[UUID, CompleteFilmDialogueSpeaker]:
    if not version_ids:
        return {}
    query = select(AssetVersion).join(Asset, Asset.id == AssetVersion.asset_id).where(
        AssetVersion.project_id == project_id, Asset.project_id == project_id,
        AssetVersion.id.in_(version_ids), AssetVersion.kind == "character",
        Asset.kind == "character", Asset.status != "recycled",
        # Historical means formerly Formal, not an unadopted candidate.
        AssetVersion.status.in_(("formal", "historical")),
    ).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True, of=(Asset, AssetVersion))
    return {
        version.id: CompleteFilmDialogueSpeaker(
            asset_id=version.asset_id, asset_version_id=version.id,
            version_number=version.version_number, display_name=version.name,
        )
        for version in await session.scalars(query)
    }


async def saved_shot_dialogue_speaker(
    session: AsyncSession, shot: Shot, *, lock: bool = False,
) -> CompleteFilmDialogueSpeaker | None:
    participants = (shot.director_state or {}).get("production_participations", [])
    if not isinstance(participants, list) or any(
        not isinstance(item, dict) for item in participants
    ):
        return None
    speakers = [item for item in participants if item.get("dialogue_role") == "speaking"]
    if len(speakers) != 1:
        return None
    raw_version, raw_asset = speakers[0].get("asset_version_id"), speakers[0].get("asset_id")
    if not isinstance(raw_version, str) or not isinstance(raw_asset, str):
        return None
    try:
        version_id, asset_id = UUID(raw_version), UUID(raw_asset)
    except ValueError:
        return None
    observed = (await read_dialogue_speakers(
        session, project_id=shot.project_id, version_ids={version_id}, lock=lock,
    )).get(version_id)
    return observed if observed is not None and observed.asset_id == asset_id else None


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
    speaker = await saved_shot_dialogue_speaker(session, shot, lock=True)
    if speaker is None or speaker.asset_version_id != body.speaker_asset_version_id:
        raise ValidationAppError(
            "这段对白需要该镜头已保存且唯一的说话角色及其已采用版本；请先确认谁说这句。",
            details={"code": "COMPLETE_FILM_DIALOGUE_SPEAKER_UNAVAILABLE"},
        )
    return await _freeze_voice_facts(
        session, project=project, body=body, director_state=dict(shot.director_state or {}),
    )


async def preview_film_narration(
    session: AsyncSession, *, project: Project, generation: CompleteFilmNarrationGeneration,
    approval: CompleteFilmNarrationApproval,
) -> CompleteFilmGenerationFacts:
    if (
        approval.segment_key != generation.key
        or not _matches_narration_text(approval, generation.execution)
    ):
        raise _narration_stale()
    return await _freeze_voice_facts(
        session, project=project, body=generation.execution, director_state={},
        approval=approval,
    )


def _matches_narration_text(
    approval: CompleteFilmNarrationApproval, body: CompleteFilmNarrationExecution,
) -> bool:
    return (
        approval.text_hash == sha256(body.prompt.encode("utf-8")).hexdigest()
        and approval.language == body.language
    )


async def _freeze_voice_facts(
    session: AsyncSession, *, project: Project,
    body: CompleteFilmDraftVoiceExecution | CompleteFilmNarrationExecution,
    director_state: Mapping[str, object], approval: CompleteFilmNarrationApproval | None = None,
) -> CompleteFilmGenerationFacts:
    spec = await freeze_project_voice(
        session, project_id=project.id, director_state=director_state,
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
            **({"narration_scope": approval.model_dump(mode="json")} if approval else {}),
        }),
        egress=egress, voice_execution=spec, narration_scope=approval,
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


async def _observe_film_voice_artifact(
    session: AsyncSession, *, scope: PlannedExecution, origin: PlannedExecution,
    node_run_id: UUID, snapshot_fields: dict[str, object],
    stale: Callable[[], ConflictError],
) -> tuple[NodeRun, Artifact] | None:
    run = await session.scalar(select(NodeRun).where(
        NodeRun.id == node_run_id, NodeRun.project_id == scope.project_id,
    ).with_for_update(read=True).execution_options(populate_existing=True))
    if run is None or not scope.same_run(origin) or (
        run.input_snapshot.get("planned_execution") != origin.model_dump(mode="json")
        or any(run.input_snapshot.get(key) != value for key, value in snapshot_fields.items())
    ):
        raise stale()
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
        raise stale()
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
        raise stale()
    return run, artifact


async def observe_film_voice(
    session: AsyncSession, *, scope: PlannedExecution, origin: PlannedExecution,
    shot_id: UUID, shot_version: int, node_run_id: UUID,
) -> PlannedVoiceSelection | None:
    observed = await _observe_film_voice_artifact(
        session, scope=scope, origin=origin, node_run_id=node_run_id,
        snapshot_fields={"shot_id": str(shot_id), "input_shot_version": shot_version}, stale=_stale,
    )
    if observed is None:
        return None
    run, artifact = observed
    return PlannedVoiceSelection(
        execution=scope, origin_execution=origin, shot_id=shot_id,
        input_shot_version=shot_version, candidate_node_run_id=run.id,
        candidate_input_hash=run.input_hash, artifact_id=artifact.id,
        artifact_hash=artifact.content_hash,
    )


async def require_film_voice(session: AsyncSession, evidence: FilmVoiceSelection) -> None:
    if isinstance(evidence, PlannedNarrationSelection):
        narration = await observe_film_narration(
            session, scope=evidence.execution, origin=evidence.origin_execution,
            target=evidence.narration_target, node_run_id=evidence.candidate_node_run_id,
        )
        if narration != evidence:
            raise _narration_stale()
        return
    current = await observe_film_voice(
        session, scope=evidence.execution, origin=evidence.origin_execution,
        shot_id=evidence.shot_id, shot_version=evidence.input_shot_version,
        node_run_id=evidence.candidate_node_run_id,
    )
    if current != evidence:
        raise _stale()


async def _require_adopted_narration(
    session: AsyncSession, *, project_id: UUID, target: FilmNarrationTarget,
    lock_episode: bool = False,
) -> None:
    episode = await session.scalar(select(Episode.id).where(
        Episode.id == target.episode_id, Episode.project_id == project_id,
        Episode.episode_number == target.approval.episode_number,
    ).with_for_update(read=not lock_episode))
    document = await session.scalar(select(ScriptDocument).where(
        ScriptDocument.id == target.script_document_id, ScriptDocument.project_id == project_id,
    ).with_for_update(read=True).execution_options(populate_existing=True))
    if (
        episode is None or document is None or document.version != target.script_version
        or document.content_hash != target.story_hash
        or sha256(document.raw_text.encode("utf-8")).hexdigest() != target.story_hash
    ):
        raise _narration_stale()
    text = script_narration_for_episode(
        document.raw_text, target.approval.episode_number,
    ).get(target.approval.segment_key)
    if text is None or sha256(text.encode("utf-8")).hexdigest() != target.approval.text_hash:
        raise _narration_stale()


async def resolve_film_narration_target(
    session: AsyncSession, *, project_id: UUID, story: dict[str, object],
    approval: CompleteFilmNarrationApproval, lock_episode: bool = False,
) -> FilmNarrationTarget:
    segments = story.get("narration_segments")
    if (
        story.get("episode_number") != approval.episode_number
        or not isinstance(segments, dict)
        or segments.get(approval.segment_key) != approval.text_hash
    ):
        raise _narration_stale()
    try:
        target = FilmNarrationTarget.model_validate({
            "episode_id": story.get("episode_id"),
            "script_document_id": story.get("script_document_id"),
            "script_version": story.get("script_version"),
            "story_hash": story.get("story_hash"),
            "approval": approval,
        })
    except ValidationError as exc:
        raise _narration_stale() from exc
    await _require_adopted_narration(
        session, project_id=project_id, target=target, lock_episode=lock_episode,
    )
    return target


async def _require_narration_graph(
    session: AsyncSession, *, run: NodeRun, target: FilmNarrationTarget,
) -> None:
    graph = await session.scalar(select(ProductionGraph.id).join(
        GraphVersion, GraphVersion.graph_id == ProductionGraph.id,
    ).join(GraphNode, GraphNode.graph_version_id == GraphVersion.id).where(
        GraphNode.id == run.graph_node_id, GraphNode.node_key == "voice",
        GraphNode.node_type == "voice", GraphVersion.id == run.graph_version_id,
        ProductionGraph.project_id == run.project_id, ProductionGraph.scope_type == "episode",
        ProductionGraph.scope_entity_id == target.episode_id,
        ProductionGraph.template_key == _NARRATION_GRAPH,
    ).with_for_update(read=True))
    if graph is None or "shot_id" in run.input_snapshot:
        raise _narration_stale()


async def _require_narration_slot_open(
    session: AsyncSession, *, project_id: UUID, target: FilmNarrationTarget,
    exclude_node_run_id: UUID | None = None,
) -> None:
    match = NodeRun.input_snapshot["narration_target"]
    occupied = await session.scalar(select(NodeRun.id).outerjoin(
        ProviderOperation, ProviderOperation.node_run_id == NodeRun.id,
    ).where(
        NodeRun.project_id == project_id, NodeRun.id != exclude_node_run_id,
        match["episode_id"].as_string() == str(target.episode_id),
        match["approval"]["segment_key"].as_string() == target.approval.segment_key,
        or_(
            NodeRun.status.in_(ACTIVE_NODE_RUN_STATUSES),
            ProviderOperation.status.in_({*IN_FLIGHT_PROVIDER_STATUSES, "unknown_submission"}),
        ),
    ).limit(1))
    if occupied is not None:
        raise ConflictError(
            "此旁白段仍有待结束或待核对的原任务。",
            details={"code": "COMPLETE_FILM_GENERATION_SLOT_OCCUPIED"},
        )


async def queue_film_narration(
    session: AsyncSession, *, project: Project, scope: PlannedExecution,
    generation: CompleteFilmNarrationGeneration, facts: CompleteFilmGenerationFacts,
    story: dict[str, object],
) -> dict[str, object]:
    approval = facts.narration_scope
    if approval is None or facts.voice_execution is None or project.id != scope.project_id:
        raise _narration_stale()
    target = await resolve_film_narration_target(
        session, project_id=scope.project_id, story=story, approval=approval, lock_episode=True,
    )
    current = await preview_film_narration(
        session, project=project, generation=generation, approval=approval,
    )
    if current != facts.model_copy(update={"context_sources": ()}):
        raise _narration_stale()
    snapshot = {
        "episode_id": str(target.episode_id), "stage": "voice", "node_key": "voice",
        "narration_target": target.model_dump(mode="json"),
        "prompt": generation.execution.prompt,
        "planned_execution": scope.model_dump(mode="json"),
        "film_generation": generation.model_dump(mode="json"),
        "voice_execution": facts.voice_execution.model_dump(mode="json"),
        "egress": facts.egress.model_dump(mode="json"),
    }
    key = f"film-narration:{media_execution_hash(scope.model_dump(mode='json'))}"
    expected_hash = media_execution_hash(snapshot)
    run = await session.scalar(select(NodeRun).where(
        NodeRun.project_id == scope.project_id, NodeRun.idempotency_key == key,
    ).with_for_update(read=True))
    if run is not None:
        if run.input_hash != expected_hash or run.created_by != scope.actor_id or any(
            run.input_snapshot.get(field) != value for field, value in snapshot.items()
        ):
            raise _narration_stale()
        await _require_narration_graph(session, run=run, target=target)
    else:
        await _require_narration_slot_open(session, project_id=scope.project_id, target=target)
        graphs = GraphService(session)
        graph = await session.scalar(select(ProductionGraph).where(
            ProductionGraph.project_id == scope.project_id,
            ProductionGraph.scope_type == "episode",
            ProductionGraph.scope_entity_id == target.episode_id,
        ).with_for_update())
        if graph is None:
            graph = await graphs.create_graph(
                project_id=scope.project_id, scope_type="episode",
                scope_entity_id=target.episode_id,
                template_key=_NARRATION_GRAPH, created_by=scope.actor_id,
                definition=_NARRATION_DEFINITION,
            )
        if graph.template_key != _NARRATION_GRAPH or graph.current_version_id is None:
            raise _narration_stale()
        materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
        version = materialized.version
        if version.definition != _NARRATION_DEFINITION:
            raise _narration_stale()
        if version.status == GraphStatus.DRAFT.value:
            version = await graphs.publish(version_id=version.id, published_by=scope.actor_id)
        if version.status != GraphStatus.PUBLISHED.value:
            raise _narration_stale()
        node = materialized.nodes["voice"]
        current_attempt = await session.scalar(select(func.max(NodeRun.attempt_no)).where(
            NodeRun.graph_node_id == node.id,
        ))
        run = NodeRun(
            project_id=scope.project_id, created_by=scope.actor_id, graph_version_id=version.id,
            graph_node_id=node.id, attempt_no=(current_attempt or 0) + 1, status="queued",
            idempotency_key=key, input_hash=expected_hash, input_snapshot=snapshot,
        )
        session.add(run)
        await session.flush()
        await NodeRunScheduler(session).stage_node_run_enqueue(run)
    return {
        "node_run_id": str(run.id), "execution": scope.model_dump(mode="json"), "stage": "voice",
        "narration_target": target.model_dump(mode="json"), "story": story,
    }


async def require_film_narration_dispatch(
    session: AsyncSession, *, project: Project, run: NodeRun,
    generation: CompleteFilmNarrationGeneration, facts: CompleteFilmGenerationFacts,
    story: dict[str, object], receipt: dict[str, object],
) -> None:
    approval = facts.narration_scope
    if approval is None or facts.voice_execution is None:
        raise _narration_stale()
    target = await resolve_film_narration_target(
        session, project_id=project.id, story=story, approval=approval,
    )
    expected = target.model_dump(mode="json")
    snapshot = run.input_snapshot
    if (
        receipt.get("narration_target") != expected or receipt.get("stage") != "voice"
        or snapshot.get("narration_target") != expected
        or snapshot.get("episode_id") != str(target.episode_id)
        or snapshot.get("film_generation") != generation.model_dump(mode="json")
        or snapshot.get("prompt") != generation.execution.prompt
        or snapshot.get("voice_execution") != facts.voice_execution.model_dump(mode="json")
        or snapshot.get("egress") != facts.egress.model_dump(mode="json")
    ):
        raise _narration_stale()
    await _require_narration_graph(session, run=run, target=target)
    await _require_narration_slot_open(
        session, project_id=project.id, target=target, exclude_node_run_id=run.id,
    )
    current = await preview_film_narration(
        session, project=project, generation=generation, approval=approval,
    )
    if current != facts.model_copy(update={"context_sources": ()}):
        raise _narration_stale()


async def observe_film_narration(
    session: AsyncSession, *, scope: PlannedExecution, origin: PlannedExecution,
    target: FilmNarrationTarget, node_run_id: UUID,
) -> PlannedNarrationSelection | None:
    await _require_adopted_narration(session, project_id=scope.project_id, target=target)
    observed = await _observe_film_voice_artifact(
        session, scope=scope, origin=origin, node_run_id=node_run_id,
        snapshot_fields={"narration_target": target.model_dump(mode="json")},
        stale=_narration_stale,
    )
    if observed is None:
        return None
    run, artifact = observed
    await _require_narration_graph(session, run=run, target=target)
    prompt = run.input_snapshot.get("prompt")
    if not isinstance(prompt, str) or sha256(prompt.encode("utf-8")).hexdigest() != (
        target.approval.text_hash
    ):
        raise _narration_stale()
    return PlannedNarrationSelection(
        execution=scope, origin_execution=origin, narration_target=target,
        candidate_node_run_id=run.id, candidate_input_hash=run.input_hash,
        artifact_id=artifact.id, artifact_hash=artifact.content_hash,
    )
