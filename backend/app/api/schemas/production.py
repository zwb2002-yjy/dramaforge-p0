"""Request and response types for production."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.assets.schemas import reject_retired_shot_model_fields
from app.contracts.delivered_film import DeliveredFilmBase
from app.contracts.delivery_verification import (
    AppliedEpisodeReceipt,
    DeliveryPackage,
)
from app.contracts.director_shot_batch import ShotBatchPreview
from app.contracts.production_commands import ExecutionReceipt
from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    CompleteFilmPreview,
    FilmStepKey,
)
from app.director.film_model_choice import FilmModelChoice
from app.director.film_revision import FilmRevisionBase, FilmRevisionDiff
from app.director.promo_review import PromoCultureReviewRead
from app.director.workflows.workflow_read_models import (
    ProductionWorkflowOverview,
    ShotProductionWorkflowState,
)


class CompletionCheck(BaseModel):
    model_config = ConfigDict(extra="allow")
    rule_id: str
    satisfied: bool
    reason_code: str | None = None
    missing_episode_ranges: list[tuple[int, int]] = Field(default_factory=list)
    affected_episode_numbers: list[int] = Field(default_factory=list)
    story_receipts: list[AppliedEpisodeReceipt] = Field(default_factory=list)
    evidence_refs: list[DeliveryPackage] = Field(default_factory=list)


class VerificationRead(BaseModel):
    model_config = ConfigDict(extra="allow")
    source: Literal["system", "historical"]
    satisfied: bool
    checks: list[CompletionCheck]
    culture_review: PromoCultureReviewRead | None = None


class CompleteFilmRetryTarget(BaseModel):
    instance_id: UUID
    step_key: FilmStepKey


class RunRead(BaseModel):
    id: UUID
    project_id: UUID
    source_thread_id: UUID
    origin_turn_id: UUID
    goal: str
    status: str
    desired_state: str
    revision: int
    control_epoch: int
    current_plan_id: UUID | None
    current_plan_revision: int | None
    wait_reason: str | None
    deadline_at: datetime | None
    finished_at: datetime | None
    archived_at: datetime | None
    progress: dict[str, int]
    unresolved_external_count: int
    production_stop: dict[str, int] | None = None
    available_actions: list[str]
    last_verification: VerificationRead | None = None
    retryable_steps: list[CompleteFilmRetryTarget] = Field(default_factory=list)


class PlanRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, protected_namespaces=())
    id: UUID
    master_run_id: UUID
    revision: int
    schema_version: str
    plan_hash: str
    decision_ref: UUID
    created_at: datetime
    plan_data: dict[str, object]
    proposal_id: UUID
    decision_status: str
    complete_film: CompleteFilmPreview | None = None
    shot_batch: ShotBatchPreview | None = None
    film_revision: FilmRevisionDiff | None = None
    delivered_film_base: DeliveredFilmBase | None = None
    source_evidence_redacted: bool = False


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    reason: str = Field(default="", max_length=1000)


class CompleteFilmPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_run_revision: int = Field(strict=True, ge=1)
    film: CompleteFilmPlanInput
    base: FilmRevisionBase | None = None


class CompleteFilmModelChoiceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_run_revision: int = Field(strict=True, ge=1)
    base: FilmRevisionBase
    model_choice: FilmModelChoice


class CompleteFilmRetryRequest(CompleteFilmRetryTarget):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)


class ControlReceipt(BaseModel):
    master_run_id: UUID
    operation: str
    expected_revision: int
    result_revision: int
    status: str
    desired_state: str
    control_epoch: int
    unresolved_external_count: int | None
    production_stop: dict[str, int] | None = None
    reason: str | None = None


class RunPage(BaseModel):
    items: list[RunRead]
    next_offset: int | None


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    archived: bool = Field(strict=True)


class FlowScopeRead(BaseModel):
    type: str
    entity_id: UUID


class BusinessFlowRead(BaseModel):
    id: UUID
    master_run_id: UUID
    plan_id: UUID
    plan_revision: int
    definition_key: str
    definition_version: str
    revision: int
    status: str
    scope: FlowScopeRead
    wait_reason: str | None
    terminal_reason: str | None
    created_at: datetime
    finished_at: datetime | None


class PublicResultRef(BaseModel):
    kind: str
    id: UUID
    display_name: str


class FlowCompletionRead(BaseModel):
    rule_id: str | None
    satisfied: bool
    evidence_refs: list[PublicResultRef]


class BusinessStepRead(BaseModel):
    id: UUID
    instance_id: UUID
    step_key: str
    revision: int
    status: str
    required: bool
    dependencies: list[str]
    wait_reason: str | None
    completion: FlowCompletionRead
    result_refs: list[PublicResultRef]


class StepAttemptRead(BaseModel):
    id: UUID
    step_id: UUID
    attempt_no: int
    revision: int
    status: str
    action_kind: str
    node_run_id: UUID | None
    receipt: ExecutionReceipt | None
    result_refs: list[PublicResultRef]
    unresolved_external: bool
    error_code: str | None


class BusinessFlowPage(BaseModel):
    items: list[BusinessFlowRead]
    total: int
    next_offset: int | None


class BusinessStepPage(BaseModel):
    items: list[BusinessStepRead]
    total: int
    next_offset: int | None


class StepAttemptPage(BaseModel):
    items: list[StepAttemptRead]
    total: int
    next_offset: int | None


class ShotProductionWorkflowStateResponse(BaseModel):
    production_workflow_state: ShotProductionWorkflowState


class ProductionWorkflowOverviewResponse(BaseModel):
    overview: ProductionWorkflowOverview


class CapabilityCatalogItem(BaseModel):
    key: str
    display_name: str
    description: str
    metadata: dict[str, object] = Field(default_factory=dict)


class CapabilityCatalogBody(BaseModel):
    """The resolvable creative capability catalog (read-only)."""

    genres: list[CapabilityCatalogItem] = Field(default_factory=list)
    styles: list[CapabilityCatalogItem] = Field(default_factory=list)
    shot_languages: list[CapabilityCatalogItem] = Field(default_factory=list)
    quality_policies: list[CapabilityCatalogItem] = Field(default_factory=list)
    skills: list[CapabilityCatalogItem] = Field(default_factory=list)
    available_staged_strategies: list[str] = Field(default_factory=list)


class FreezeCreativeBody(BaseModel):
    """User-explicit creative capability selection to freeze."""

    model_config = ConfigDict(extra="forbid")

    genre_key: str | None = None
    style_key: str | None = None
    shot_language_key: str | None = None
    quality_policy_key: str | None = None
    skill_keys: list[str] = Field(default_factory=list)
    # Freeze target: a scene or a shot (exactly one).
    scene_id: UUID | None = None
    shot_id: UUID | None = None
    user_intent: dict[str, object] = Field(default_factory=dict)
    accepted_proposal: dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_exactly_one_target(self) -> FreezeCreativeBody:
        if (self.scene_id is None) == (self.shot_id is None):
            raise ValueError("freeze requires exactly one of scene_id or shot_id")
        if self.shot_id is not None:
            reject_retired_shot_model_fields(self.user_intent)
            reject_retired_shot_model_fields(self.accepted_proposal)
        return self


class CreativeStateResponse(BaseModel):
    creative_capabilities: dict[str, object]
    target: str
