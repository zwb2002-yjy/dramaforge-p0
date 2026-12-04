"""Request and response types for knowledge."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.assets.knowledge_public import KnowledgeRevisionRead
from app.assets.library_contracts import LibraryItem, LibraryPermission, SearchHit
from app.contracts.egress_preview import EgressPreview


class SourceNoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=240)
    public_url: str | None = Field(default=None, max_length=2_000)
    locator_note: str | None = Field(default=None, max_length=1_000)


class SourceLinkWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID
    research_revision_id: UUID


class KnowledgeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    workspace_id: UUID
    kind: str = Field(max_length=24)
    operation: str = Field(default="publish", max_length=16)
    title: str = Field(min_length=1, max_length=240)
    body: dict[str, object]
    allowed_uses: list[str] | None = Field(default=None, max_length=20)
    allow_ai: bool | None = None
    tags: list[str] | None = Field(default=None, max_length=20)
    public_source_notes: list[SourceNoteInput] = Field(default_factory=list, max_length=20)
    source_links: list[SourceLinkWrite] = Field(default_factory=list, max_length=20)


class KnowledgeAppend(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    operation: str = Field(default="publish", max_length=16)
    title: str = Field(min_length=1, max_length=240)
    body: dict[str, object]
    allowed_uses: list[str] | None = Field(default=None, max_length=20)
    tags: list[str] | None = Field(default=None, max_length=20)
    public_source_notes: list[SourceNoteInput] | None = Field(default=None, max_length=20)
    source_links: list[SourceLinkWrite] = Field(default_factory=list, max_length=20)


class KnowledgeWithdraw(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)


class KnowledgeReceiptRead(BaseModel):
    entry_id: UUID
    revision_id: UUID
    result_entry_version: int
    publication_status: str
    content_hash: str


class KnowledgeEntryRead(BaseModel):
    shared_content_state: Literal["complete", "filtered", "unavailable"]
    id: UUID
    kind: str
    version: int
    publication_status: str
    current_revision_id: UUID | None
    title: str | None
    summary: str | None
    allowed_uses: list[str]
    updated_at: datetime | None


class KnowledgeEntryPage(BaseModel):
    items: list[KnowledgeEntryRead]
    total: int
    next_offset: int | None


class KnowledgeRevisionPage(BaseModel):
    items: list[KnowledgeRevisionRead]
    total: int
    next_offset: int | None


class ReferenceWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    knowledge_entry_id: UUID
    knowledge_revision_id: UUID
    allowed_use: str = Field(max_length=40)


class ReferencePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    attached: bool


class ReferenceReadModel(BaseModel):
    id: UUID
    project_id: UUID
    knowledge_entry_id: UUID
    knowledge_revision_id: UUID
    allowed_use: str
    version: int
    detached_at: datetime | None
    availability: str


class ReferencePage(BaseModel):
    items: list[ReferenceReadModel]
    total: int
    next_offset: int | None


class SourceCapabilityFormat(BaseModel):
    format: str
    extensions: list[str]
    available: bool
    max_bytes: int
    max_duration_ms: int | None
    max_pixels: int | None
    supported_processing: list[str]
    limitations: list[str]


class SourceCapabilitiesRead(BaseModel):
    profile_revision: str
    formats: list[SourceCapabilityFormat]
    components: dict[str, bool]
    auto_analysis: dict[str, object]


class ExtractionSummary(BaseModel):
    id: UUID
    file_revision_id: UUID
    attempt: int
    parser_key: str
    parser_version: str
    extraction_schema_version: int
    content_hash: str
    coverage: dict[str, object]
    completed_at: datetime


class ExtractionRead(ExtractionSummary):
    processor_evidence: dict[str, object]


class SourceFragmentRead(BaseModel):
    id: UUID
    extraction_id: UUID
    file_revision_id: UUID
    ordinal: int
    locator_kind: str
    locator: dict[str, object]
    extraction_schema_version: int
    text_content: str
    content_hash: str
    extraction_method: str
    processor_ref: str
    evidence_meta: dict[str, object]
    source_available: bool
    limitations: list[str] = Field(default_factory=list)


class SourceFragmentPage(BaseModel):
    items: list[SourceFragmentRead]
    total: int
    next_offset: int | None


class ProjectFileRead(BaseModel):
    id: UUID
    project_id: UUID
    filename: str
    version: int
    content_version: int
    revision_id: UUID
    revision_number: int
    content_hash: str
    byte_size: int
    status: str
    attempt: int
    error_code: str | None
    current_extraction_id: UUID | None
    source_available: bool
    created_at: datetime


class SourceRevisionRead(BaseModel):
    source: ProjectFileRead
    extraction: ExtractionSummary | None
    source_available: bool


class SourceRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_file_version: int = Field(ge=1)
    expected_attempt: int = Field(ge=1)
    expected_extraction_id: UUID | None = None
    processor_profile_revision: str = Field(min_length=64, max_length=64)


class ExtractionAcceptanceRead(BaseModel):
    file_revision_id: UUID
    accepted_attempt: int
    event_id: UUID
    processor_profile_revision: str
    action: str


class CitationRead(BaseModel):
    filename: str
    file_version: int
    extraction_schema_version: int
    locator: dict[str, object]
    id: UUID
    source_fragment_id: UUID
    file_revision_id: UUID
    claim_key: str
    locator_override: dict[str, object] | None
    quoted_text: str
    source_available: bool
    extraction_method: str
    limitations: list[str] = Field(default_factory=list)


class CitationWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_fragment_id: UUID
    file_revision_id: UUID
    claim_key: str = Field(default="root", max_length=120)
    locator_override: dict[str, object] | None = None
    quoted_text: str = Field(default="", max_length=20_000)


class RevisionSummary(BaseModel):
    id: UUID
    number: int
    origin: str
    verification: str
    content_hash: str
    summary: str
    created_at: datetime


class ResearchResultRead(BaseModel):
    id: UUID
    project_id: UUID
    kind: str
    version: int
    archived_at: datetime | None
    current_revision_id: UUID | None
    current: RevisionSummary | None


class ResearchRevisionRead(RevisionSummary):
    result_id: UUID
    body: dict[str, object]
    base_revision_id: UUID | None
    restores_revision_id: UUID | None
    accepts_revision_id: UUID | None
    applied_result_version: int | None
    citations: list[CitationRead]


class ResearchResultPage(BaseModel):
    items: list[ResearchResultRead]
    total: int
    next_offset: int | None


class RevisionPage(BaseModel):
    items: list[RevisionSummary]
    total: int
    next_offset: int | None


class ResearchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    kind: str
    body: dict[str, object]
    verification: str = "unverified"
    citations: list[CitationWrite] = Field(default_factory=list)


class ResearchVersioned(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    base_revision_id: UUID | None = None
    body: dict[str, object]
    verification: str = "unverified"
    citations: list[CitationWrite] = Field(default_factory=list)


class ResearchAccept(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    base_revision_id: UUID | None = None
    candidate_revision_id: UUID


class ResearchRestore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    base_revision_id: UUID | None = None
    restore_revision_id: UUID


class ResearchArchive(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    archived: bool


class ResearchReceiptRead(BaseModel):
    result_id: UUID
    revision_id: UUID
    result_version: int
    revision_number: int
    origin: str
    content_hash: str


class TargetResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: UUID
    base_revision_id: UUID | None = None


class AnalysisPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_extraction_id: UUID
    expected_file_version: int = Field(ge=1)
    category_set: list[str] = Field(default_factory=list, max_length=6)
    target_results: list[TargetResultInput] = Field(default_factory=list, max_length=100)
    requested_text_model_id: str | None = Field(default=None, max_length=200)


class AnalysisPreviewRead(BaseModel):
    egress: EgressPreview
    preview_fingerprint: str
    source_revision_id: UUID
    source_extraction_id: UUID
    input_versions: dict[str, object]
    model_identity: dict[str, object] | None
    source_use_summary: dict[str, object]
    max_model_calls: int
    missing_categories: list[str]
    blockers: list[str]
    expires_at: datetime


class AnalysisSummary(BaseModel):
    id: UUID
    file_revision_id: UUID
    source_extraction_id: UUID
    coverage: dict[str, object]
    category_outcomes: dict[str, object]
    manifest_hash: str
    completed_at: datetime


class AnalysisResultRead(BaseModel):
    result_id: UUID
    revision_id: UUID
    category: str
    disposition: str


class AnalysisDetail(AnalysisSummary):
    results: list[AnalysisResultRead]


class AnalysisPage(BaseModel):
    items: list[AnalysisSummary]
    total: int
    next_offset: int | None


class AnalysisResultPage(BaseModel):
    items: list[AnalysisResultRead]
    total: int
    next_offset: int | None


class AnalysisAcceptanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    preview: AnalysisPreviewInput
    preview_fingerprint: str = Field(min_length=64, max_length=64)


class ResearchAcceptanceRead(BaseModel):
    master_run_id: UUID | None
    flow_instance_id: UUID | None
    turn_id: UUID
    accepted_revision: str
    read_url: str


class PublicItemRead(BaseModel):
    id: UUID
    media_kind: str
    role: str
    mime_type: str | None
    width: int | None
    height: int | None
    duration_ms: int | None
    preview_available: bool


class PublicAssetReadModel(BaseModel):
    id: UUID
    kind: str
    safe_name: str
    safe_description: str
    style_labels: list[str]
    publication_hash: str
    revision: int
    status: str
    usable: bool
    reason_codes: list[str]
    items: list[PublicItemRead]
    created_at: datetime


class PublicAssetPage(BaseModel):
    items: list[PublicAssetReadModel]
    total: int
    next_offset: int | None


class PublicItemPage(BaseModel):
    items: list[PublicItemRead]
    total: int
    next_offset: int | None


class PublicAssetPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    withdrawn: bool


class PublicLinkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    publication_id: UUID
    local_label: str = Field(default="", max_length=160)


class PublicLinkPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    local_label: str | None = Field(default=None, max_length=160)
    attached: bool | None = None


class PublicLinkReadModel(BaseModel):
    id: UUID
    project_id: UUID
    publication_id: UUID
    local_label: str
    version: int
    detached_at: datetime | None
    availability: str


class PublicLinkPage(BaseModel):
    items: list[PublicLinkReadModel]
    total: int
    next_offset: int | None


UsePurpose = Literal["research", "creation", "library_reference", "external_processing", "export"]


SourceUseState = Literal["unreviewed", "declared", "revoked"]


class SourceUseRead(BaseModel):
    subject_id: UUID | None
    version: int
    current_revision_id: UUID | None
    state: SourceUseState
    allowed_uses: list[str]
    statement: str
    evidence_note: str


class SourceUseWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=0, strict=True)
    state: Literal["declared", "revoked"]
    allowed_uses: list[UsePurpose] = Field(default_factory=list, max_length=20)
    statement: str = Field(default="", max_length=4000)
    evidence_note: str = Field(default="", max_length=4000)


class SourceUseReceipt(BaseModel):
    subject_id: UUID
    revision_id: UUID
    result_version: int
    state: SourceUseState
    content_hash: str


class ImpactItem(BaseModel):
    kind: str
    id: str
    usage: str
    status: str


class SourceUseImpact(BaseModel):
    other_project_uses_count: int
    items: list[ImpactItem]
    next_cursor: str | None


EgressMode = Literal["current", "local_only", "allowlisted"]


class EgressPolicyRead(BaseModel):
    revision: int
    revision_id: UUID | None
    mode: EgressMode
    allowed_destination_revision_ids: list[str]
    allowed_purposes: list[str]
    policy_hash: str | None


class EgressPolicyPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0, strict=True)
    mode: EgressMode
    allowed_destination_revision_ids: list[str] = Field(default_factory=list, max_length=100)
    allowed_purposes: list[str] = Field(default_factory=list, max_length=100)


class LibraryItemPage(BaseModel):
    items: list[LibraryItem]
    total: int
    next_offset: int | None


class LibraryChunkPage(BaseModel):
    items: list[SearchHit]
    total: int
    next_offset: int | None


class LibraryPermissionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permission: LibraryPermission
    expected_permission_revision: int = Field(ge=1, strict=True)


class LibraryPermissionRead(BaseModel):
    permission: LibraryPermission
    permission_revision: int


class ProjectCloudAccess(BaseModel):
    allow_external_cloud: bool
    permission_revision: int


class ProjectCloudAccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_external_cloud: bool
    expected_permission_revision: int = Field(ge=1, strict=True)
