"""Invocation evidence, structured output parsing and cost reporting for Director text."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.turn_models import DirectorTurn
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import RegisteredModel
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS


class DirectorInvocationEvidence(BaseModel):
    """Safe identity returned with a proposal; no credential or raw wire data."""

    model_config = ConfigDict(extra="forbid")

    turn_id: UUID
    request_key: str
    context_hash: str = Field(min_length=64, max_length=64)
    output_hash: str = Field(min_length=64, max_length=64)
    slot: ModelSlot
    model_id: str
    model_binding_ref: str
    actual_model: str | None = None
    transport_status: Literal["succeeded"] = "succeeded"
    token_usage: dict[str, object] = Field(default_factory=dict)
    reported_cost: str | None = None
    cost_status: Literal["unknown", "reported"]
    currency: str = "USD"
    schema_repair_count: int = Field(ge=0, le=1)


@dataclass(frozen=True)
class StructuredDirectorTextResult[OutputT: BaseModel]:
    value: OutputT
    turn: DirectorTurn
    evidence: DirectorInvocationEvidence
    turn_created: bool


@dataclass(frozen=True)
class DirectorTextSourceAdmission:
    basis: dict[str, object]
    admissions: list[dict[str, object]]
    formal_reads: list[dict[str, object]]


type DirectorTextSourceCheck = Callable[
    [AsyncSession, DirectorTurn], Awaitable[DirectorTextSourceAdmission]
]


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _safe_json(value: object) -> object:
    """Coerce allowlisted provider metadata into JSON values without secrets."""

    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _safe_json(nested) for key, nested in value.items()}
    if isinstance(value, list | tuple):
        return [_safe_json(nested) for nested in value]
    return str(value)


def _error_code(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details.get("code"):
        return str(details["code"])
    return type(exc).__name__


def _bounded_error(exc: Exception) -> str:
    return f"{_error_code(exc)}: {str(exc)}"[:2000]


def _model_binding_ref(*, slot: ModelSlot, resolved: object) -> str:
    profile_id = getattr(resolved, "profile_id", None)
    profile_version = getattr(resolved, "profile_version", None)
    model_id = str(getattr(resolved, "model_id", ""))
    if profile_id is not None:
        return f"production-model-profile:{profile_id}@{profile_version}:{slot}"
    return f"{getattr(resolved, 'source', 'unknown')}:{model_id}:{slot}"


class _TextBindingFacts(Protocol):
    @property
    def source(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def profile_id(self) -> UUID | None: ...

    @property
    def profile_version(self) -> int | None: ...

    @property
    def native_options(self) -> Mapping[str, object]: ...


def _structured_text_resolution(
    slot: ModelSlot, resolved: _TextBindingFacts, registered: RegisteredModel,
) -> dict[str, object]:
    if registered.adapter is None:
        raise ValidationAppError(
            "Selected text model is a read-only contract",
            details={"code": "DIRECTOR_TEXT_MODEL_UNAVAILABLE"},
        )
    metadata = registered.manifest.metadata
    backend = metadata.get("backend")
    return {
        "slot": str(slot),
        "source": resolved.source,
        "model_id": resolved.model_id,
        "profile_id": str(resolved.profile_id) if resolved.profile_id else None,
        "profile_version": resolved.profile_version,
        "model_binding_ref": _model_binding_ref(slot=slot, resolved=resolved),
        "connection_revision_id": metadata.get("connection_revision_id"),
        "credential_revision_id": metadata.get("credential_revision_id"),
        "provider_id": registered.adapter.provider_id,
        "manifest_version": registered.manifest.manifest_version,
        "backend": _safe_json(backend) if isinstance(backend, dict) else {},
        "gateway_reference": _safe_json(metadata.get("gateway_reference", {})),
        **({"text_context_budget": _safe_json(metadata["text_context_budget"])}
           if "text_context_budget" in metadata else {}),
        "native_options": _safe_json(resolved.native_options),
    }


def _turn_source_evidence(turn: DirectorTurn) -> dict[str, object]:
    return {
        field: turn.response_summary[field]
        for field in (PLAN_SOURCE_BASIS, "source_admissions")
        if field in turn.response_summary
    }


def _response_format(output_type: type[BaseModel], task_name: str) -> dict[str, object]:
    schema_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", task_name).strip("_")[:64]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name or "director_result",
            "strict": True,
            "schema": output_type.model_json_schema(mode="validation"),
        },
    }


def _parse_output[OutputT: BaseModel](text: str, output_type: type[OutputT]) -> OutputT:
    value = json.loads(text)
    try:
        return output_type.model_validate(value)
    except ValidationError:
        # Some OpenAI-compatible structured-output bridges serialize the
        # schema value as the sole string argument of a synthetic tool call.
        # Normalize only that exact transport wrapper, then keep the business
        # model's strict validation as the authority. Extra wrapper fields are
        # deliberately rejected instead of being silently discarded.
        if (
            isinstance(value, dict)
            and set(value) == {"parameter"}
            and isinstance(value["parameter"], str)
        ):
            unwrapped = json.loads(value["parameter"])
            return output_type.model_validate(unwrapped)
        raise


def _aggregate_usage(attempts: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[str, object] = {}
    for attempt in attempts:
        usage = attempt.get("usage")
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, int | float):
                continue
            current = totals.get(str(key), 0)
            totals[str(key)] = (current if isinstance(current, int | float) else 0) + value
    return totals


def _reported_cost(attempts: list[dict[str, object]]) -> tuple[Decimal | None, str]:
    if not attempts:
        return None, "unknown"
    costs: list[Decimal] = []
    for attempt in attempts:
        raw = attempt.get("provider_cost")
        if raw is None:
            return None, "unknown"
        try:
            costs.append(Decimal(str(raw)))
        except InvalidOperation:
            return None, "unknown"
    return sum(costs, start=Decimal("0")), "reported"


def _evidence_reported_cost(turn: DirectorTurn) -> str | None:
    raw_attempts = (turn.response_summary or {}).get("attempts")
    attempts = (
        [dict(item) for item in raw_attempts if isinstance(item, dict)]
        if isinstance(raw_attempts, list)
        else []
    )
    amount, status = _reported_cost(attempts)
    if status == "reported" and amount is not None:
        return str(amount)
    return str(turn.provider_cost) if turn.provider_cost is not None else None


