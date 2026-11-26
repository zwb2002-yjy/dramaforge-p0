"""Read-only production projections; requests never authorize execution."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.providers.transport_errors import public_error_summary


class NodeRunRead(BaseModel):
    id: UUID
    attempt_no: int
    status: str
    node_key: str
    input_hash: str
    result_artifact_id: UUID | None
    provider_cost: str
    output_summary: dict[str, object]
    input_snapshot: dict[str, object] = Field(default_factory=dict)
    source_evidence_redacted: bool = False
    idempotency_key: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_summary: str | None = None
    upstream_dependencies: list[UpstreamDependencyRead] = Field(default_factory=list)

    @field_validator("error_summary")
    @classmethod
    def sanitize_error_summary(cls, value: str | None) -> str | None:
        return public_error_summary(value)


class UpstreamDependencyRead(BaseModel):
    node_key: str
    run_id: UUID | None
    status: str
    result_artifact_id: UUID | None


class ArtifactRead(BaseModel):
    id: UUID
    object_key: str
    content_hash: str
    byte_size: int
    mime_type: str
    storage_state: str
    produced_by_run_id: UUID | None
    width: int | None
    height: int | None
    duration_seconds: str | None


class ProviderOperationRead(BaseModel):
    id: UUID
    node_run_id: UUID | None
    operation_kind: str
    actual_provider: str
    actual_model: str
    provider_request_id: str | None
    protocol_profile: str | None
    status: str
    request_fingerprint: str
    request_summary: dict[str, object]
    response_summary: dict[str, object]
    source_evidence_redacted: bool = False
    model_binding_id: UUID | None
    catalog_entry_id: UUID | None
    capability_manifest_hash: str | None
    connection_id: UUID | None
    provider_connection_revision_id: UUID | None
    credential_revision_id: UUID | None
    execution_path_version: str | None
    provider_cost: str | None
    currency: str
    submitted_at: str | None
    completed_at: str | None


class ProjectSnapshot(BaseModel):
    project_id: UUID
    name: str
    node_runs: list[NodeRunRead]
    artifacts: list[ArtifactRead]
    provider_operations: list[ProviderOperationRead]


class ProductionRunStatusRead(BaseModel):
    id: UUID
    status: str
    result_artifact_id: UUID | None
    error_code: str | None


class ProductionRunCancelRead(BaseModel):
    """Qualified cancellation receipt for one project-owned run."""

    id: UUID
    status: str
    cancellation_requested_at: datetime | None


class ProductionRunHistoryRead(ProductionRunStatusRead):
    node_key: str
    attempt_no: int
    shot_id: str | None
    execution_branch: str
    experiment_id: str | None
    created_at: datetime
    error_code: str | None
    error_summary: str | None

    @field_validator("error_summary")
    @classmethod
    def sanitize_error_summary(cls, value: str | None) -> str | None:
        return public_error_summary(value)


class ProductionStageRead(BaseModel):
    """Effective mainline attempts, never an inferred Formal or approval state."""

    node_key: str
    status_counts: dict[str, int]
    latest_failure: ProductionRunHistoryRead | None


class ProductionSummaryRead(BaseModel):
    project_id: UUID
    total_runs: int
    completed_runs: int
    running_runs: int
    failed_runs: int
    artifact_count: int
    recent_failures: list[ProductionRunHistoryRead]
    has_more_failures: bool
    stages: list[ProductionStageRead]


class ProductionRunPage(BaseModel):
    items: list[ProductionRunHistoryRead]
    next_cursor: str | None


class ProductionArtifactPage(BaseModel):
    items: list[ArtifactRead]
    next_cursor: str | None


class CandidateBranchOperationRead(BaseModel):
    id: UUID
    status: str
    provider_request_id: str | None


class CandidateBranchRunRead(ProductionRunHistoryRead):
    idempotency_key: str
    provider_operations: list[CandidateBranchOperationRead]


class CandidateBranchHistoryRead(BaseModel):
    """Persisted candidate branch and its recorded production lineage."""

    id: UUID
    project_id: UUID
    source_shot_id: UUID | None
    created_by: UUID
    idempotency_key: str
    name: str
    branch_type: str
    status: str
    source_artifact_ids: list[str]
    candidate_artifact_ids: list[str]
    comparison: dict[str, object]
    adopted_shot_ids: list[str]
    parameters: dict[str, object]
    selected_model: str | None
    created_at: datetime
    decided_at: datetime | None
    run_ids: list[UUID]
    promoted_run_id: UUID | None
    promoted_artifact_id: UUID | None
    downstream_run_ids: list[UUID]
    runs: list[CandidateBranchRunRead]


class CandidateBranchHistoryPage(BaseModel):
    items: list[CandidateBranchHistoryRead]
    next_cursor: str | None
