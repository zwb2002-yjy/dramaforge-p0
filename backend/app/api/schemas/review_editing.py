"""Request and response types for review_editing."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.assets.voice import VoiceCommandSelection
from app.director.editing_suggestion import (
    EditingDirectorSuggestionCandidate,
)
from app.director.text_transport import DirectorInvocationEvidence
from app.production.series_delivery import SeriesDeliverySummary
from app.shared.errors import ValidationAppError


class AnnotationCreateBody(BaseModel):
    artifact_id: UUID | None = None
    target_kind: str | None = Field(
        default=None,
        pattern="^(shot|video_time|image_point|image_region)$",
    )
    time_start: Decimal | None = Field(default=None, ge=0)
    time_end: Decimal | None = Field(default=None, ge=0)
    x: Decimal | None = Field(default=None, ge=0, le=1)
    y: Decimal | None = Field(default=None, ge=0, le=1)
    width: Decimal | None = Field(default=None, ge=0, le=1)
    height: Decimal | None = Field(default=None, ge=0, le=1)
    note: str = Field(min_length=1, max_length=4000)
    severity: str = Field(default="note", pattern="^(note|warning|blocker)$")


class AnnotationRead(BaseModel):
    id: UUID
    shot_id: UUID
    artifact_id: UUID | None
    target_kind: str
    time_start: Decimal | None
    time_end: Decimal | None
    x: Decimal | None
    y: Decimal | None
    width: Decimal | None
    height: Decimal | None
    note: str
    severity: str
    status: str
    created_by: UUID
    created_at: datetime
    resolved_at: datetime | None


class AnnotationDecisionBody(BaseModel):
    status: str = Field(pattern="^(open|resolved)$")


class ReviewDecisionBody(BaseModel):
    """One human judgement about one Artifact, bound to its review evidence."""

    artifact_id: UUID
    review_node_run_id: UUID
    review_kind: str = Field(pattern="^(identity|video_drift|continuity)$")
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=1, max_length=4000)
    expected_shot_version: int | None = Field(default=None, ge=1)


class ReviewDecisionRead(BaseModel):
    id: UUID
    shot_id: UUID
    artifact_id: UUID
    review_node_run_id: UUID
    review_artifact_id: UUID
    review_kind: str
    decision: str
    reason: str
    actor_id: UUID
    shot_version_at_decision: int
    supersedes_id: UUID | None
    created_at: datetime


class ReviewFrameEvidenceRead(BaseModel):
    sample_id: str
    role: str
    timestamp_seconds: float
    frame_content_hash: str | None
    delivery_path: str | None
    status: str
    unavailable_reason: str | None = None


class ReviewEvidenceRead(BaseModel):
    source_artifact_id: UUID
    source_content_hash: str | None
    review_node_run_id: UUID
    review_artifact_id: UUID | None
    sampling_version: str | None
    canonical_artifact_id: UUID | None
    canonical_content_hash: str | None
    frames: list[ReviewFrameEvidenceRead]


class ReviewSummaryRead(BaseModel):
    """What the review page needs: machine evidence, the human call, what is allowed."""

    shot_id: UUID
    artifact_id: UUID
    review_kind: str
    node_key: str
    review_node_run_id: UUID | None
    review_artifact_id: UUID | None
    machine_status: str | None
    decision: str | None
    decision_reason: str | None
    applies: bool
    blocked_reason: str | None
    allowed_actions: list[str]
    shot_version: int
    evidence: ReviewEvidenceRead | None


class ReviewEvidenceRequestBody(BaseModel):
    """Ask for the machine evidence of one exact candidate."""

    artifact_id: UUID
    stage: str = Field(default="formal_keyframe", pattern="^(formal_keyframe|formal_video)$")
    force: bool = False


class ReviewEvidenceRequestRead(BaseModel):
    """The review run that will produce this candidate's evidence."""

    review_node_run_id: UUID
    status: str
    queued: bool


_DEFAULT_SESSION_NAME = "Long-form Edit"


class EditSessionSummaryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    name: str
    status: str
    version: int
    clip_count: int
    created_at: datetime
    updated_at: datetime


class EditSessionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default=_DEFAULT_SESSION_NAME, min_length=1, max_length=200)
    episode_id: UUID | None = None


class EditTimelinePayload(BaseModel):
    """The adapter's editable timeline body, restricted to JSON-safe values."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1, le=2)
    clips: list[dict[str, JsonValue]] = Field(default_factory=list)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class EditTimelineUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeline: EditTimelinePayload
    expected_session_version: int = Field(ge=1)

    @model_validator(mode="after")
    def reject_production_lineage(self) -> EditTimelineUpdateRequest:
        _reject_production_lineage(self.timeline.model_dump(mode="json"))
        return self


class EditSessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    project_id: UUID
    episode_id: UUID | None = None
    name: str
    status: str
    version: int
    timeline: dict[str, JsonValue]
    production_lineage: dict[str, JsonValue]
    source_evidence_redacted: bool = False
    created_at: datetime
    updated_at: datetime


class EditExportRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    format: str
    clip_count: int
    duration_seconds: float
    clips: list[dict[str, JsonValue]]
    production_lineage: dict[str, JsonValue]
    source_evidence_redacted: bool = False


class EditingDirectorSuggestionRead(BaseModel):
    """One persisted Director suggestion and its exact proposal item identity."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    item_id: UUID
    suggestion: EditingDirectorSuggestionCandidate
    director_evidence: DirectorInvocationEvidence | None = None


