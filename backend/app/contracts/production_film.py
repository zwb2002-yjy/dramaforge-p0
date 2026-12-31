"""Neutral, transaction-local production operations used by approved film plans."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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
    mode_id: Literal["text_to_video", "first_frame", "first_last_frame", "omni_reference"]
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


class CompleteFilmDialogueSpeaker(BaseModel):
    """A saved shot role's exact, previously adopted character version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: UUID
    asset_version_id: UUID
    version_number: int = Field(ge=1)
    display_name: str


class CompleteFilmDraftVoiceExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["voice"]
    mode_id: Literal["speech"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    voice_id: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)
    speaker_asset_version_id: UUID


class CompleteFilmNarrationExecution(BaseModel):
    """Speech for a story segment, not dialogue attached to a role or a shot."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["voice"]
    mode_id: Literal["narration"]
    prompt: str = Field(min_length=1, max_length=20000)
    language: Literal["zh-CN"]
    requested_binding_id: UUID
    voice_id: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)

    @field_validator("prompt")
    @classmethod
    def require_one_segment(cls, prompt: str) -> str:
        if len(prompt.splitlines()) != 1:
            raise ValueError("每条旁白必须是一段连续文本。")
        return prompt


class CompleteFilmNarrationGeneration(CompleteFilmGenerationScope):
    execution: CompleteFilmNarrationExecution


class CompleteFilmNarrationApproval(BaseModel):
    """The original narration text, segment and clip interval approved together."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    episode_number: int = Field(strict=True, ge=1, le=2147483647)
    segment_key: FilmGenerationKey
    text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    language: Literal["zh-CN"]
    clip_ordinal: int = Field(strict=True, ge=1)
    clip_duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    duration_policy: Literal["fit_fixed_clip"] = "fit_fixed_clip"


class FilmClipTimingTarget(BaseModel):
    """The zero-based plan clip and already generated audio behind a timing failure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    clip_ordinal: int = Field(strict=True, ge=0, le=2147483647)
    generation_key: FilmGenerationKey
    audio_kind: Literal["shot_voice", "narration"]


class FilmNarrationTarget(BaseModel):
    """An immutable episode/story-document identity for one adopted narration segment."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    episode_id: UUID
    script_document_id: UUID
    script_version: int = Field(strict=True, ge=1)
    story_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    approval: CompleteFilmNarrationApproval


class CompleteFilmFirstFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    generation_key: FilmGenerationKey
    role: Literal["first_frame"] = "first_frame"
    source: Literal["approved_plan_formal_keyframe", "delivered_plan_formal_keyframe"] = (
        "approved_plan_formal_keyframe"
    )


class CompleteFilmImageReference(BaseModel):
    """An exact private image member chosen from the project's adopted assets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["asset_version"] = "asset_version"
    asset_id: UUID
    asset_version_id: UUID
    asset_version_reference_id: UUID
    purpose: Literal["identity", "clothing", "generic_reference"]


class CompleteFilmPinnedImageReference(BaseModel):
    """The server-observed member, ordered as it will be sent to the compiler."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: CompleteFilmImageReference
    artifact_id: UUID
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime_type: str = Field(pattern=r"^image/[a-zA-Z0-9.+-]+$", max_length=100)
    display_name: str
    member_label: str
    asset_version_number: int = Field(ge=1)
    asset_ai_permission_revision: int


