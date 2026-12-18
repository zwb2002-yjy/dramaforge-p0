"""Persisted source evidence shared by production and its consumers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, NamedTuple, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from app.shared.errors import ValidationAppError

PRODUCTION_SOURCE_GRANTS = "production_source_evidence"
MEDIA_CONTEXT_SOURCE_EVIDENCE = "production_context_source_evidence"
RENDER_CONTEXT_SOURCE_EVIDENCE = "render_context_source_evidence"
PLAN_SOURCE_BASIS = "source_basis"
MEDIA_PLAN_CONTEXT_SOURCES = "context_sources"
RENDER_PLAN_CONTEXT_SOURCES = "render_context_sources"
INTERNAL_PRODUCTION_SOURCE_FIELDS = frozenset({
    PRODUCTION_SOURCE_GRANTS,
    MEDIA_CONTEXT_SOURCE_EVIDENCE,
    RENDER_CONTEXT_SOURCE_EVIDENCE,
    PLAN_SOURCE_BASIS,
    MEDIA_PLAN_CONTEXT_SOURCES,
    RENDER_PLAN_CONTEXT_SOURCES,
})
MAX_PRODUCTION_INPUTS = 1000
MAX_MEDIA_CONTEXT_SOURCES = 128
STORY_MEDIA_SOURCES = "formal_story_media_sources"
EMPTY_AGENT_SOURCE_BASIS_HASH = "e0c6f245713f314ef06a5c1f26d39fafccaf1ecf94cd03d6b373c256c4d2364b"
SOURCE_ADMISSION_FAILURES = frozenset({
    "CONTEXT_SOURCE_UNPROVEN",
    "EGRESS_EXTERNAL_CLOUD_DISABLED",
    "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE",
    "MEDIA_CONTEXT_SOURCE_UNSUPPORTED",
    "MEDIA_CONTEXT_SOURCE_UNAVAILABLE",
    "PRODUCTION_SOURCE_EVIDENCE_INVALID",
    "RENDER_CONTEXT_SOURCE_CHANGED",
    "RENDER_CONTEXT_SOURCE_UNAVAILABLE",
    "SOURCE_USE_AI_DISABLED",
    "SOURCE_USE_BLOCKED",
    "SOURCE_USE_CONTEXT_UNPROVEN",
})


class ExecutionIdentityReference(BaseModel):
    """Sanitized reference identity; never stores bytes or a delivery URL."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: str = Field(min_length=1, max_length=80)
    artifact_id: UUID
    mime_type: str = Field(min_length=1, max_length=120)
    fingerprint: str | None = Field(default=None, max_length=128)


class ProductionSourceGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    role: str = Field(min_length=1, max_length=80)
    input_role: str = Field(min_length=1, max_length=40)
    source_revisions: dict[UUID, UUID] = Field(max_length=1024)
    segment_run_id: UUID | None = None


class PublicContextAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["public_asset"] = "public_asset"
    source_projects: dict[UUID, UUID] = Field(min_length=1, max_length=1024)
    public_asset_link_id: UUID
    publication_item_id: UUID
    link_version: int = Field(strict=True, ge=1)
    publication_revision: int = Field(strict=True, ge=1)


class KnowledgeContextPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    version: int = Field(strict=True, ge=1)


class KnowledgeContextAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["published_knowledge"] = "published_knowledge"
    source_kind: Literal["file", "knowledge_only"]
    source_projects: dict[UUID, UUID] = Field(max_length=1)
    knowledge_entry_id: UUID
    knowledge_revision_id: UUID
    knowledge_head_revision_id: UUID
    knowledge_content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    pins: dict[Literal["creation", "external_processing", "export"], KnowledgeContextPin] = Field(
        min_length=2, max_length=3,
    )

    @model_validator(mode="after")
    def required_pins(self) -> Self:
        if not {"creation", "external_processing"}.issubset(self.pins):
            raise ValueError("Knowledge needs its original pin and a creation pin")
        if (self.source_kind == "knowledge_only") != (not self.source_projects):
            raise ValueError("Only source-free published knowledge has no source project")
        return self