def _normalize_key(key: object) -> str:
    value = str(key).strip().replace("-", "_")
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return re.sub(r"_+", "_", value).lower()


def _reject_production_lineage(value: object, *, path: str = "timeline") -> None:
    """Keep production lineage immutable, including when nested in a clip."""

    if isinstance(value, dict):
        for key, nested in value.items():
            if _normalize_key(key) == "production_lineage":
                raise ValidationAppError(
                    "production_lineage is read-only and cannot be submitted",
                    details={"code": "EDIT_TIMELINE_LINEAGE_READ_ONLY", "path": path},
                )
            _reject_production_lineage(nested, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_production_lineage(nested, path=f"{path}[{index}]")


class EditSessionScopeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID | None = None
    expected_session_version: int = Field(ge=1)


class ExportReceiptRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    episode_id: UUID | None = None
    edit_session_id: UUID | None = None
    format: str
    status: str
    timeline_version: int | None = None
    timeline_hash: str | None = None
    manifest: dict[str, JsonValue] = Field(default_factory=dict)
    source_evidence_redacted: bool = False
    result_artifact_id: UUID | None = None
    created_at: datetime


class EditSessionExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str = Field(default="timeline_json", min_length=1, max_length=40)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class ExportRenderRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_id: UUID
    node_run_id: UUID
    status: str
    attempt_no: int


class EpisodeDeliveryItemRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    episode_number: int
    session_id: UUID | None = None
    session_version: int | None = None
    export_id: UUID | None = None
    node_run_id: UUID | None = None
    status: str
    blockers: list[str] = Field(default_factory=list)


class EpisodeDeliveryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    items: list[EpisodeDeliveryItemRead] = Field(default_factory=list)
    summary: SeriesDeliverySummary | None = None


class EditingSuggestionRejectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_session_version: int = Field(ge=1)


class EditingSuggestionRejectRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    status: str
    rejected_item_ids: list[UUID]


class OpenCutTrace(BaseModel):
    node_run_id: UUID | None = None
    artifact_id: UUID | None = None
    source_kind: str
    adopted_from_experiment_id: UUID | None = None
    provider_operation_id: UUID | None = None
    provider: str | None = None
    model: str | None = None
    prompt: str | None = None
    reference_artifact_ids: list[UUID] = Field(default_factory=list)
    parameters: dict[str, object] = Field(default_factory=dict)
    effective_request: dict[str, object] = Field(default_factory=dict)
    source_evidence_redacted: bool = False


class OpenCutClip(BaseModel):
    id: str
    shot_id: UUID
    scene_id: UUID
    track_kind: str
    timeline_start_seconds: str
    timeline_end_seconds: str
    source_in_seconds: str = "0"
    duration_seconds: str
    artifact_id: UUID | None = None
    source_url: str | None = None
    mime_type: str | None = None
    text: str | None = None
    trace: OpenCutTrace


class OpenCutTrack(BaseModel):
    id: str
    kind: str
    name: str
    locked: bool = False
    muted: bool = False
    clips: list[OpenCutClip]


class OpenCutShot(BaseModel):
    shot_id: UUID
    shot_number: int
    scene_id: UUID
    timeline_start_seconds: str
    duration_seconds: str
    dialogue: str
    status: str
    artifact_ids: list[UUID]
    formal_artifacts: dict[str, UUID]


class OpenCutTimeline(BaseModel):
    duration_seconds: str
    frame_rate: int
    timebase: str
    aspect_ratio: str


class OpenCutManifest(BaseModel):
    schema_version: str
    adapter: str
    project_id: UUID
    official_line: str
    timeline: OpenCutTimeline
    tracks: list[OpenCutTrack]
    shots: list[OpenCutShot]


class FinalFilmPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_session_id: UUID
    expected_timeline_version: int = Field(ge=1)
    voice_selection: VoiceCommandSelection | None = None


class FinalFilmApproveBody(FinalFilmPreviewBody):
    preparation_fingerprint: str = Field(min_length=64, max_length=64)
    operation_keys: list[str] = Field(min_length=1)


class FinalFilmPrepareBody(FinalFilmPreviewBody):
    preparation_fingerprint: str = Field(min_length=64, max_length=64)
    command_authorization_ids: list[UUID]


class FinalFilmRenderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_session_id: UUID
    expected_timeline_version: int = Field(ge=1)
    name: str = Field(default="V1 Final Film", min_length=1, max_length=200)
