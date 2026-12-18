"""Request and response types for projects."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.access.creative_direction import StoryDirectionComparison
from app.access.project_intent import DurationSeconds, ProjectIntent, WorkType
from app.assets.schemas import ShotDirectorState
from app.production.execution_plan import WorkbenchExecutionPlan
from app.production.repair_target import FrozenRepairArtifactTarget
from app.providers.compile_preview import CompilePreview
from app.shared.enums import ProjectStage
from app.shared.story_provenance import ShotSuggestionDraftRef


class ProjectCreate(ProjectIntent):
    work_type: WorkType = Field(...)
    workspace_id: UUID
    name: str = Field(min_length=1, max_length=160)
    aspect_ratio: str = Field(pattern="^(9:16|16:9)$")
    target_platform: str = Field(default="general", max_length=40)
    genre_key: str | None = Field(default=None, max_length=80)
    style_key: str | None = Field(default=None, max_length=80)


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    work_type: WorkType | None = None
    creative_goal: str | None = Field(default=None, max_length=16000)
    audience: str | None = Field(default=None, max_length=2000)
    planned_duration_seconds: DurationSeconds | None = None
    planned_episode_count: int | None = Field(default=None, strict=True, ge=1, le=2147483647)


class ProjectCreativeProfileRead(BaseModel):
    id: UUID
    project_id: UUID
    selected_genre: str | None
    selected_style_ids: list[str]
    selected_skill_ids: list[str]
    selected_shot_language: str | None
    asset_slot_requirements: dict[str, object]
    strategy_snapshot: dict[str, object]
    version: int


class ProjectRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    stage: ProjectStage
    aspect_ratio: str
    target_platform: str
    work_type: WorkType | None
    creative_goal: str
    audience: str
    planned_duration_seconds: DurationSeconds | None
    planned_episode_count: int | None
    provider_dispatch_frozen: bool
    version: int
    creative_profile: ProjectCreativeProfileRead


class ProjectCardRead(ProjectRead):
    cover_artifact_id: UUID | None
    shot_count: int
    formal_video_count: int


class CreativeDirectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_profile_version: int = Field(ge=1)
    direction: str = Field(max_length=4000)
    comparison: StoryDirectionComparison | None = None


class CreativeDirectionRead(BaseModel):
    profile_version: int
    direction: str
    comparison: StoryDirectionComparison | None = None


class WorkspaceStateRead(BaseModel):
    state: dict[str, object]


class WorkspaceStateUpdate(BaseModel):
    state: dict[str, object] = Field(default_factory=dict)


class ShotDesignUpdate(BaseModel):
    expected_version: int = Field(ge=1)
    director_state: ShotDirectorState | None = None
    image_prompt: str | None = Field(default=None, max_length=20000)
    video_prompt: str | None = Field(default=None, max_length=20000)
    suggestion: ShotSuggestionDraftRef | None = None


class ShotDesignRead(BaseModel):
    id: UUID
    project_id: UUID
    scene_id: UUID
    shot_number: int
    version: int
    director_state: dict[str, object]
    image_prompt: str
    video_prompt: str
    updated_at: datetime


class ExecutionPlanRead(BaseModel):
    plan: WorkbenchExecutionPlan
    plan_fingerprint: str
    compiler_contract_preview: CompilePreview | None = None


class ExecutionRead(BaseModel):
    director_turn_id: UUID | None = None
    node_run_id: UUID
    graph_id: UUID
    graph_version_id: UUID
    status: str
    plan_fingerprint: str


class FormalKeyframeBody(BaseModel):
    artifact_id: UUID
    expected_shot_version: int | None = None


class FormalKeyframeRead(BaseModel):
    shot_id: UUID
    formal_keyframe_artifact_id: UUID
    version: int


class FormalVideoBody(BaseModel):
    artifact_id: UUID
    expected_shot_version: int | None = None


class FormalVideoRead(BaseModel):
    shot_id: UUID
    formal_video_artifact_id: UUID
    version: int


class RepairExecuteRead(BaseModel):
    node_run_id: UUID
    status: str
    repair_option: str
    repair_id: UUID | None = None
    step_ordinal: int | None = None
    next_action: str | None = None


class RepairCreateBody(BaseModel):
    repair_option: Literal["rerun_video", "regenerate_keyframe_then_video"]
    plan_hash: str = Field(min_length=64, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=160)
    target: FrozenRepairArtifactTarget | None = None


class RepairStepPlanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept_approximations: bool = False


class RepairStepExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_plan_fingerprint: str = Field(min_length=64, max_length=64)
    expected_step_ordinal: int = Field(ge=1, le=4)
    expected_compiler_wire_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    accept_approximations: bool = False
    idempotency_key: str = Field(min_length=1, max_length=160)


class RepairCloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Literal["completed", "abandoned"]