class LibraryContextAccess(BaseModel):
    """A frozen text source used for production, without a wire media input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["library"] = "library"
    source_kind: Literal["knowledge", "public_asset", "project_file", "research", "asset"]
    scope: Literal["institution", "project"]
    doc_id: UUID
    revision_id: UUID
    chunk_id: UUID | None = None
    content_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    asset_version: int | None = Field(
        default=None, strict=True, ge=1, exclude_if=lambda value: value is None,
    )
    source_projects: dict[UUID, UUID] = Field(default_factory=dict, max_length=0)

    @model_validator(mode="after")
    def exact_passage(self) -> Self:
        if (self.chunk_id is None) != (self.content_hash is None):
            raise ValueError("A library passage needs both an identity and hash")
        if (self.scope == "institution") != (self.source_kind in {"knowledge", "public_asset"}):
            raise ValueError("The library source kind must match its scope")
        if self.source_kind == "asset":
            if self.asset_version is None or self.doc_id != self.revision_id or self.chunk_id:
                raise ValueError("Asset metadata must name its original asset and version")
        elif self.asset_version is not None:
            raise ValueError("Only project asset metadata has an asset version")
        return self


class MediaContextSourceGrant(BaseModel):
    """A genuine input to the provider prompt, distinct from a wire reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    origin_turn_id: UUID
    origin_snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact_id: UUID | None = None
    file_revision_id: UUID | None = None
    native_producer_run_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_role: str = Field(pattern=r"^context:[0-9]{1,3}$")
    source_revisions: dict[UUID, UUID] = Field(max_length=1024)
    access: Annotated[
        PublicContextAccess | KnowledgeContextAccess | LibraryContextAccess,
        Field(discriminator="kind"),
    ] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if isinstance(self.access, LibraryContextAccess):
            if (
                self.artifact_id is not None or self.file_revision_id is not None
                or self.native_producer_run_id is not None or self.source_revisions
                or self.content_hash != (self.access.content_hash or self.origin_snapshot_hash)
            ):
                raise ValueError("A library text input names only its immutable source")
            return self
        if self.native_producer_run_id is not None:
            if (
                self.artifact_id is None or self.file_revision_id is not None
                or self.source_revisions or self.access is not None
            ):
                raise ValueError("A native source-free input names its original artifact producer")
            return self
        if isinstance(self.access, KnowledgeContextAccess) and self.access.source_kind == (
            "knowledge_only"
        ):
            if (
                self.artifact_id is not None or self.file_revision_id is not None
                or self.source_revisions or self.content_hash != self.access.knowledge_content_hash
            ):
                raise ValueError("Source-free knowledge names only its published version")
            return self
        if (
            not self.source_revisions
            or (self.artifact_id is None) == (self.file_revision_id is None)
        ):
            raise ValueError("Context inputs name exactly one real artifact or file revision")
        if self.file_revision_id is not None and len(self.source_revisions) != 1:
            raise ValueError("A file input names its exact declaration")
        if self.access is not None and (
            self.access.source_projects.keys() != self.source_revisions.keys()
            or (isinstance(self.access, PublicContextAccess) != (self.artifact_id is not None))
        ):
            raise ValueError("Cross-project admission must name each exact source scope")
        return self


class ContextSourceEdge(NamedTuple):
    revision_id: UUID
    project_id: UUID
    access_kind: Literal["private", "public_asset", "published_knowledge"]
    access_basis: dict[str, object]


def context_source_edges(
    grants: Sequence[MediaContextSourceGrant], *, project_id: UUID,
) -> dict[tuple[str, UUID], ContextSourceEdge]:
    """Use the same declaration identities for media and local render results."""
    edges: dict[tuple[str, UUID], ContextSourceEdge] = {}
    for grant in grants:
        access = grant.access
        if isinstance(access, LibraryContextAccess):
            continue
        basis = access.model_dump(mode="json", exclude={"source_projects"}) if access else {}
        for subject_id, revision_id in grant.source_revisions.items():
            edges[(grant.input_role, subject_id)] = ContextSourceEdge(
                revision_id,
                access.source_projects[subject_id] if access else project_id,
                access.kind if access else "private",
                basis,
            )
    return edges


