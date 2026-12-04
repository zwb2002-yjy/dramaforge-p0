"""Request and response types for models."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr

from app.providers.capability_summary import ModelCapabilitySummary
from app.providers.knowledge_projection import ModelKnowledgeRead
from app.providers.litellm_gateway.management import (
    GatewayReference,
)
from app.providers.manifest import CapabilitySpec


class CapabilityRead(BaseModel):
    id: str
    display_name: str


class ModelRead(BaseModel):
    id: str
    provider_id: str
    display_name: str
    enabled: bool
    configured: bool
    available: bool
    availability_reason: str | None = None
    capabilities: list[str]
    # ``workspace``: a model behind one of this workspace's provider connections
    # (a media binding or a discovered text alias). ``installed``: process-level
    # catalog or gateway configuration. Normal settings surfaces offer only
    # workspace models so one model never appears under two identities.
    source: Literal["workspace", "installed"]


class ManifestRead(BaseModel):
    id: str
    provider_id: str
    model_name: str
    display_name: str
    execution_mode: str
    supports_cancel: bool
    capability_specs: dict[str, CapabilitySpec]


class CandidateIssueRead(BaseModel):
    code: str
    detail: str


class ModelCandidateRead(BaseModel):
    model_binding_id: UUID
    provider: str
    profile: str
    model_id: str
    display_name: str
    purpose: str
    eligible: bool
    #: Quality certification (human-accepted representative artifact). Reported
    #: for the model pickers; it never blocks normal execution or experiments.
    certified: bool
    supported_capabilities: list[str]
    unmet_preferences: list[str]
    evidence: dict[str, bool]
    issues: list[CandidateIssueRead]
    estimated_cost: dict[str, Any] | None


class ModelBindingOptionRead(BaseModel):
    id: UUID
    media_type: str
    purpose: str
    model_id: str
    enabled: bool
    connection_name: str
    voice_ids: list[str] = Field(default_factory=list)


class ProviderPluginModelRead(BaseModel):
    catalog_entry_id: UUID
    capability_manifest_hash: str
    model_id: str
    display_name: str
    media_type: str
    model_revision: str
    lifecycle: str
    implementation_status: str
    catalog_source: str
    capabilities: list[str]
    option_schema: dict[str, object]
    capability_summary: ModelCapabilitySummary
    knowledge: ModelKnowledgeRead | None = None
    new_create_blocker: str | None = None


class ProviderPluginRead(BaseModel):
    provider_type: str
    protocol_profile: str
    display_name: str
    default_base_url: str
    # ``text`` plugins expose discovered chat models directly; ``media`` plugins
    # need a catalog contract match and a model binding before execution.
    kind: Literal["media", "text"]
    implemented: bool
    auth_modes: list[str] = Field(default_factory=lambda: ["bearer"])
    manual_model_ids: bool = False
    paid_capabilities: list[str]
    capabilities: list[str]
    model_list_path: str
    models: list[ProviderPluginModelRead]


class ConnectionCreate(BaseModel):
    provider_type: str = Field(default="agnes", min_length=1, max_length=40)
    display_name: str = Field(default="", max_length=120)
    protocol_profile: str = Field(default="agnes_cn_v1", min_length=1, max_length=80)
    base_url: str | None = Field(default=None, max_length=240)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    auth_mode: Literal["bearer", "none"] = "bearer"
    enabled: bool = True


class ConnectionPatch(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=240)
    enabled: bool | None = None


class CredentialWrite(BaseModel):
    api_key: SecretStr = Field(min_length=1, max_length=4096)


class ConnectionRead(BaseModel):
    id: UUID
    workspace_id: UUID
    provider_type: str
    display_name: str
    base_url: str
    protocol_profile: str
    auth_mode: Literal["bearer", "none"] = "bearer"
    enabled: bool
    credential_configured: bool
    credential_key_version: str | None
    verification_status: str
    verified_at: datetime | None
    connection_revision_id: UUID
    gateway_ref: GatewayReference | None = None


class ProbeRequest(BaseModel):
    capability: Literal[
        "auth_models",
        "image_t2i",
        "image_i2i",
        "video_i2v",
        "video_poll_download",
    ]
    model_binding_id: UUID | None = None
    reference_artifact_id: UUID | None = None
    remote_task_id: str | None = None
    remote_query_kind: Literal["video_id", "task_id"] | None = None


class ProbeRead(BaseModel):
    probe_id: UUID
    capability: str
    status: str
    evidence_level: str
    http_status: int | None
    provider_request_id: str | None
    reference_artifact_id: UUID | None
    model_binding_id: UUID | None
    remote_query_kind: str | None
    request_fingerprint: str
    tested_at: datetime
    error_code: str | None
    discovered_model_ids: list[str]
    connection_revision_id: UUID | None


class ModelBindingCreate(BaseModel):
    media_type: Literal["image", "video", "voice"]
    model_id: str = Field(min_length=1, max_length=160)
    purpose: Literal["keyframe", "video", "voice"]
    capability_contract_id: UUID | None = None
    enabled: bool = True


class GenerationEvidenceRead(BaseModel):
    connection_revision_id: UUID
    verified: bool


class ModelBindingRead(BaseModel):
    id: UUID
    connection_id: UUID
    media_type: str
    model_id: str
    purpose: str
    enabled: bool
    documented: bool
    contract_tested: bool
    account_verified: bool
    quality_gated: bool
    catalog_entry_id: UUID | None
    capability_manifest_hash: str | None
    remote_resource_kind: str | None
    remote_resource_id: str | None
    invoke_model_value: str | None
    generation_evidence: GenerationEvidenceRead | None = None


class ProjectBindingRead(BaseModel):
    id: UUID
    project_id: UUID
    purpose: str
    model_binding_id: UUID
    selection_strategy: str


class ProjectBindingDetailRead(ProjectBindingRead):
    """Project binding plus the model identity it currently points at.

    The settings surface has to answer "which model serves this purpose?"; without
    the read model the page could only print a raw binding id, and a refresh lost
    the answer entirely (decision 2026-09-19: add a read-only project binding API).
    """

    model_id: str | None = None
    display_name: str | None = None
    provider_type: str | None = None
    model_binding_enabled: bool | None = None


class QualityEvidenceWrite(BaseModel):
    node_run_id: UUID
    artifact_id: UUID


class QualityEvidenceRead(BaseModel):
    id: UUID
    model_binding_id: UUID
    node_run_id: UUID
    artifact_id: UUID
    evidence_kind: str
    policy_id: str
    score: Decimal | None
    approved_by: UUID
    created_at: datetime


class DestinationRead(BaseModel):
    id: UUID
    binding_ref: str
    revision: int
    configuration_hash: str
    processing_location: str
    route_manifest: dict[str, object]
    purposes: list[str]
    declaration_hash: str
    location_evidence: dict[str, object]
    created_at: datetime


class DestinationWrite(BaseModel):
    binding_ref: str = Field(min_length=1, max_length=200)
    expected_revision: int = Field(ge=0)
    expected_configuration_hash: str = Field(min_length=64, max_length=64)
    processing_location: Literal["local", "external", "unknown"]
    purposes: list[str] = Field(min_length=1, max_length=100)
    additional_result_origins: list[str] = Field(default_factory=list, max_length=8)
