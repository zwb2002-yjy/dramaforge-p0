"""Identity frozen when an accepted Director plan stages domain execution."""

from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class PlannedExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    workspace_id: UUID
    actor_id: UUID
    master_run_id: UUID
    plan_id: UUID
    plan_revision: int = Field(strict=True, ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    control_epoch: int = Field(strict=True, ge=0)
    project_version: int = Field(strict=True, ge=1)
    command_key: str = Field(min_length=1, max_length=120)

    def same_run(self, other: Self) -> bool:
        """Whether two actions use the same project and controller identity."""
        return (
            self.project_id == other.project_id
            and self.workspace_id == other.workspace_id
            and self.actor_id == other.actor_id
            and self.master_run_id == other.master_run_id
        )
