"""Frozen references for checking an approved MP4/SRT delivery without creating work."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class DeliveryPackage(BaseModel):
    episode_id: UUID | None
    episode_number: int | None = Field(default=None, strict=True, ge=1)
    edit_session_id: UUID | None = None
    timeline_version: int | None = None
    timeline_hash: str | None = None
    export_id: UUID | None = None
    render_node_run_id: UUID | None = None
    mp4_artifact_id: UUID | None = None
    srt_artifact_id: UUID | None = None
    mp4_content_hash: str | None = None
    srt_content_hash: str | None = None
    blockers: list[str]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AppliedEpisodeReceipt(_Frozen):
    proposal_id: UUID
    item_id: UUID
    episode_id: UUID
    episode_number: int = Field(strict=True, ge=1)
    episode_version: int = Field(strict=True, ge=1)
    decision_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class FlowCompletionGoal(_Frozen):
    rule_id: Literal[
        "all_required_steps_succeeded", "no_unresolved_external", "business_flow_completed_v1"
    ]


COMPLETION_RULES: TypeAdapter[list[FlowCompletionGoal]] = TypeAdapter(
    Annotated[list[FlowCompletionGoal], Field(min_length=1)]
)
