"""Committed production projections; no ORM or director engine types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, ConfigDict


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


FlowExecutionReader = Callable[[UUID, UUID], Awaitable[FlowExecutionObservation | None]]
AssetFlowGrantWriter = Callable[[], Awaitable[FlowProductionGrant]]
