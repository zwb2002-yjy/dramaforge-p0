"""API-boundary HTTP response schemas — scenes domain.

These are pure REST response DTOs. They are constructed/validated at the API
router boundary from the service/domain output; services remain unaware of them.
This module is deliberately separate from ``app/assets/schemas.py`` (which owns
persisted/domain serialized state such as ``SceneDesignState``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.schemas.common import ArtifactSummaryRead
from app.api.schemas.workbench import WorkbenchBindingRead, ShotLiteRead


class SceneSummaryRead(BaseModel):
    id: UUID
    episode_id: UUID
    episode_number: int
    scene_number: int
    location_name: str
    time_of_day: str
    synopsis: str
    version: int
    shot_count: int
    formal_keyframe_count: int
    formal_video_count: int
    risk_count: int
    pending_review_count: int
    generating_count: int
    failed_count: int
    unknown_count: int
    representative_artifact: ArtifactSummaryRead | None


class SceneActionRead(BaseModel):
    merge_history_id: UUID | None = None
    id: UUID
    scene_number: int


class SceneMergeHistoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    episode_id: UUID
    kept_scene_id: UUID
    absorbed_scene_id: UUID
    actor_id: UUID
    preview_fingerprint: str
    before: dict[str, object]
    created_at: datetime


class SceneCoreRead(BaseModel):
    id: UUID
    episode_id: UUID
    episode_number: int
    scene_number: int
    location_name: str
    time_of_day: str
    synopsis: str
    version: int
    design_state: dict[str, object]


class SceneNumberChange(BaseModel):
    id: UUID
    label: str
    previous: int
    next: int


class SceneOperationPreviewRead(BaseModel):
    """Preview for split/merge destructive ops.

    Top-level fields are known-stable. ``affected`` is a shared sub-report
    envelope whose shape is the responsibility of the scene service; it is kept
    opaque here rather than forced into fabricated nested typed nodes.
    """

    scene_id: UUID
    preview_fingerprint: str
    scene_number_changes: list[SceneNumberChange] | None = None
    new_scene_number: int | None = None
    at_shot_number: int | None = None
    new_scene_hint: str | None = None
    kept_scene_name: str | None = None
    absorbed_scene_name: str | None = None
    target_scene_id: UUID | None = None
    affected: dict[str, object]


class ShotOverviewRead(BaseModel):
    pending_review: bool
    generating: bool
    generation_failed: bool
    outcome_unknown: bool


class AnimaticDialogueTrackRead(BaseModel):
    status: Literal["available", "no_dialogue", "not_pinned", "unavailable"]
    artifact_id: UUID | None = None
    content_hash: str | None = None
    video_artifact_id: UUID | None = None
    composite_artifact_id: UUID | None = None
    voice_run_id: UUID | None = None


class SceneWorkspaceRead(BaseModel):
    """Scene-scoped workspace snapshot.

    ``candidates`` / ``trace`` are genuinely dynamic experiment / node-run
    envelopes; they are documented opaque rather than modelled into a collection
    of invented nested schemas.
    """

    scene: SceneCoreRead
    shots: list[ShotLiteRead]
    dialogue_tracks: dict[str, AnimaticDialogueTrackRead] = Field(default_factory=dict)
    references: dict[str, list[WorkbenchBindingRead]]
    candidates: dict[str, list[object]]
    trace: dict[str, list[object]]
    overview: dict[str, ShotOverviewRead]
