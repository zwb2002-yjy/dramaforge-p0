"""Prepare bounded historical image replays from authorized frozen inputs."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from app.assets.vision_media import VisionFrame, prepare_vision_frame
from app.director.agent_harness import AgentHalt
from app.director.agent_sources import authorized_history_vision_sources
from app.director.text_transport import agent_binding_supports_images
from app.shared.errors import AppError
from app.shared.vision import MAX_VISION_BYTES, MAX_VISION_PARTS, SourceMediaInput
from app.storage.minio_store import get_object_store

if TYPE_CHECKING:
    from app.contracts.agent import AgentMessage
    from app.director.agent_leases import AgentLease
    from app.director.agent_sessions import AgentSessions
    from app.director.agent_sources import AgentSourceBasis
    from app.director.context_assembler import ContextAssembler
    from app.director.text_transport import ResolvedAgentTextModel


type PreparedVision = list[tuple[SourceMediaInput, VisionFrame]]


def retained_history_images(
    messages: list[AgentMessage], frames: dict[UUID, PreparedVision],
) -> dict[UUID, PreparedVision]:
    return {
        key: frames[key]
        for message in messages
        if (key := message.history_vision_turn_id) is not None and key in frames
    }


async def prepare_history_vision(
    sessions: AgentSessions, context: ContextAssembler, *, turn_id: UUID, lease: AgentLease,
    model: ResolvedAgentTextModel, messages: list[AgentMessage], basis: AgentSourceBasis,
    current: PreparedVision | None,
) -> dict[UUID, PreparedVision]:
    recent = [
        message.history_vision_turn_id for message in reversed(messages)
        if message.history_vision_turn_id is not None
    ]
    remaining_parts = MAX_VISION_PARTS - len(current or [])
    remaining_bytes = MAX_VISION_BYTES - sum(len(frame.png) for _, frame in (current or []))
    if not recent or remaining_parts <= 0 or remaining_bytes <= 0:
        return {}
    try:
        async with sessions.transaction() as session:
            turn = await context.guard(session, turn_id, lease)
            if (
                turn.intent_snapshot.get("history_image_replay") is not True
                or model.resolution != turn.model_resolution
                or not agent_binding_supports_images(model.resolution)
                or turn.thread_id is None
            ):
                raise AgentHalt("context_stale")
            project = await sessions.reader(session).project()
            await model.validate_current(session, project=project)
            sources = await authorized_history_vision_sources(
                session, basis=basis, project=project, actor_id=sessions.actor_id,
                thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
                turn_ids=set(recent),
            )
        replay = {}
        for origin in recent:
            parts = sources[origin]
            if len(parts) > remaining_parts:
                continue
            frames = []
            size = 0
            for part, source in parts:
                frame = await prepare_vision_frame(source, part, get_object_store())
                size += len(frame.png)
                if size > remaining_bytes:
                    break
                frames.append((part, frame))
            if frames and len(frames) == len(parts):
                replay[origin] = frames
                remaining_parts -= len(parts)
                remaining_bytes -= size
        return replay
    except AppError as exc:
        raise AgentHalt("context_stale") from exc
