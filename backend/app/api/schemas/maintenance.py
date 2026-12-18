"""Request and response types for maintenance."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class RecoveryItemRead(BaseModel):
    """One replayable failure as shown in Settings -> Advanced recovery."""

    kind: Literal["director_wakeup", "outbox_dead_letter", "media_node_run"]
    id: UUID
    project_id: UUID | None
    label: str
    detail: str
    attempts: int
    failed_at: datetime


class RecoveryListRead(BaseModel):
    items: list[RecoveryItemRead]


class DirectorWakeupReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    expected_dead_letter_at: datetime


class OutboxDeadLetterReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_dead_lettered_at: datetime


class MediaNodeRunReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    expected_failed_at: datetime


class RecoveryReplayRead(BaseModel):
    """Result of one replay; ``applied`` is False when nothing was left to do."""

    kind: Literal["director_wakeup", "outbox_dead_letter", "media_node_run"]
    id: UUID
    applied: bool
    replayed_at: datetime = Field(description="Server time of the accepted replay")


class WorkerTickResponse(BaseModel):
    processed: int
    role: str = "worker"
