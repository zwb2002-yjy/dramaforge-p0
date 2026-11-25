"""Persisted source evidence shared by production and its consumers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.shared.errors import ValidationAppError

PRODUCTION_SOURCE_GRANTS = "production_source_evidence"
MAX_PRODUCTION_INPUTS = 1000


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
