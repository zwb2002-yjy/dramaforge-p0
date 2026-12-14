"""Neutral, transaction-local production operations used by approved film plans."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFirstFrameBinding,
    DeliveredRenderMedia,
)
from app.contracts.egress_preview import EgressPreview
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_commands import ExecutionBody
from app.shared.production_source_evidence import MAX_MEDIA_CONTEXT_SOURCES, MediaContextSourceGrant
from app.shared.voice import VoiceExecutionSpec

FilmGenerationKey = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")]


class CompleteFilmGenerationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: FilmGenerationKey
    after: list[FilmGenerationKey] = Field(default_factory=list)
    selection_rule: Literal["approved_plan_technical_selection_v1"]


class CompleteFilmGeneration(CompleteFilmGenerationScope):
    shot_id: UUID
    execution: ExecutionBody

    @model_validator(mode="after")
    def use_saved_workbench_options(self) -> Self:
        if self.execution.planned_output_options is not None:
            raise ValueError("An existing shot requires its exact saved Workbench preview.")
        return self


class CompleteFilmDraftShot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scene_number: int = Field(strict=True, ge=1)
    shot_number: int = Field(strict=True, ge=1)

    @property
    def slot(self) -> str:
        return f"{self.scene_number}:{self.shot_number}"


class CompleteFilmDraftOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    aspect_ratio: Literal["9:16", "16:9", "1:1"]
    duration_seconds: int = Field(strict=True, ge=1, le=120)
    resolution: str | None = None
    generate_audio: bool | None = None
    seed: int | None = None


class CompleteFilmDraftExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["video"]
    mode_id: Literal["text_to_video", "first_frame"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    output: CompleteFilmDraftOutput


class CompleteFilmDraftImageOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    aspect_ratio: Literal["9:16", "16:9", "1:1"]
    size: str | None = Field(default=None, max_length=40)
    seed: int | None = Field(default=None, strict=True, ge=0)


class CompleteFilmDraftImageExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["image_keyframe"]
    mode_id: Literal["text_to_image"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    output: CompleteFilmDraftImageOutput


class CompleteFilmDraftVoiceExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["voice"]
    mode_id: Literal["speech"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    voice_id: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)
    speaker_asset_version_id: UUID


class CompleteFilmFirstFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    generation_key: FilmGenerationKey
    role: Literal["first_frame"] = "first_frame"
    source: Literal["approved_plan_formal_keyframe", "delivered_plan_formal_keyframe"] = (
        "approved_plan_formal_keyframe"
    )


class CompleteFilmDraftGeneration(CompleteFilmGenerationScope):
    draft_shot: CompleteFilmDraftShot
    execution: (
        CompleteFilmDraftExecution
        | CompleteFilmDraftImageExecution
        | CompleteFilmDraftVoiceExecution
    )
    first_frame: CompleteFilmFirstFrame | None = None

    @model_validator(mode="after")
    def validate_first_frame(self) -> Self:
        if (self.execution.mode_id == "first_frame") != (self.first_frame is not None):
            raise ValueError("首帧图生视频必须绑定一个已批准的关键帧生成槽。")
        return self


CompleteFilmGenerationInput = CompleteFilmGeneration | CompleteFilmDraftGeneration


class CompleteFilmFirstFrameApproval(CompleteFilmFirstFrame):
    max_count: Literal[1] = 1
    contracts_by_mime: dict[str, str | None]
    transport: Literal["bytes", "public_url"]
    source_verified_at: Literal["materialization"] = "materialization"
    model_native_options: dict[str, object]


class CompleteFilmGenerationPreview(BaseModel):
    """Public model and compiler facts for one generation slot."""

    model_id: str
    model_revision: str | None
    binding_id: UUID
    connection_revision_id: UUID | None
    credential_revision_id: UUID | None
    manifest_hash: str
    wire_fingerprint: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    effective_prompt: str
    output_aspect_ratio: str | None = None
    output_size: str | None = None
    output_resolution: str | None = None
    duration_seconds: float | None = None
    previous_formal_artifact_id: UUID | None = None
    egress: EgressPreview
    reference_scope: CompleteFilmFirstFrameApproval | None = None
    voice_execution: VoiceExecutionSpec | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_compiler_evidence(self) -> Self:
        if (self.reference_scope is None) != (self.wire_fingerprint is not None):
            raise ValueError("未来首帧须在物化时编译，不得预填执行指纹。")
        return self


class CompleteFilmGenerationFacts(CompleteFilmGenerationPreview):
    """Frozen production facts with the internal source admission proof."""

    context_sources: tuple[MediaContextSourceGrant, ...] = Field(
        default=(), max_length=MAX_MEDIA_CONTEXT_SOURCES, exclude_if=lambda value: not value,
    )


@dataclass(frozen=True)
class PlannedMediaSourceProof:
    scope: PlannedExecution
    node_run_id: UUID
    episode_number: int
    generation_key: str
    source_basis_hash: str
    generation: CompleteFilmGenerationFacts
    recheck: Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class FilmShotTarget:
    shot_id: UUID
    shot_version: int


@dataclass(frozen=True)
class FilmMediaDisplay:
    display_name: str
    width: int | None
    height: int | None


class ProductionFilmPort(Protocol):
    """Production reads and compile checks in the caller's existing transaction."""

    async def require_delivered_media(
        self, *, project_id: UUID, actor_id: UUID, media: DeliveredRenderMedia,
    ) -> None: ...

    async def require_delivered_first_frame(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID,
        binding: DeliveredFirstFrameBinding, model_binding_id: UUID,
    ) -> None: ...

    async def original_delivery(
        self, *, project_id: UUID, evidence: DeliveredEpisodeEvidence,
        require_current_use: bool = False,
    ) -> DeliveredEpisodeSnapshot: ...

    async def preview_generation(
        self,
        *,
        project_id: UUID,
        actor_id: UUID,
        generation: CompleteFilmGenerationInput,
        known_shot_id: UUID | None,
    ) -> CompleteFilmGenerationFacts: ...

    async def materialize_generation(
        self,
        *,
        project_id: UUID,
        actor_id: UUID,
        generation: CompleteFilmDraftGeneration,
        target: FilmShotTarget,
        facts: CompleteFilmGenerationFacts,
        scope: PlannedExecution | None,
        first_frame_receipt: dict[str, object] | None,
        delivered_first_frame: DeliveredFirstFrameBinding | None = None,
    ) -> ExecutionBody: ...

    async def require_selection(self, proof: dict[str, object]) -> None: ...

    async def require_retained_first_frame(
        self, *, project_id: UUID, run_id: UUID, actor_id: UUID, shot_id: UUID,
        receipt: dict[str, object],
    ) -> None: ...

    async def describe_private_source(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        asset_version_id: UUID,
        reference_id: UUID,
        artifact_id: UUID,
    ) -> FilmMediaDisplay: ...
