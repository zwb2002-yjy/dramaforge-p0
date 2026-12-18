"""Typed Director batch selection and the exact prepared Workbench commands."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.contracts.production_commands import ExecutionBody

SHOT_BATCH_SCHEMA = "shot_batch_v1"
SHOT_BATCH_ACTION = "shot_batch.produce"
SHOT_BATCH_TOOL = "project_shot_batch_propose"
MAX_BATCH_SHOTS = 12


class ShotBatchChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shot_id: UUID
    expected_shot_version: int = Field(strict=True, ge=1)
    requested_binding_id: UUID | None = None


class ShotBatchProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: Literal["image_keyframe", "video"]
    shots: tuple[ShotBatchChoice, ...] = Field(min_length=1, max_length=MAX_BATCH_SHOTS)
    max_provider_calls: int = Field(strict=True, ge=1, le=MAX_BATCH_SHOTS)

    @model_validator(mode="after")
    def require_exact_scope(self) -> Self:
        if len({item.shot_id for item in self.shots}) != len(self.shots):
            raise ValueError("batch shots must be unique")
        if len(self.shots) > self.max_provider_calls:
            raise ValueError("batch exceeds its provider operation limit")
        return self


class ShotBatchReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: str
    role: str | None
    artifact_id: UUID | None
    asset_version_id: UUID | None
    delivery: Literal["exact", "approximate", "unsupported"]


class FrozenBatchShot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shot_id: UUID
    scene_id: UUID
    shot_number: int
    model_id: str
    effective_prompt: str
    effective_options: dict[str, JsonValue]
    references: tuple[ShotBatchReference, ...] = ()
    command: ExecutionBody


class FrozenShotBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection: ShotBatchProposalInput
    shots: tuple[FrozenBatchShot, ...] = Field(min_length=1, max_length=MAX_BATCH_SHOTS)

    @model_validator(mode="after")
    def require_confirmed_size_and_identity(self) -> Self:
        choices = {shot.shot_id: shot for shot in self.selection.shots}
        if len(self.shots) != len(choices) or set(choices) != {shot.shot_id for shot in self.shots}:
            raise ValueError("batch preview must cover its selected shots exactly")
        for shot in self.shots:
            choice = choices[shot.shot_id]
            if (
                shot.command.stage != self.selection.stage
                or shot.command.expected_shot_version != choice.expected_shot_version
                or shot.command.requested_binding_id != choice.requested_binding_id
                or shot.command.compiler_wire_fingerprint is None
            ):
                raise ValueError("batch command must match its confirmed shot and compiler proof")
        return self


class ShotBatchApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    max_provider_calls: int = Field(strict=True, ge=1, le=MAX_BATCH_SHOTS)


class ShotBatchPreviewShot(BaseModel):
    shot_id: UUID
    scene_id: UUID
    shot_number: int
    model_id: str
    prompt: str
    options: dict[str, JsonValue]
    approximations: list[str]
    references: tuple[ShotBatchReference, ...]


class ShotBatchPreview(BaseModel):
    stage: Literal["image_keyframe", "video"]
    shots: list[ShotBatchPreviewShot]
    max_provider_calls: int

    @classmethod
    def from_frozen(cls, batch: FrozenShotBatch) -> Self:
        return cls(
            stage=batch.selection.stage,
            max_provider_calls=batch.selection.max_provider_calls,
            shots=[ShotBatchPreviewShot(
                shot_id=shot.shot_id, scene_id=shot.scene_id, shot_number=shot.shot_number,
                model_id=shot.model_id, prompt=shot.effective_prompt,
                options=shot.effective_options, approximations=shot.command.accepted_approximations,
                references=shot.references,
            ) for shot in batch.shots],
        )
