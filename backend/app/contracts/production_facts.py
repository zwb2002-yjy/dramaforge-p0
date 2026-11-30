"""Committed production projections; no ORM or director engine types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

ACTIVE_NODE_RUN_STATUSES = frozenset({"queued", "running", "cancel_requested"})
IN_FLIGHT_PROVIDER_STATUSES = frozenset({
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


class ProductionRunPort(Protocol):
    async def activity(
        self, project_id: UUID, node_run_ids: tuple[UUID, ...],
    ) -> tuple[FlowNodeActivity, ...]: ...

    async def first_send_never_started(self, project_id: UUID, node_run_id: UUID) -> bool: ...

    async def stop_status(self, scope: RunProductionScope) -> RunProductionStop: ...

    async def request_stop(self, scope: RunProductionScope) -> RunProductionStop: ...


FlowExecutionReader = Callable[[UUID, UUID], Awaitable[FlowExecutionObservation | None]]
AssetFlowGrantWriter = Callable[[], Awaitable[FlowProductionGrant]]