class CompleteFilmSavedLastFrame(BaseModel):
    """The exact video-tail binding read from this real, already-saved shot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_id: UUID
    binding_version: int = Field(strict=True, ge=1)


class CompleteFilmSavedLastFrameProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection: CompleteFilmSavedLastFrame
    shot_id: UUID
    binding_owner_id: UUID
    stage: Literal["video", "both"]
    resolution_mode: Literal["direct_artifact", "current_formal", "pinned_version"]
    artifact_id: UUID
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    mime_type: str = Field(pattern=r"^image/[a-zA-Z0-9.+-]+$", max_length=100)
    label: str
    asset_id: UUID | None = None
    asset_version_id: UUID | None = None
    asset_version_number: int | None = None
    asset_version_reference_id: UUID | None = None
    asset_ai_permission_revision: int | None = None


class CompleteFilmDraftGeneration(CompleteFilmGenerationScope):
    draft_shot: CompleteFilmDraftShot
    execution: (
        CompleteFilmDraftExecution
        | CompleteFilmDraftImageExecution
        | CompleteFilmDraftVoiceExecution
    )
    first_frame: CompleteFilmFirstFrame | None = None
    last_frame: CompleteFilmSavedLastFrame | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    image_references: tuple[CompleteFilmImageReference, ...] | None = Field(
        default=None, max_length=12, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def validate_first_frame(self) -> Self:
        mode_id = self.execution.mode_id
        if (mode_id in {"first_frame", "first_last_frame"}) != (self.first_frame is not None):
            raise ValueError("使用首帧的视频必须明确绑定一个正式关键帧来源。")
        if (mode_id == "first_last_frame") != (self.last_frame is not None):
            raise ValueError("首尾帧视频必须明确选择同一已保存镜头的一张尾帧。")
        images = self.image_references or ()
        if (self.execution.mode_id == "omni_reference") != bool(images):
            raise ValueError("多参考视频必须明确选定本项目已采用的参考图片。")
        if len({item.asset_version_reference_id for item in images}) != len(images):
            raise ValueError("同一张参考图片不能重复选择。")
        return self


CompleteFilmGenerationInput = (
    CompleteFilmGeneration | CompleteFilmDraftGeneration | CompleteFilmNarrationGeneration
)


class CompleteFilmFirstFrameApproval(CompleteFilmFirstFrame):
    max_count: Literal[1] = 1
    contracts_by_mime: dict[str, str | None]
    transport: Literal["bytes", "public_url"]
    source_verified_at: Literal["materialization"] = "materialization"
    model_native_options: dict[str, object]
    last_frame: CompleteFilmSavedLastFrameProof | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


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
    pinned_image_references: tuple[CompleteFilmPinnedImageReference, ...] | None = Field(
        default=None, max_length=12, exclude_if=lambda value: not value,
    )
    voice_execution: VoiceExecutionSpec | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    narration_scope: CompleteFilmNarrationApproval | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # Display-only: derived from the exact speaker ID in the immutable command,
    # not a second speaker identity or new authorization in the frozen facts.
    dialogue_speaker: CompleteFilmDialogueSpeaker | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_compiler_evidence(self) -> Self:
        if (self.reference_scope is None) != (self.wire_fingerprint is not None):
            raise ValueError("未来首帧须在物化时编译，不得预填执行指纹。")
        if self.narration_scope is not None and (
            self.voice_execution is None or self.egress.purpose != "voice_generation"
            or self.narration_scope.text_hash != sha256(self.effective_prompt.encode()).hexdigest()
            or self.reference_scope is not None or self.pinned_image_references
        ):
            raise ValueError("旁白的文本、配音身份与用途须和冻结段落一致。")
        if self.reference_scope is not None and self.pinned_image_references:
            raise ValueError("未来首帧和多参考图片不是同一种媒体输入方式。")
        if self.reference_scope is not None and self.reference_scope.last_frame is not None and (
            self.reference_scope.transport != "bytes"
            or self.egress.purpose != "video_generation"
            or self.egress.payload_summary.reference_count != 2
        ):
            raise ValueError("首尾帧必须冻结现有字节合同和两张图的处理范围。")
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


FORMAL_FILM_REUSE = "formal_film_reuse"


class FilmFormalSelection(BaseModel):
    """The exact, independently adopted source approved for direct film reuse."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_id: UUID
    shot_version: int = Field(ge=1)
    review_decision_id: UUID


@dataclass(frozen=True)
class FilmFormalMedia:
    selection: FilmFormalSelection
    artifact_hash: str
    duration_seconds: float | None
    source_revisions: dict[UUID, UUID]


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
        require_create_qualification: bool = False,
    ) -> CompleteFilmGenerationFacts: ...

    async def preview_narration(
        self, *, project_id: UUID, generation: CompleteFilmNarrationGeneration,
        approval: CompleteFilmNarrationApproval,
    ) -> CompleteFilmGenerationFacts: ...

    async def describe_dialogue_speakers(
        self, *, project_id: UUID, version_ids: set[UUID],
    ) -> dict[UUID, CompleteFilmDialogueSpeaker]: ...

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

    async def proved_image_consumption(
        self, *, selection: dict[str, object], generation_receipt: dict[str, object],
        facts: CompleteFilmGenerationFacts, episode_number: int, generation_key: str,
    ) -> bool: ...

    async def require_retained_first_frame(
        self, *, project_id: UUID, run_id: UUID, actor_id: UUID, shot_id: UUID,
        receipt: dict[str, object],
    ) -> None: ...

    async def observe_formal_source(
        self, *, project_id: UUID, episode_id: UUID, shot_id: UUID,
        artifact_id: UUID, keyframe: bool,
    ) -> FilmFormalMedia: ...

    async def describe_private_source(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        asset_version_id: UUID,
        reference_id: UUID,
        artifact_id: UUID,
    ) -> FilmMediaDisplay: ...
