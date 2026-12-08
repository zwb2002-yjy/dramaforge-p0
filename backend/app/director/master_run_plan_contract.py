"""Wire identity and digest of immutable MasterRun plans."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

PLAN_COMMAND = "director.master_run_plan_apply"
PLAN_SCHEMA_VERSION = "master_plan_v1"


class PlanConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_run_revision: int = Field(strict=True, ge=1)
    expected_control_epoch: int = Field(strict=True, ge=0)


def _canonical(value: object) -> str:
    """Stable JSON: sorted keys, preserved array order, no NaN/infinity."""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )


def plan_hash(schema_version: str, plan_data: dict[str, object]) -> str:
    return hashlib.sha256(
        _canonical({"schema_version": schema_version, "plan_data": plan_data}).encode()
    ).hexdigest()
