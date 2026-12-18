"""Exact historical inputs for a new goal based on a delivered film."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type PositiveVersion = Annotated[int, Field(strict=True, ge=1)]

DELIVERED_FILM_INPUT = "delivered_film_input"
DELIVERED_RENDER_MEDIA = "delivered_render_media"
DELIVERED_TECHNICAL_SELECTIONS = "delivered_technical_selections"


class DeliveredFilmBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID
    plan_revision: PositiveVersion
    plan_hash: Digest


class DeliveredEpisodeEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_number: PositiveVersion
    episode_id: UUID
    edit_session_id: UUID
    timeline_version: PositiveVersion
    timeline_hash: Digest
    export_id: UUID
    render_node_run_id: UUID
    mp4_artifact_id: UUID
    mp4_content_hash: Digest
    srt_artifact_id: UUID | None = None
    srt_content_hash: Digest | None = None

    @model_validator(mode="after")
    def exact_subtitle(self) -> Self:
        if (self.srt_artifact_id is None) != (self.srt_content_hash is None):
            raise ValueError("The original subtitle identity and hash must be present together.")
        return self


class DeliveredFilmEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base: DeliveredFilmBase
    run_revision: PositiveVersion
    story: dict[str, object]
    episodes: tuple[DeliveredEpisodeEvidence, ...] = Field(min_length=1)
    first_frames: tuple[DeliveredFirstFrameBinding, ...] = ()

    @model_validator(mode="after")
    def ordered_episodes(self) -> Self:
        numbers = [episode.episode_number for episode in self.episodes]
        if numbers != sorted(set(numbers)):
            raise ValueError(
                "Original episode receipts must have distinct ordered episode numbers."
            )
        return self


class DeliveredMediaSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["delivered_media"]
    generation_key: str = Field(min_length=1, max_length=80)


class DeliveredMediaBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    clip_id: str
    source_kind: Literal["shot_formal", "shot_formal_keyframe", "shot_voice", "episode_narration"]
    shot_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    episode_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    segment_key: str | None = Field(
        default=None, pattern=r"^[a-zA-Z0-9_-]{1,48}$", exclude_if=lambda value: value is None,
    )
    artifact_id: UUID
    artifact_hash: Digest

    @model_validator(mode="after")
    def exact_origin(self) -> Self:
        if self.source_kind == "episode_narration":
            if self.episode_id is None or self.segment_key is None or self.shot_id is not None:
                raise ValueError("An episode narration requires its episode and logical segment.")
        elif self.shot_id is None or self.episode_id is not None or self.segment_key is not None:
            raise ValueError("Shot media requires exactly its original shot.")
        return self


class DeliveredRenderMedia(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    original: DeliveredEpisodeEvidence
    bindings: dict[str, DeliveredMediaBinding] = Field(min_length=1)


class DeliveredFirstFrameChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_number: PositiveVersion
    generation_key: str
    scene_number: PositiveVersion
    shot_number: PositiveVersion


class DeliveredFirstFrameBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    choice: DeliveredFirstFrameChoice
    original: DeliveredEpisodeEvidence
    video: DeliveredMediaBinding
    frame_selection: dict[str, object]


@dataclass(frozen=True)
class DeliveredEpisodeSnapshot:
    evidence: DeliveredEpisodeEvidence
    timeline: dict[str, Any]
    technical_selections: list[dict[str, object]]
    voice_selections: list[dict[str, object]] = field(default_factory=list)
