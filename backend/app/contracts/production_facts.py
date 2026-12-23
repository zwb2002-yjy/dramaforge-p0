"""Committed production projections; no ORM or director engine types.

``NODE_RUN_STATUSES``/``PROVIDER_OPERATION_STATUSES`` are the single declaration
of the execution status vocabulary.  Every read projection of a ``NodeRun`` or
``ProviderOperation`` validates against them instead of re-declaring a list, and
no projection may invent a status the database cannot store.
``tests/unit/test_execution_fact_vocabulary.py`` pins the declared values to the
database enums, and ``tests/integration/test_alembic_metadata_pg.py`` pins the
metadata to the migrated PostgreSQL types, so the two ends cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol, Self, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from app.contracts.production_film import (
        CompleteFilmDialogueSpeaker,
        CompleteFilmSavedLastFrame,
    )

NodeRunStatus = Literal[
    "queued",
    "running",
    "cancel_requested",
    "cached",
    "completed",
    "completed_after_cancel",
    "failed",
    "cancelled",
]
ProviderOperationStatus = Literal[
    "created",
    "submission_started",
    "submitted",
    "running",
    "cancel_requested",
    "cancelled",
    "succeeded",
    "failed",
    "timed_out",
    "unknown_submission",
    "rejected",
]
NODE_RUN_STATUSES: tuple[NodeRunStatus, ...] = get_args(NodeRunStatus)
PROVIDER_OPERATION_STATUSES: tuple[ProviderOperationStatus, ...] = get_args(
    ProviderOperationStatus
)

# Decision subsets, never a second copy of the vocabulary: the annotation makes a
# misspelled or retired status a type error instead of a silently dead branch.
ACTIVE_NODE_RUN_STATUSES: frozenset[NodeRunStatus] = frozenset({
    "queued", "running", "cancel_requested",
})
# A NodeRun that produced its immutable output, including one that observed a
# cancellation request after finishing. Nothing else counts as a usable result.
SUCCESSFUL_NODE_RUN_STATUSES: frozenset[NodeRunStatus] = frozenset({
    "completed", "cached", "completed_after_cancel",
})
IN_FLIGHT_PROVIDER_STATUSES: frozenset[ProviderOperationStatus] = frozenset({
    "submission_started", "submitted", "running", "timed_out", "cancel_requested",
})


class ExecutionFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    project_id: UUID
    shot_id: UUID
    status: str
    stage: str
    result_artifact_id: UUID | None



class ExecutionTrackingFact(ExecutionFact):
    input_hash: str
    command_key: str
    shot_version: int | None
    model_resolution: dict[str, object]


@dataclass(frozen=True)
class FlowProductionGrant:
    id: UUID
    project_id: UUID
    actor_id: UUID
    shot_id: UUID | None
    asset_id: UUID | None
    command_key: str
    request_hash: str
    body: dict[str, object]
    status: str
    node_run_id: UUID | None


@dataclass(frozen=True)
class FlowExecutionObservation:
    id: UUID
    status: str
    error_code: str | None
    artifact_id: UUID | None
    segment_ids: tuple[UUID, ...]
    operations: tuple[tuple[UUID, str], ...]


@dataclass(frozen=True)
class FlowNodeActivity:
    node_run_id: UUID
    status: str
    error_code: str | None
    operation_status: str | None

    @property
    def occupies_generation_slot(self) -> bool:
        return (
            self.status in ACTIVE_NODE_RUN_STATUSES
            or self.status == "unknown_submission"
            or self.operation_status == "unknown_submission"
            or self.operation_status in IN_FLIGHT_PROVIDER_STATUSES
        )


@dataclass(frozen=True)
class RunProductionAnchor:
    node_run_id: UUID
    plan_id: UUID
    command_key: str
    linked_by_attempt: bool
    unresolved_external: bool


@dataclass(frozen=True)
class RunProductionScope:
    project_id: UUID
    actor_id: UUID
    master_run_id: UUID
    anchors: tuple[RunProductionAnchor, ...]
    unbound_unknown: int


@dataclass(frozen=True)
class RunProductionStop:
    in_flight_count: int = 0
    cancellation_requested_count: int = 0
    completed_count: int = 0
    completed_after_cancel_count: int = 0
    cancelled_count: int = 0
    cancelled_before_submission_count: int = 0
    unresolved_external_count: int = 0


class DiagnosticScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    actor_id: UUID
    workspace_id: UUID
    project_id: UUID
    scope_type: Literal["project", "story", "scene", "shot"]
    scope_entity_id: UUID
    expected_versions: dict[str, int] = Field(default_factory=dict)


class ExecutionDiagnosticsInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_id: UUID
    node_run_id: UUID | None = None
    limit: int = Field(default=5, ge=1, le=10, strict=True)
    before_run_id: UUID | None = None

    @model_validator(mode="after")
    def exact_or_page(self) -> Self:
        if self.node_run_id is not None and self.before_run_id is not None:
            raise ValueError("An exact run read cannot also use a page cursor")
        return self


class DiagnosticModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: Literal["provider_operation", "frozen_plan"]
    provider: str | None = None
    model: str | None = None
    binding_id: UUID | None = None
    connection_revision_id: UUID | None = None
    manifest_hash: str | None = None


class DiagnosticReview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["identity", "video_drift", "continuity"]
    artifact_id: UUID
    review_node_run_id: UUID | None
    review_artifact_id: UUID | None
    machine_status: Literal["passed", "warning", "blocked", "failed", "needs_human"] | None
    decision: Literal["approved", "rejected"] | None
    applies: bool
    blocked_reason: str | None
    visual_quality_evaluated: Literal[False] = False


class NodeRunFact(BaseModel):
    """The one projection of a stored NodeRun and its latest ProviderOperation.

    Every execution read surface publishes these facts and only renames them for
    its own public contract: ``ExecutionTraceRead`` (single-run trace),
    ``ShotExecutionTrace`` (Scene/Shot workbench) and ``ExecutionDiagnostic``
    (Director diagnostics).  Status, operation status, the outcome-unknown flag
    and the already-redacted error facts therefore come from one place, so two
    surfaces cannot disagree about the same run.  ``status``/``operation_status``
    are the declared vocabulary: a stored value outside it is a data-integrity
    error, never a status this layer invents.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_run_id: UUID
    node_key: str | None
    status: NodeRunStatus
    created_at: datetime
    finished_at: datetime | None
    result_artifact_id: UUID | None
    operation_id: UUID | None
    operation_attempt: int | None
    operation_status: ProviderOperationStatus | None
    operation_outcome_unknown: bool
    error_code: str | None
    error_summary: str | None


