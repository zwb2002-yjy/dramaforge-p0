"""Narrow Agent proposals; the harness owns the atomic tool receipt transaction."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import User
from app.assets.agent_read_service import AgentReadService
from app.director.agent_source_basis import AgentSourceBasis
from app.director.assistant_models import DirectorThread
from app.director.complete_film_plan import CompleteFilmPlanInput
from app.director.dialogue_casting import (
    SPEAKER_CHANGE_FIELD,
    ShotSpeakerProposalInput,
    explicit_speaker_instruction,
    plan_speaker_change,
)
from app.director.film_revision import FilmRevisionInput
from app.director.proposal_creation import ProposalItemDraft, create_proposal
from app.director.story_cast_setup import NewStoryRole, StoryCastProposalInput
from app.director.story_proposal import create_story_proposal
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

if TYPE_CHECKING:
    from app.director.agent_tools import ToolContext


class ShotPromptProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shot_id: UUID
    expected_version: int = Field(ge=1, strict=True)
    image_prompt: str | None = Field(default=None, min_length=1, max_length=8000)
    video_prompt: str | None = Field(default=None, min_length=1, max_length=8000)
    rationale: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def exactly_one_prompt(self) -> Self:
        if (self.image_prompt is None) == (self.video_prompt is None):
            raise ValueError("Provide exactly one of image_prompt and video_prompt.")
        prompt = self.image_prompt if self.image_prompt is not None else self.video_prompt
        if not prompt or not prompt.strip() or not self.rationale.strip():
            raise ValueError("Prompt and rationale must not be blank.")
        return self


class AgentProposalRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_ids: list[UUID]
    proposal_item_ids: list[UUID] = Field(default_factory=list)
    target_shot_id: UUID
    status: Literal["pending"] = "pending"
    requires_apply: Literal[True] = True
    observed_versions: dict[str, int]


class DeliveryPlanProposalInput(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"oneOf": [
            {"required": ["complete_film"], "not": {"required": ["revision"]}},
            {"required": ["revision"], "not": {"required": ["complete_film"]}},
        ]},
    )
    complete_film: CompleteFilmPlanInput | None = None
    revision: FilmRevisionInput | None = None
    max_model_calls: int = Field(default=0, strict=True, ge=0, le=0)
    max_tool_calls: int = Field(default=0, strict=True, ge=0, le=0)
    max_provider_calls: int = Field(default=0, strict=True, ge=0, le=1000)

    @model_validator(mode="after")
    def exactly_one_plan_input(self) -> Self:
        if (
            len(self.model_fields_set & {"complete_film", "revision"}) != 1
            or (self.complete_film is None) == (self.revision is None)
        ):
            raise ValueError("Provide one complete film or one scoped revision of a frozen base.")
        return self


class DeliveryPlanProposalRead(BaseModel):
    proposal_ids: list[UUID]
    proposal_item_ids: list[UUID] = Field(default_factory=list)
    master_run_id: UUID
    plan_id: UUID
    status: Literal["pending"] = "pending"
    requires_apply: Literal[True] = True
    observed_versions: dict[str, int]


class StoryCastProposalRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_ids: list[UUID]
    proposal_item_ids: list[UUID]
    status: Literal["pending"] = "pending"
    requires_apply: Literal[True] = True
    observed_versions: dict[str, int]


async def create_agent_story_cast_proposal(
    session: AsyncSession, *, context: ToolContext, turn: DirectorTurn,
    arguments: dict[str, object], call_id: str, sources: AgentSourceBasis,
) -> StoryCastProposalRead:
    """One ordinary Director tool receipt; no story, asset or production writes yet."""
    if (
        context.scope_type != "project" or context.scope_entity_id != context.project_id
        or turn.id != context.turn_id or turn.thread_id != context.thread_id
        or turn.actor_id != context.actor_id or turn.project_id != context.project_id
        or turn.master_run_id is None or turn.intent_snapshot.get("intent") != "create_goal"
    ):
        raise ValidationAppError("人物和故事须由当前项目的普通导演目标提出。")
    payload = StoryCastProposalInput.model_validate(arguments)
    if sources.has_sources and any(isinstance(role, NewStoryRole) for role in payload.cast.roles):
        raise ValidationAppError("资料派生角色还不能注册成新的可供 AI 读取的角色卡。")
    project = await AgentReadService(
        session, actor_id=context.actor_id, workspace_id=context.workspace_id,
        project_id=context.project_id,
    ).project()
    actor = await session.get(User, context.actor_id)
    if actor is None:
        raise NotFoundError("Director proposal owner not found")
    digest = sha256(call_id.encode()).hexdigest()[:24]
    result = await create_story_proposal(
        session, project_id=project.id, actor=actor, brief="", filename="导演拟定的人物与故事.md",
        draft_text=payload.story_markdown, story_cast=payload.cast,
        idempotency_key=f"story-cast:{turn.id}:{digest}", expected_thread_id=context.thread_id,
    )
    return StoryCastProposalRead(
        proposal_ids=[result.proposal.id], proposal_item_ids=[item.id for item in result.items],
        observed_versions={f"project:{project.id}": project.version},
    )


async def create_agent_speaker_proposal(
    session: AsyncSession, *, turn: DirectorTurn, context: ToolContext,
    arguments: dict[str, object],
) -> AgentProposalRead:
    """Called only by the existing durable proposal receipt transaction."""
    ShotSpeakerProposalInput.model_validate(arguments)
    raw = turn.request_summary.get("request")
    request = explicit_speaker_instruction(raw) if isinstance(raw, dict) else None
    if (
        not context.dialogue_casting or request is None or turn.turn_kind != "agent"
        or turn.id != context.turn_id or turn.thread_id != context.thread_id
        or turn.project_id != context.project_id or turn.actor_id != context.actor_id
    ):
        raise ValidationAppError("未选择当前对白和角色。", details={"code": "ToolPermissionDenied"})
    reader = AgentReadService(
        session, actor_id=context.actor_id, workspace_id=context.workspace_id,
        project_id=context.project_id,
    )
    project = await reader.project()
    shot = await reader.shot(request.shot_id)
    thread = await session.scalar(select(DirectorThread).where(
        DirectorThread.id == context.thread_id, DirectorThread.project_id == project.id,
        DirectorThread.created_by == context.actor_id,
    ))
    if (
        thread is None or thread.scope_type not in {"project", "scene", "shot"}
        or thread.scope_type != context.scope_type
        or thread.scope_entity_id != context.scope_entity_id
        or (thread.scope_type == "project" and thread.scope_entity_id != project.id)
        or (thread.scope_type == "scene" and thread.scope_entity_id != shot.scene_id)
        or (thread.scope_type == "shot" and thread.scope_entity_id != shot.id)
        or not await reader.asset_is_visible(request.asset_id)
    ):
        raise NotFoundError("未找到此镜头可选的角色。")
    if request.shot_version != shot.version:
        raise ConflictError(
            "镜头已变化，请重新选择说话人。", details={"code": "PROPOSAL_TARGET_CHANGED"},
        )
    change, _ = await plan_speaker_change(
        session, project_id=project.id, shot=shot, asset_id=request.asset_id,
    )
    proposal, items = await create_proposal(
        session, thread=thread, scope_type="shot", scope_entity_id=shot.id,
        created_by=context.actor_id, items=[ProposalItemDraft(
            command="shot.update_director_state", expected_target_version=shot.version,
            payload={
                "shot_id": str(shot.id), SPEAKER_CHANGE_FIELD: change.model_dump(mode="json"),
            },
            rationale="按你的选择调整这句对白的说话人，不改变画面或生成音频。",
        )],
    )
    return AgentProposalRead(
        proposal_ids=[proposal.id], proposal_item_ids=[item.id for item in items],
        target_shot_id=shot.id,
        observed_versions={
            f"project:{project.id}": project.version, f"shot:{shot.id}": shot.version,
        },
    )


async def create_agent_shot_proposal(
    session: AsyncSession,
    *,
    context: ToolContext,
    arguments: dict[str, object],
    call_id: str,
) -> AgentProposalRead:
    """Flush a pending proposal only; do not commit, Apply or execute production.

    Caller MUST hold the Turn lease/lock and atomically store the unique tool
    receipt keyed by turn + call_id with this proposal. A replay reads that
    receipt; it must not call this function again. No parallel proposal journal.
    """
    if not call_id or len(call_id) > 200:
        raise ValidationAppError("Invalid tool call identity")
    inputs = ShotPromptProposalInput.model_validate(arguments)
    reader = AgentReadService(
        session,
        actor_id=context.actor_id,
        workspace_id=context.workspace_id,
        project_id=context.project_id,
    )
    project = await reader.project()
    thread = await session.scalar(
        select(DirectorThread).where(
            DirectorThread.id == context.thread_id,
            DirectorThread.project_id == context.project_id,
            DirectorThread.created_by == context.actor_id,
        )
    )
    if thread is None:
        raise NotFoundError("Director thread not found")
    if thread.scope_type != context.scope_type or thread.scope_entity_id != context.scope_entity_id:
        raise ValidationAppError("Thread scope changed", details={"code": "ToolPermissionDenied"})
    shot = await reader.shot(inputs.shot_id)
    observed = {f"project:{project.id}": project.version, f"shot:{shot.id}": shot.version}
    if context.scope_type in {"project", "story"}:
        allowed = context.scope_entity_id == project.id
    elif context.scope_type == "scene":
        scene = await reader.scene(context.scope_entity_id)
        observed[f"scene:{scene.id}"] = scene.version
        allowed = shot.scene_id == scene.id
    else:
        allowed = context.scope_entity_id == shot.id
    if not allowed:
        raise ValidationAppError(
            "Shot is outside the current scope", details={"code": "ToolPermissionDenied"}
        )
    accepted_version = context.expected_versions.get(f"shot:{shot.id}", inputs.expected_version)
    if shot.version != inputs.expected_version or shot.version != accepted_version:
        raise ConflictError(
            "The target changed; reread it before proposing an edit",
            details={"code": "PROPOSAL_TARGET_CHANGED"},
        )
    field = "image_prompt" if inputs.image_prompt is not None else "video_prompt"
    prompt = inputs.image_prompt if inputs.image_prompt is not None else inputs.video_prompt
    proposal, items = await create_proposal(
        session,
        thread=thread,
        scope_type="shot",
        scope_entity_id=shot.id,
        created_by=context.actor_id,
        items=[
            ProposalItemDraft(
                command=f"shot.update_{field}",
                payload={"shot_id": str(shot.id), field: prompt},
                expected_target_version=shot.version,
                rationale=inputs.rationale,
            )
        ],
    )
    return AgentProposalRead(
        proposal_ids=[proposal.id], proposal_item_ids=[item.id for item in items],
        target_shot_id=shot.id, observed_versions=observed,
    )
