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

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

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
_SKILL_VALUE_BYTES = 2_000
SKILL_OUTPUT_CONFLICT = "SkillOutputConflict"
SKILL_OUTPUT_CONFLICT_MESSAGE = "Methods disagree on draft fields; wait for the user's choice."


class SkillProductTooLarge(ValueError):
    pass


def _normalized_draft_value(candidate: str) -> str:
    normalized = candidate.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized or len(normalized.encode("utf-8")) > _SKILL_VALUE_BYTES:
        raise ValueError("Skill outputs must be nonempty and bounded")
    return normalized


class SkillConflictAlternative(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    skill_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    skill_version: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_.+-]+$")
    contract_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    display_name: str = Field(min_length=1, max_length=100)
    kind: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    value: str = Field(min_length=1, max_length=_SKILL_VALUE_BYTES)

    @field_validator("display_name")
    @classmethod
    def safe_name(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError("Method name is not usable in a choice")
        return value

    @field_validator("value")
    @classmethod
    def bounded_normalized(cls, value: str) -> str:
        if (
            _normalized_draft_value(value) != value
            or any(ord(char) < 32 and char not in "\n\t" for char in value)
        ):
            raise ValueError("Skill evidence must contain normalized, displayable drafts")
        return value


class SkillFieldConflict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    field: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    alternatives: list[SkillConflictAlternative] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def distinct_alternatives(self) -> SkillFieldConflict:
        if (
            len({item.skill_id for item in self.alternatives}) != len(self.alternatives)
            or len({(item.kind, item.value) for item in self.alternatives}) < 2
        ):
            raise ValueError("Alternatives do not represent distinct conflicting methods")
        return self


class SkillConflictEvidence(BaseModel):
    """Bounded disputed fields and their frozen method identities, never a product."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_context_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fields: list[SkillFieldConflict] = Field(min_length=1, max_length=24)
    omitted_fields: int = Field(default=0, ge=0, le=23)

    @model_validator(mode="after")
    def bounded_fields(self) -> SkillConflictEvidence:
        if (
            len(self.fields) + self.omitted_fields > 24
            or len({item.field for item in self.fields}) != len(self.fields)
        ):
            raise ValueError("Conflicting fields must be distinct and bounded")
        return self


class SkillOutputConflict(ValueError):
    def __init__(self, evidence: SkillConflictEvidence) -> None:
        super().__init__(SKILL_OUTPUT_CONFLICT_MESSAGE)
        self.evidence = evidence


def read_skill_conflict(details: object) -> SkillConflictEvidence | None:
    """Reject untyped, oversize or unrelated details before retaining or using them."""
    if not isinstance(details, dict) or set(details) != {"conflict"}:
        return None
    try:
        evidence = SkillConflictEvidence.model_validate(details["conflict"])
    except ValidationError:
        return None
    return evidence if _fits_product(evidence) else None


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
    drafts: dict[str, list[tuple[str, str, str]]] = {}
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
            drafts.setdefault(field, []).append((
                invocation.skill_id, kind_by_field[field], _normalized_draft_value(candidate),
            ))
    values: list[SkillProductField] = []
    conflicts: list[SkillFieldConflict] = []
    for field, candidates in sorted(drafts.items()):
        if len({(kind, value) for _, kind, value in candidates}) > 1:
            conflicts.append(SkillFieldConflict(
                field=field,
                alternatives=[
                    SkillConflictAlternative.model_validate({
                        "skill_id": key,
                        "skill_version": contracts[key].get("skill_version"),
                        "contract_hash": hashes[key],
                        "display_name": contracts[key].get("display_name"),
                        "kind": kind,
                        "value": value,
                    })
                    for key, kind, value in candidates
                ],
            ))
        else:
            _, kind, value = candidates[0]
            values.append(SkillProductField(
                field=field, kind=kind, value=value, skills=[key for key, _, _ in candidates],
            ))
    if conflicts:
        evidence = SkillConflictEvidence(source_context_hash=source_context_hash, fields=conflicts)
        while len(evidence.fields) > 1 and not _fits_product(evidence):
            # Keep complete alternatives for each retained field. Do not turn a verified
            # conflict into an ordinary retry just because the complete list is too large.
            evidence = evidence.model_copy(update={
                "fields": evidence.fields[:-1],
                "omitted_fields": evidence.omitted_fields + 1,
            })
        if not _fits_product(evidence):
            raise SkillProductTooLarge("The combined conflict evidence exceeds the draft budget")
        raise SkillOutputConflict(evidence)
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
    if not _fits_product(product):
        raise SkillProductTooLarge("The combined skill product exceeds the draft byte budget")
    return product


def _fits_product(value: BaseModel) -> bool:
    return len(value.model_dump_json().encode("utf-8")) <= _MAX_PRODUCT_BYTES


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