class ExecutionDiagnostic(BaseModel):
    """Director-facing projection of one ``NodeRunFact`` (see that model)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_run_id: UUID
    node_key: str | None
    status: str
    created_at: datetime
    finished_at: datetime | None
    result_artifact_id: UUID | None
    operation_id: UUID | None
    operation_attempt: int | None
    operation_status: str | None
    operation_outcome_unknown: bool
    error_code: str | None
    error_category: Literal[
        "authentication", "permission", "payment_required", "rate_limited",
        "provider_unavailable", "invalid_input", "submission_unknown", "input_changed",
        "unclassified",
    ] | None
    details_omitted: Literal[True] = True
    model: DiagnosticModel | None
    review: DiagnosticReview | None


class ExecutionDiagnosticsRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    shot_id: UUID
    items: list[ExecutionDiagnostic]
    next_before_run_id: UUID | None
    observed_versions: dict[str, int] = Field(default_factory=dict)


class ShotMediaCandidateReadPort(Protocol):
    """Read the committed lineage of one exact shot review candidate."""

    async def is_shot_media_candidate(
        self, *, project_id: UUID, shot_id: UUID, artifact_id: UUID, keyframe: bool,
    ) -> bool: ...


class ProductionRunPort(ShotMediaCandidateReadPort, Protocol):
    async def saved_dialogue_speaker(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID, shot_version: int,
    ) -> CompleteFilmDialogueSpeaker | None: ...

    async def saved_video_last_frame(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID,
    ) -> CompleteFilmSavedLastFrame | None: ...

    async def diagnostics(
        self, *, scope: DiagnosticScope, request: ExecutionDiagnosticsInput,
    ) -> ExecutionDiagnosticsRead: ...

    async def activity(
        self, project_id: UUID, node_run_ids: tuple[UUID, ...],
    ) -> tuple[FlowNodeActivity, ...]: ...

    async def first_send_never_started(self, project_id: UUID, node_run_id: UUID) -> bool: ...

    async def stop_status(self, scope: RunProductionScope) -> RunProductionStop: ...

    async def request_stop(self, scope: RunProductionScope) -> RunProductionStop: ...


class ExecutionTrackingReader(Protocol):
    """Read one committed run in the caller's existing project scope."""

    async def __call__(
        self, *, project_id: UUID, run_id: UUID,
    ) -> ExecutionTrackingFact: ...


FlowExecutionReader = Callable[[UUID, UUID], Awaitable[FlowExecutionObservation | None]]
AssetFlowGrantWriter = Callable[[], Awaitable[FlowProductionGrant]]
