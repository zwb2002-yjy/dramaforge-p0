"""Bounded, detached Agent context from the existing creative skill contracts.

This module only reads server-validated profile selections and compiles creative
guidance. It grants no tools and applies no proposal, production or formal fact.
Freeze the returned JSON on the Turn; recovery must use that snapshot rather
than resolve the current library again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from app.director.creative_capabilities.composer import (
    CreativeSkillComposer,
    ResolutionStatus,
)
from app.director.creative_capabilities.contracts import ContentStage
from app.director.creative_capabilities.creative_compiler import CreativeCapabilityCompiler
from app.director.creative_capabilities.packs import GenreProfileSpec, StylePackSpec
from app.director.creative_capabilities.registry import CreativeSkillRegistry, build_skill_registry
from app.director.creative_capabilities.shot_language import ShotLanguagePackSpec
from app.director.creative_capabilities.skill_library import BASELINE_SKILLS, WORK_METHODS

_MAX_SKILLS = 32
_MAX_CONTEXT_BYTES = 65_536
# Headroom for the tool receipt's call identity, provenance and JSON envelope.
_MAX_PRODUCT_BYTES = 20_000


class SkillProductTooLarge(ValueError):
    pass


class SkillDraftInvocation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    skill_id: str = Field(min_length=1, max_length=100)
    draft_inputs: dict[str, str] = Field(default_factory=dict, max_length=16)
    draft_outputs: dict[str, str] = Field(min_length=1, max_length=12)


class SkillMethodSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    methods: list[SkillDraftInvocation] = Field(min_length=1, max_length=4)


class SkillProductField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field: str
    kind: str
    value: str
    skills: list[str]


class SkillProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    skill_ids: list[str]
    method_contract_hashes: dict[str, str]
    source_context_hash: str
    input_hash: str
    output_hash: str
    outputs: list[SkillProductField]
    observed_versions: dict[str, int]
    tools: list[str]


def compile_skill_product(
    request: SkillMethodSelection,
    *,
    contracts: dict[str, dict[str, object]],
    observed_versions: dict[str, int],
    allowed_tools: set[str],
    source_context_hash: str,
) -> SkillProduct:
    """Normalize and compose concrete draft outputs against the frozen method schemas."""
    skills = _selection([item.skill_id for item in request.methods], "applied")
    output: dict[str, SkillProductField] = {}
    hashes = {}
    verified_choices = []
    for invocation in request.methods:
        contract = contracts[invocation.skill_id]
        declarations = contract.get("outputs")
        # The compiler guidance uses the same output definitions as the library.
        if not isinstance(declarations, list):
            raise ValueError("Skill output declaration is not frozen")
        kind_by_field = {
            row["field"]: row["kind"]
            for row in declarations
            if isinstance(row, dict)
            and isinstance(row.get("field"), str)
            and isinstance(row.get("kind"), str)
        }
        if set(kind_by_field) != set(invocation.draft_outputs):
            raise ValueError("Provide exactly the outputs declared by each skill")
        digest = contract.get("contract_hash")
        if not isinstance(digest, str):
            raise ValueError("Skill contract identity is not frozen")
        hashes[invocation.skill_id] = digest
        verified_choices.append(
            {"skill_id": invocation.skill_id, "inputs": invocation.draft_inputs}
        )
        for field, candidate in invocation.draft_outputs.items():
            normalized = candidate.replace("\r\n", "\n").replace("\r", "\n").strip()
            if not normalized or len(normalized.encode("utf-8")) > 2000:
                raise ValueError("Skill outputs must be nonempty and bounded")
            previous = output.get(field)
            if previous is not None and (
                previous.value != normalized or previous.kind != kind_by_field[field]
            ):
                raise ValueError("Selected methods produce conflicting values")
            output[field] = SkillProductField(
                field=field,
                kind=kind_by_field[field],
                value=normalized,
                skills=[*(previous.skills if previous else []), invocation.skill_id],
            )
    values = [output[field] for field in sorted(output)]
    input_hash = hashlib.sha256(
        _json(
            {
                "choices": verified_choices,
                "contracts": hashes,
                "source_versions": observed_versions,
                "source_context_hash": source_context_hash,
            }
        ).encode("utf-8")
    ).hexdigest()
    output_hash = hashlib.sha256(
        _json([value.model_dump(mode="json") for value in values]).encode()
    ).hexdigest()
    product = SkillProduct(
        skill_ids=skills,
        method_contract_hashes=hashes,
        source_context_hash=source_context_hash,
        input_hash=input_hash,
        output_hash=output_hash,
        outputs=values,
        observed_versions=observed_versions,
        tools=sorted(allowed_tools),
    )
    if len(product.model_dump_json().encode("utf-8")) > _MAX_PRODUCT_BYTES:
        raise SkillProductTooLarge("The combined skill product exceeds the draft byte budget")
    return product


def _json(value: object) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Agent skill context must contain finite JSON values") from exc


def _detached(values: dict[str, object] | None, max_bytes: int) -> dict[str, object]:
    encoded = _json(values or {})
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("Agent skill context exceeds byte limit")
    result = json.loads(encoded)
    if not isinstance(result, dict):
        raise ValueError("Agent creative values must be an object")
    return result


def _selection(values: Sequence[str], label: str) -> list[str]:
    if isinstance(values, (str, bytes)) or len(values) > _MAX_SKILLS:
        raise ValueError(f"Invalid {label} skill selection")
    keys = list(values)
    if any(not isinstance(key, str) or not key or key != key.strip() for key in keys):
        raise ValueError(f"Invalid {label} skill identity")
    if len(set(keys)) != len(keys):
        raise ValueError(f"Duplicate {label} skill identity")
    return keys


def build_agent_skill_context(
    *,
    selected_skill_ids: Sequence[str],
    requested_skill_ids: Sequence[str] | None = None,
    profile_version: int | None = None,
    stage: ContentStage | None = None,
    user_intent: dict[str, object] | None = None,
    accepted_proposal: dict[str, object] | None = None,
    project_context: dict[str, object] | None = None,
    available_context: Sequence[str] | None = None,
    work_method_ids: Sequence[str] = (),
    genre: GenreProfileSpec | None = None,
    style: StylePackSpec | None = None,
    shot_language: ShotLanguagePackSpec | None = None,
    registry: CreativeSkillRegistry | None = None,
    max_bytes: int = 24_000,
) -> dict[str, object]:
    """Return method-only guidance for selected skills, with frozen identities.

    ``selected_skill_ids`` and ``profile_version`` come from the owned canonical
    ProjectCreativeProfile, never from model output. A model may request a subset
    but may not activate a recommendation or an unselected library skill.
    ``accepted_proposal`` contains only server-verified accepted values. Creative
    input dictionaries are data, not authority for tool permissions or user gates.

    The existing compiler owns user > accepted > project > pack precedence.
    Stage-inapplicable profile skills are reported as inactive; an explicit
    request for such a skill is rejected. No input or library object is mutated.
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= _MAX_CONTEXT_BYTES:
        raise ValueError("Invalid Agent skill context byte limit")
    if profile_version is not None and (type(profile_version) is not int or profile_version < 1):
        raise ValueError("Invalid creative profile version")
    selected = _selection(selected_skill_ids, "profile")
    requested = (
        selected if requested_skill_ids is None else _selection(requested_skill_ids, "requested")
    )
    if not set(requested).issubset(selected):
        raise ValueError("Requested skill is not selected in the creative profile")
    method_ids = _selection(work_method_ids, "work method")
    known_methods = {spec.skill_key for spec in WORK_METHODS}
    if not set(method_ids).issubset(known_methods):
        raise ValueError("Requested work method is unavailable")
    library = (
        registry
        if registry is not None
        else build_skill_registry([*BASELINE_SKILLS, *WORK_METHODS])
    )
    selected_specs = {}
    for key in selected:
        spec = library.get(key)
        if spec is None:
            raise ValueError("Selected creative skill is unavailable")
        # Existing contracts contain mutable lists despite being frozen models.
        selected_specs[key] = spec.model_copy(deep=True)

    active = []
    inactive = []
    for key in requested:
        spec = selected_specs[key]
        if stage is not None and spec.applicable_stages and stage not in spec.applicable_stages:
            if requested_skill_ids is not None:
                raise ValueError("Requested skill does not apply to the current stage")
            inactive.append(key)
        else:
            active.append(spec)
    for key in method_ids:
        method = library.get(key)
        if method is None:
            raise ValueError("Requested work method is unavailable")
        if stage is None or not method.applicable_stages or stage in method.applicable_stages:
            active.append(method)
    resolution = CreativeSkillComposer().compose(skills=active, source="explicit")
    if resolution.status != ResolutionStatus.RESOLVED:
        raise ValueError("Selected creative skills conflict")

    compiled = CreativeCapabilityCompiler().compile(
        user_intent=_detached(user_intent, max_bytes),
        accepted_proposal=_detached(accepted_proposal, max_bytes),
        project_context=_detached(project_context, max_bytes),
        genre=genre,
        style=style,
        shot_language=shot_language,
        skill_stack=resolution.stack,
    )
    guidance = []
    for spec, item in zip(active, compiled.skill_guidance, strict=True):
        guidance.append(
            {
                **item,
                "display_name": spec.display_name,
                "method_kind": "work_method"
                if spec.skill_key in known_methods
                else "selected_style",
                "required_context": list(spec.required_context),
                "inputs": [field.model_dump(mode="json") for field in spec.input_contract],
            }
        )
    snapshot: dict[str, object] = {
        "profile_version": profile_version,
        "selected_skill_ids": selected,
        "requested_skill_ids": list(requested),
        "available_work_method_ids": [
            spec.skill_key for spec in active if spec.skill_key in known_methods
        ],
        "inactive_skill_ids": inactive,
        "stage": stage.value if stage is not None else None,
        "authority": {
            "kind": "creative_method_only",
            "grants_tool_permissions": False,
            "bypasses_user_gates": False,
            "value_precedence": [
                "user_confirmed",
                "accepted_proposal",
                "project_override",
                "pack_default",
            ],
        },
        "skill_guidance": guidance,
        "effective_values": compiled.effective_values,
        "value_sources": compiled.value_sources,
        "overridden_defaults": compiled.overridden_defaults,
        "provenance": compiled.provenance,
    }
    if available_context is not None:
        snapshot["available_context"] = _selection(available_context, "available context")
    snapshot["context_hash"] = hashlib.sha256(_json(snapshot).encode("utf-8")).hexdigest()
    return _detached(snapshot, max_bytes)
