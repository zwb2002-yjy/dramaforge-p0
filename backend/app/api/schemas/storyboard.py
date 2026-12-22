"""Request and response types for storyboard."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.film_character_impact import FilmAssetVersionImpact, FilmCharacterVersionImpact
from app.director.story_expression_read import AppliedStoryExpressionRead
from app.director.text_transport import DirectorInvocationEvidence
from app.production.asset_commands import (
    AssetVideoExecutionBody,
    AssetVoiceExecutionBody,
)
from app.production.asset_plan import (
    AssetExecutionBody,
    AssetImagePlanBody,
    AssetVideoPlanBody,
    AssetVoicePlanBody,
)


class StoryProposalCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=160)
    brief: str = Field(default="", max_length=8000)
    filename: str = Field(default="story-draft.md", min_length=1, max_length=260)
    draft_text: str = Field(min_length=1, max_length=200_000)


class StoryOperationRead(BaseModel):
    id: UUID
    command: str
    action: str
    key: str
    expected_target_version: int | None
    rationale: str
    impact: str
    payload: dict[str, object]


class StoryProposalRead(BaseModel):
    id: UUID
    project_id: UUID
    status: str
    summary: str
    created_at: datetime
    operations: list[StoryOperationRead]


class GeneratedStoryProposalRead(BaseModel):
    proposal: StoryProposalRead
    draft_text: str
    director_evidence: DirectorInvocationEvidence


class ScriptImportBody(BaseModel):
    filename: str = Field(min_length=1, max_length=260)
    text: str = Field(min_length=1)


class ScriptImportResponse(BaseModel):
    script_document_id: UUID
    episode_id: UUID
    scene_count: int
    shot_count: int
    shot_ids: list[UUID]
    content_hash: str
    # ``created`` on first persist, ``reused`` when identical content was
    # already imported; a retry is never reported as a new creation.
    import_outcome: str


class ShotRead(BaseModel):
    id: UUID
    scene_id: UUID
    shot_number: int
    shot_type: str
    camera_move: str
    visual_description: str
    dialogue: str
    duration_seconds: Decimal
    sort_order: int
    status: str
    version: int


class SceneRead(BaseModel):
    id: UUID
    scene_number: int
    location_name: str
    time_of_day: str
    synopsis: str
    shot_count: int
    version: int


class EpisodeRead(BaseModel):
    id: UUID
    episode_number: int
    title: str | None
    synopsis: str
    scenes: list[SceneRead]
    version: int


class ScriptDocumentRead(BaseModel):
    script_document_id: UUID
    filename: str
    content_hash: str
    format: str
    raw_text: str
    version: int


class ScriptWorkspaceRead(BaseModel):
    document: ScriptDocumentRead | None
    episodes: list[EpisodeRead]
    expression_evidence: list[AppliedStoryExpressionRead] = Field(default_factory=list)


class CanvasRevisionRead(BaseModel):
    id: UUID
    revision_number: int
    base_shot_version: int
    visual_description: str
    shot_type: str
    camera_move: str
    dialogue: str
    duration_seconds: Decimal
    source: str
    created_at: datetime


class ShotChangeProposalCreate(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=160)
    summary: str = Field(min_length=1, max_length=4000)
    expected_version: int = Field(ge=1)
    replacement_payload: dict[str, object]
    affected_node_keys: list[str] = Field(default_factory=list, max_length=20)
    reusable_artifact_ids: list[str] = Field(default_factory=list, max_length=50)


class ShotChangePayload(BaseModel):
    """Strict, validated *partial* replacement of the Shot canvas.

    ``extra="forbid"`` so an unknown field fails closed rather than being
    silently ignored. Each canvas field is optional — a proposal may override
    only a subset (e.g. just ``visual_description``); apply computes the complete
    resulting state as current Shot + present overrides. Field constraints mirror
    ``ShotCanvasUpdateBody``. Validated at proposal creation and re-validated at
    confirm/apply time (the persisted JSON may predate a schema change).
    """

    model_config = ConfigDict(extra="forbid")

    visual_description: str | None = Field(default=None, min_length=1)
    shot_type: str | None = Field(default=None, min_length=1, max_length=40)
    camera_move: str | None = Field(default=None, min_length=1, max_length=80)
    dialogue: str | None = None
    duration_seconds: Decimal | None = Field(default=None, gt=0, le=30, decimal_places=3)


class ShotChangeProposalRead(BaseModel):
    id: UUID
    shot_id: UUID
    summary: str
    base_shot_version: int
    replacement_payload: dict[str, object]
    affected_node_keys: list[str]
    reusable_artifact_ids: list[str]
    status: str
    confirmed_revision_id: UUID | None
    created_at: datetime
    confirmed_at: datetime | None


class ShotChangeProposalResult(BaseModel):
    proposal: ShotChangeProposalRead
    impact: dict[str, object]


class ShotCanvasUpdateBody(BaseModel):
    expected_version: int = Field(ge=1)
    visual_description: str = Field(min_length=1)
    shot_type: str = Field(min_length=1, max_length=40)
    camera_move: str = Field(min_length=1, max_length=80)
    dialogue: str = ""
    duration_seconds: Decimal | None = Field(default=None, gt=0, le=30, decimal_places=3)
    source: str = Field(default="user", pattern="^(user|assistant)$")


class ShotCanvasUpdateResponse(BaseModel):
    shot: ShotRead
    revision_id: UUID
    revision_number: int


class SceneReorderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_scene_number: int = Field(ge=1, le=2147483647)
    target_scene_id: UUID | None = None


class SceneSplitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at_shot_number: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=160)
    location_name: str | None = Field(default=None, max_length=160)
    time_of_day: str | None = Field(default=None, max_length=40)


class SceneMergeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_scene_id: UUID


class ReorderConfirmation(SceneReorderBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class SplitConfirmation(SceneSplitBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class MergeConfirmation(SceneMergeBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class AssetImagePlanInput(BaseModel):
    stage: Literal["asset_image"]
    request: AssetImagePlanBody


class AssetVoicePlanInput(BaseModel):
    stage: Literal["asset_voice"]
    request: AssetVoicePlanBody


class AssetVideoPlanInput(BaseModel):
    stage: Literal["asset_video"]
    request: AssetVideoPlanBody


class AssetImageExecutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["asset_image"]
    request: AssetExecutionBody


class AssetVoiceExecutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["asset_voice"]
    request: AssetVoiceExecutionBody


class AssetVideoExecutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["asset_video"]
    request: AssetVideoExecutionBody


class AssetFields(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)
    status: Literal["draft", "active", "recycled"] = "active"
    tags: list[str] = Field(default_factory=list, max_length=40)


class AssetCreateBody(AssetFields):
    request_key: str | None = Field(default=None, min_length=1, max_length=160)
    base_public_asset_link_id: UUID | None = None


class AssetUpdateBody(AssetFields):
    expected_version: int = Field(ge=1)


class AssetRead(BaseModel):
    id: UUID
    project_id: UUID
    kind: str
    name: str
    description: str
    metadata: dict[str, object]
    status: str
    tags: list[str]
    version: int
    created_at: datetime
    updated_at: datetime


class AssetVersionRead(BaseModel):
    base_publication_id: UUID | None = None
    base_public_asset_link_id: UUID | None = None
    id: UUID
    asset_id: UUID
    version_number: int
    kind: str
    name: str
    description: str
    metadata: dict[str, object]
    status: str
    created_by: UUID
    created_at: datetime


class AssetTagRead(BaseModel):
    id: UUID
    project_id: UUID
    name: str
    normalized_name: str


class AssetTagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class AssetTagsUpdate(BaseModel):
    tags: list[str] = Field(default_factory=list, max_length=40)


class AssetCardRead(BaseModel):
    asset_id: UUID
    project_id: UUID
    kind: str
    name: str
    description: str
    status: str
    version: int
    metadata: dict[str, object]
    current_version_id: UUID | None
    current_version_number: int | None
    current_version_status: str | None
    references: list[dict[str, object]]
    missing_reference_roles: list[str]


class PromoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_asset_version: int = Field(ge=1)
    public_display: PublicDisplayBody | None = None
    eligibility_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AssetCandidateBody(BaseModel):
    request_key: str = Field(min_length=1, max_length=160)
    expected_asset_version: int = Field(ge=1)
    base_public_asset_link_id: UUID | None = None
    name: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)


class CandidateReceiptRead(BaseModel):
    asset_id: UUID
    asset_version_id: UUID
    version_number: int
    created_asset_revision: int


class PublicDisplayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2_000)
    style_labels: list[str] = Field(default_factory=list, max_length=20)


class AssetAdoptionReceiptRead(BaseModel):
    asset_id: UUID
    asset_version_id: UUID
    accepted_asset_revision: int
    publication_id: UUID | None


class GeneratedAdoptionMemberRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    media_kind: str
    reference_role: str | None
    available: bool


class AssetAdoptionEligibilityRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    status: Literal["private", "available", "restricted"]
    generated_member_count: int
    generated_members: list[GeneratedAdoptionMemberRead]
    eligibility_fingerprint: str
    character_version_impact: FilmCharacterVersionImpact | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    scene_version_impact: FilmAssetVersionImpact | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class AssetFromArtifactBody(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    artifact_id: UUID
    description: str = Field(default="", max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)
    reference_role: str = Field(default="primary", min_length=1, max_length=40)
    public_display: PublicDisplayBody | None = None
    eligibility_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_asset_id: UUID | None = None
    expected_asset_version: int | None = Field(default=None, ge=1)
