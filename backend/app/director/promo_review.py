"""Read shape of a historical promotional film review."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class PromoCultureReviewRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: UUID
    item_id: UUID
    status: Literal["pending", "accepted", "rejected"]
    export_id: UUID
    timeline_version: int