def has_external_context(snapshot: Mapping[str, object]) -> bool:
    """Detect original external proofs even when no physical declaration edge exists."""
    plan = snapshot.get("workbench_plan")
    semantic = plan.get("semantic_intent") if isinstance(plan, dict) else None
    if isinstance(semantic, dict) and semantic.get(STORY_MEDIA_SOURCES):
        return True
    for key, field in (
        (MEDIA_CONTEXT_SOURCE_EVIDENCE, "sources"), (RENDER_CONTEXT_SOURCE_EVIDENCE, "grants"),
    ):
        proof = snapshot.get(key)
        if not isinstance(proof, dict):
            continue
        sources = proof.get(field)
        if isinstance(sources, list) and any(
            isinstance(source, dict) and source.get("access") is not None for source in sources
        ):
            return True
    return False


class MediaContextSourceEvidence(BaseModel):
    """The same exact-source admission stored in the NodeRun and operation marker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    plan_id: UUID | None = None
    plan_revision: int | None = Field(default=None, strict=True, ge=1)
    plan_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    episode_number: int | None = Field(default=None, strict=True, ge=1)
    generation_key: str | None = Field(default=None, min_length=1, max_length=80)
    workbench_plan_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    node_run_id: UUID
    source_basis_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_identity_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    egress: dict[str, object]
    sources: tuple[MediaContextSourceGrant, ...] = Field(
        max_length=MAX_MEDIA_CONTEXT_SOURCES,
    )

    @model_validator(mode="after")
    def ordered_grants(self) -> Self:
        planned = (self.plan_id, self.plan_revision, self.plan_hash,
                   self.episode_number, self.generation_key)
        if self.workbench_plan_fingerprint is None:
            if any(part is None for part in planned):
                raise ValueError("Media context requires its approved plan identity")
        elif any(part is not None for part in planned) or not self.sources:
            raise ValueError("Workbench context requires its own frozen plan and sources")
        if (
            [grant.input_role for grant in self.sources]
            != [f"context:{index}" for index in range(len(self.sources))]
            or sum(len(grant.source_revisions) for grant in self.sources) > 1024
            or bool(self.sources) == (self.source_basis_hash == EMPTY_AGENT_SOURCE_BASIS_HASH)
        ):
            raise ValueError("Media context declarations must be bounded and ordered")
        return self


_GRANTS = TypeAdapter(list[ProductionSourceGrant])
_REFERENCES = TypeAdapter(list[ExecutionIdentityReference])


def production_source_error() -> ValidationAppError:
    return ValidationAppError(
        "生产产物的来源证据不完整",
        details={"code": "PRODUCTION_SOURCE_EVIDENCE_INVALID"},
    )


def serialized_grants(grants: Sequence[ProductionSourceGrant]) -> list[dict[str, Any]]:
    return [grant.model_dump(mode="json", exclude_none=True) for grant in grants]


def load_production_source_grants(raw: object) -> list[ProductionSourceGrant]:
    if not isinstance(raw, list) or len(raw) > MAX_PRODUCTION_INPUTS:
        raise production_source_error()
    try:
        return _GRANTS.validate_python(raw)
    except ValidationError as exc:
        raise production_source_error() from exc


def production_references_match(raw: object, grants: Sequence[ProductionSourceGrant]) -> bool:
    """Compare the persisted, ordered execution references with their declaration records."""
    if not isinstance(raw, list) or len(raw) != len(grants) or len(raw) > MAX_PRODUCTION_INPUTS:
        return False
    try:
        references = _REFERENCES.validate_python(raw)
    except ValidationError:
        return False
    return all(
        ref.artifact_id == grant.artifact_id
        and ref.fingerprint == grant.content_hash
        and ref.role == grant.role
        and grant.input_role == f"reference:{index}"
        and grant.segment_run_id is None
        for index, (ref, grant) in enumerate(zip(references, grants, strict=True))
    )


def media_completion_grants(
    run_input: Mapping[str, object],
    operation_request: Mapping[str, object],
) -> list[ProductionSourceGrant]:
    """Read the original admission evidence without re-reading current declarations."""
    if (
        PRODUCTION_SOURCE_GRANTS not in run_input
        and PRODUCTION_SOURCE_GRANTS not in operation_request
    ):
        # Historical submissions may still settle their original result.
        return []
    raw = run_input.get(PRODUCTION_SOURCE_GRANTS)
    if raw != operation_request.get(PRODUCTION_SOURCE_GRANTS):
        raise production_source_error()
    identity = run_input.get("execution_identity")
    if not isinstance(identity, dict):
        raise production_source_error()
    grants = load_production_source_grants(raw)
    if not production_references_match(identity.get("resolved_references"), grants):
        raise production_source_error()
    return grants


def media_execution_hash(identity: object) -> str:
    try:
        encoded = json.dumps(
            identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise production_source_error() from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def media_context_completion_evidence(
    run_input: Mapping[str, object], operation_request: Mapping[str, object], *, node_run_id: UUID,
) -> MediaContextSourceEvidence | None:
    """Preserve the original closure on poll, download and settlement."""
    field = MEDIA_CONTEXT_SOURCE_EVIDENCE
    if field not in run_input and field not in operation_request:
        return None
    raw = run_input.get(field)
    if raw != operation_request.get(field):
        raise production_source_error()
    try:
        evidence = MediaContextSourceEvidence.model_validate(raw)
    except ValidationError as exc:
        raise production_source_error() from exc
    identity = run_input.get("execution_identity")
    scope = run_input.get("planned_execution")
    if evidence.workbench_plan_fingerprint is None:
        scope_matches = (
            isinstance(scope, dict)
            and scope.get("plan_id") == str(evidence.plan_id)
            and scope.get("plan_revision") == evidence.plan_revision
            and scope.get("plan_hash") == evidence.plan_hash
        )
    else:
        workbench = run_input.get("workbench_plan")
        semantic = workbench.get("semantic_intent") if isinstance(workbench, dict) else None
        scope_matches = (
            scope is None and isinstance(workbench, dict) and isinstance(semantic, dict)
            and bool(semantic.get(STORY_MEDIA_SOURCES))
            and workbench.get("plan_fingerprint") == evidence.workbench_plan_fingerprint
            and run_input.get("plan_fingerprint") == evidence.workbench_plan_fingerprint
        )
    if (
        evidence.node_run_id != node_run_id
        or not isinstance(identity, dict)
        or evidence.execution_identity_hash != media_execution_hash(identity)
        or not scope_matches
        or evidence.egress != operation_request.get("egress_admission")
    ):
        raise production_source_error()
    return evidence


def source_free_native_authorization(
    run_input: Mapping[str, object], operation_request: Mapping[str, object], *, node_run_id: UUID,
) -> bool:
    """Require positive original authorization before a result supplies new source context."""
    if (
        PRODUCTION_SOURCE_GRANTS not in run_input
        or PRODUCTION_SOURCE_GRANTS not in operation_request
    ):
        return False
    try:
        grants = media_completion_grants(run_input, operation_request)
        context = media_context_completion_evidence(
            run_input, operation_request, node_run_id=node_run_id,
        )
    except ValidationAppError:
        return False
    if any(grant.source_revisions for grant in grants):
        return False
    if run_input.get("planned_execution") is not None:
        return context is not None and all(
            source.native_producer_run_id is not None for source in context.sources
        )
    workbench = run_input.get("workbench_plan")
    semantic = workbench.get("semantic_intent") if isinstance(workbench, dict) else None
    request_hashes = (run_input.get("workbench_request_hash"), run_input.get("plan_fingerprint"))
    return (
        context is None
        and not (isinstance(semantic, dict) and semantic.get(STORY_MEDIA_SOURCES))
        and run_input.get("plan_control") is None
        and run_input.get("professional_unified") is True
        and all(
            isinstance(value, str) and len(value) == 64 and set(value) <= set("0123456789abcdef")
            for value in request_hashes
        )
    )
