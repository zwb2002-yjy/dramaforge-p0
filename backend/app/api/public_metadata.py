"""Read-only projections for internal source evidence in API metadata."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, NamedTuple

from sqlalchemy import SQLColumnExpression, func, or_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.contracts.delivered_film import (
    DELIVERED_FILM_INPUT,
    DELIVERED_RENDER_MEDIA,
    DELIVERED_TECHNICAL_SELECTIONS,
)
from app.shared.production_source_evidence import INTERNAL_PRODUCTION_SOURCE_FIELDS
from app.shared.story_expression import FILM_EXPRESSION_PLAN, FILM_EXPRESSION_PROOF

_SOURCE_FIELDS = INTERNAL_PRODUCTION_SOURCE_FIELDS | {
    "private_source_grants", "public_source_grants", "source_grants", "source_revisions",
    "source_admissions", "tool_source_bases", "conversation_memory",
    DELIVERED_FILM_INPUT, DELIVERED_RENDER_MEDIA, DELIVERED_TECHNICAL_SELECTIONS,
    FILM_EXPRESSION_PLAN, FILM_EXPRESSION_PROOF,
}
_TIMELINE_OBSERVATIONS = (
    ("clips", "*", "selection_snapshot"),
    ("clips", "*", "audio_selection_snapshot"),
)
_PROVIDER_REQUEST_FIELDS = (
    "kind", "execution_path", "compiled_request", "effective_request_redacted",
    "translation_report", "reference_artifact_ids", "reference_fingerprints",
    "frozen_model_binding_id", "capability_manifest_hash",
)
_PROVIDER_RESPONSE_FIELDS = (
    "create_status", "final_status", "poll_count", "query_kind", "provider_reported_cost",
    "cost_status",
)


class PublicMetadata(NamedTuple):
    values: dict[str, object]
    source_evidence_redacted: bool


def source_metadata_present(
    session: AsyncSession, *records: SQLColumnExpression[Any],
    keys: frozenset[str] = _SOURCE_FIELDS,
) -> ColumnElement[bool]:
    """Use the detail redaction keys to report presence without selecting the bodies."""
    names = sorted(keys)
    if session.get_bind().dialect.name == "postgresql":
        return or_(*(func.coalesce(record.bool_op("?|")(array(names)), False)
                     for record in records))
    return or_(*(func.json_type(record, f"$.{key}").is_not(None)
                 for record in records for key in names))


def _remove_at(container: object, path: tuple[str, ...]) -> bool:
    if not path:
        if not isinstance(container, dict):
            return False
        removed = container.keys() & _SOURCE_FIELDS
        for key in removed:
            del container[key]
        return bool(removed)
    segment, *remaining = path
    tail = tuple(remaining)
    if segment == "*":
        if isinstance(container, list):
            candidates = container
        elif isinstance(container, dict):
            candidates = list(container.values())
        else:
            return False
        changed = False
        for item in candidates:
            changed |= _remove_at(item, tail)
        return changed
    return isinstance(container, dict) and _remove_at(container.get(segment), tail)


def public_source_metadata(
    record: Mapping[str, object] | None, *, paths: tuple[tuple[str, ...], ...] = (),
) -> PublicMetadata:
    # Recurse only into named application metadata containers. Body fields, native
    # options and user text are opaque and keep their original meaning.
    source = record or {}
    redacted = bool(source.keys() & _SOURCE_FIELDS)
    values = {key: deepcopy(value) for key, value in source.items() if key not in _SOURCE_FIELDS}
    for path in paths:
        redacted |= _remove_at(values, path)
    return PublicMetadata(values, redacted)


def public_film_plan_data(record: Mapping[str, object]) -> PublicMetadata:
    return public_source_metadata(record, paths=(
        ("generation_facts", "*"), ("carried_receipts", "*", "*"),
        ("carried_receipts", "*", "*", "episodes", "*"),
        ("carried_receipts", "*", "*", "story"), ("story_before", "episodes", "*"),
        *(("timelines", "*", *path) for path in _TIMELINE_OBSERVATIONS),
    ))


def public_timeline_metadata(record: Mapping[str, object] | None) -> PublicMetadata:
    return public_source_metadata(record, paths=(
        *_TIMELINE_OBSERVATIONS, ("production_lineage",),
        ("production_lineage", "clips", "*"), ("production_lineage", "shots", "*"),
    ))


def public_render_metadata(record: Mapping[str, object] | None) -> PublicMetadata:
    return public_source_metadata(record, paths=(
        ("formal_references", "*"), ("workbench_plan",), ("selection_plan",),
        *(("timeline", *path) for path in _TIMELINE_OBSERVATIONS),
        ("formal_references", "*", "selection_snapshot"),
        ("formal_references", "*", "audio_selection_snapshot"),
    ))


def _provider_summary(
    record: Mapping[str, object] | None, fields: tuple[str, ...],
) -> PublicMetadata:
    values = record or {}
    projected = {name: deepcopy(values[name]) for name in fields if name in values}
    return PublicMetadata(projected, bool(values.keys() & _SOURCE_FIELDS))


def public_provider_request(record: Mapping[str, object] | None) -> PublicMetadata:
    return _provider_summary(record, _PROVIDER_REQUEST_FIELDS)


def public_provider_response(record: Mapping[str, object] | None) -> PublicMetadata:
    return _provider_summary(record, _PROVIDER_RESPONSE_FIELDS)
