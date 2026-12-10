"""Flow step specs, definitions, the registry and the shipped V1 definitions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import cache
from typing import Literal

from app.contracts.director_shot_batch import SHOT_BATCH_ACTION
from app.director.business_flow_models import (
    FLOW_TERMINAL_STATUSES,
)
from app.shared.errors import ValidationAppError

STEP_ACTION_KINDS = frozenset({"read", "proposal", "apply", "production", "repair", "review"})
INSTANCE_TERMINAL = FLOW_TERMINAL_STATUSES
STEP_TERMINAL = frozenset({"succeeded", "failed", "skipped", "cancelled", "superseded"})
FLOW_SCOPE_TYPES = frozenset({"project", "scene", "shot"})
DOMAIN_RECEIPTS = frozenset({
    "source_extraction", "research_analysis", "complete_film", "shot_batch",
})
# Read/proposal actions are database-only; a running attempt older than this lost
# its owner. It is failed, never replayed (a proposal may already be committed).
FLOW_ATTEMPT_STALE_SECONDS = 300
_RUN_WAIT_PRIORITY = (
    "unknown_submission", "permission_revoked", "policy_denied", "definition_unavailable",
    "input_stale", "review_required", "authorization_required", "user_decision",
    "media_download_failed", "production_pending", "resource_unavailable",
)
_ACTIVE_OPERATIONS = frozenset({"submission_started", "submitted", "running", "cancel_requested"})
COMPLETION_RULE_IDS = frozenset(
    {"all_required_steps_succeeded", "no_unresolved_external", "business_flow_completed_v1"}
)
RESUME_RULE_IDS = frozenset({"retain_completed_steps"})
PLAN_FLOW_KEYS = frozenset(
    {"flow_key", "definition_key", "definition_version", "scope_type", "scope_entity_id", "input"}
)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )


def content_hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlowStepSpec:
    """One registered step; the tool name must exist in the controlled registry."""

    step_key: str
    tool_name: str
    action_kind: Literal["read", "proposal", "apply", "production", "repair", "review"]
    required: bool = True
    dependencies: tuple[str, ...] = ()
    input_keys: tuple[str, ...] = ()
    completion_rule_id: str = "tool_receipt_ok"
    domain_receipt: str | None = None

    def contract(self) -> dict[str, object]:
        return {
            "step_key": self.step_key,
            "tool_name": self.tool_name,
            "action_kind": self.action_kind,
            "required": self.required,
            "dependencies": list(self.dependencies),
            "input_keys": list(self.input_keys),
            "completion_rule_id": self.completion_rule_id,
            **({"domain_receipt": self.domain_receipt} if self.domain_receipt else {}),
        }


@dataclass(frozen=True)
class BusinessFlowDefinition:
    """One frozen flow contract registered in code."""

    flow_key: str
    definition_key: str
    definition_version: str
    state_schema_version: str
    scope_type: Literal["project", "scene", "shot"]
    steps: tuple[FlowStepSpec, ...]
    completion_rule_ids: tuple[str, ...]
    resume_rule_id: str
    graph_entrypoint: str
    contract_hash: str = field(init=False)

    def __post_init__(self) -> None:
        _validate_definition(self)
        object.__setattr__(self, "contract_hash", content_hash(self.contract()))

    def contract(self) -> dict[str, object]:
        return {
            "flow_key": self.flow_key,
            "definition_key": self.definition_key,
            "definition_version": self.definition_version,
            "state_schema_version": self.state_schema_version,
            "scope_type": self.scope_type,
            "steps": [step.contract() for step in self.steps],
            "completion_rule_ids": list(self.completion_rule_ids),
            "resume_rule_id": self.resume_rule_id,
            "graph_entrypoint": self.graph_entrypoint,
        }


def _validate_definition(definition: BusinessFlowDefinition) -> None:
    if not definition.flow_key.strip() or len(definition.flow_key) > 120:
        raise ValueError("flow_key must contain 1 to 120 characters")
    if definition.scope_type not in FLOW_SCOPE_TYPES:
        raise ValueError("unsupported flow scope")
    if not definition.steps:
        raise ValueError("a flow definition needs at least one step")
    keys = [step.step_key for step in definition.steps]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate step_key in flow definition")
    known = set(keys)
    for step in definition.steps:
        if step.action_kind not in STEP_ACTION_KINDS:
            raise ValueError(f"unsupported action_kind {step.action_kind!r}")
        unknown = set(step.dependencies) - known
        if unknown:
            raise ValueError(f"unknown dependency {sorted(unknown)[0]!r}")
        if step.step_key in step.dependencies:
            raise ValueError("a step cannot depend on itself")
        if step.domain_receipt is not None and step.domain_receipt not in DOMAIN_RECEIPTS:
            raise ValueError(f"unsupported domain receipt {step.domain_receipt!r}")
    _require_acyclic(definition.steps)
    if not definition.completion_rule_ids:
        raise ValueError("a flow definition needs completion rules")
    unknown_rules = set(definition.completion_rule_ids) - COMPLETION_RULE_IDS
    if unknown_rules:
        raise ValueError(f"unknown completion rule {sorted(unknown_rules)[0]!r}")
    if definition.resume_rule_id not in RESUME_RULE_IDS:
        raise ValueError("unknown resume rule")


def _require_acyclic(steps: Sequence[FlowStepSpec]) -> None:
    by_key = {step.step_key: step for step in steps}
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(key: str) -> None:
        if key in done:
            return
        if key in visiting:
            raise ValueError("flow definition contains a dependency cycle")
        visiting.add(key)
        for dependency in by_key[key].dependencies:
            visit(dependency)
        visiting.discard(key)
        done.add(key)

    for key in by_key:
        visit(key)


class BusinessFlowDefinitionRegistry:
    """Version-frozen registry; a different contract cannot overwrite a version."""

    def __init__(self, definitions: Iterable[BusinessFlowDefinition] = ()) -> None:
        self._entries: dict[str, dict[str, BusinessFlowDefinition]] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: BusinessFlowDefinition) -> BusinessFlowDefinition:
        versions = self._entries.setdefault(definition.definition_key, {})
        existing = versions.get(definition.definition_version)
        if existing is not None and existing.contract_hash != definition.contract_hash:
            raise ValueError(
                f"definition contract mismatch for {definition.definition_key}@"
                f"{definition.definition_version}"
            )
        versions[definition.definition_version] = definition
        return definition

    def get_versioned(
        self, definition_key: str, definition_version: str
    ) -> BusinessFlowDefinition | None:
        return self._entries.get(definition_key, {}).get(definition_version)

    def require(self, definition_key: str, definition_version: str) -> BusinessFlowDefinition:
        definition = self.get_versioned(definition_key, definition_version)
        if definition is None:
            raise ValidationAppError(
                "业务定义未注册或版本不受支持",
                details={
                    "code": "BUSINESS_FLOW_DEFINITION_UNKNOWN",
                    "definition_key": definition_key,
                    "definition_version": definition_version,
                },
            )
        return definition

    def definitions(self) -> list[BusinessFlowDefinition]:
        return [
            definition
            for versions in self._entries.values()
            for definition in versions.values()
        ]

    def keys(self) -> list[str]:
        return sorted(self._entries)


SHOT_PROMPT_REVIEW_V1 = BusinessFlowDefinition(
    flow_key="shot_prompt_review",
    definition_key="shot_prompt_review",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="shot",
    steps=(
        FlowStepSpec(
            step_key="read_shot",
            tool_name="shot_get",
            action_kind="read",
            input_keys=("shot_id",),
        ),
        FlowStepSpec(
            step_key="propose_prompt",
            tool_name="shot_prompt_propose",
            action_kind="proposal",
            dependencies=("read_shot",),
            input_keys=("shot_id", "expected_version", "image_prompt", "rationale"),
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="shot_prompt_review_v1",
)


SCENE_PROMPT_REVIEW_V1 = BusinessFlowDefinition(
    flow_key="scene_prompt_review",
    definition_key="scene_prompt_review",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="scene",
    steps=(
        FlowStepSpec(
            step_key="read_scene",
            tool_name="scene_get",
            action_kind="read",
            input_keys=("scene_id",),
        ),
        FlowStepSpec(
            step_key="list_shots",
            tool_name="shots_list",
            action_kind="read",
            dependencies=("read_scene",),
            input_keys=("scene_id", "limit"),
        ),
        FlowStepSpec(
            step_key="propose_prompt",
            tool_name="shot_prompt_propose",
            action_kind="proposal",
            dependencies=("list_shots",),
            input_keys=("shot_id", "expected_version", "image_prompt", "rationale"),
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="scene_prompt_review_v1",
)

SHOT_MODEL_CONTRACT_REVIEW_V1 = BusinessFlowDefinition(
    flow_key="shot_model_contract_review",
    definition_key="shot_model_contract_review",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="shot",
    steps=(
        FlowStepSpec(
            step_key="read_shot",
            tool_name="shot_get",
            action_kind="read",
            input_keys=("shot_id",),
        ),
        FlowStepSpec(
            step_key="read_capabilities",
            tool_name="model_capabilities",
            action_kind="read",
            dependencies=("read_shot",),
            input_keys=("shot_id", "stage"),
        ),
        FlowStepSpec(
            step_key="compile_preview",
            tool_name="model_compile_preview",
            action_kind="read",
            dependencies=("read_capabilities",),
            input_keys=("shot_id", "stage", "binding_id", "manifest_hash"),
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="shot_model_contract_review_v1",
)

PROJECT_ASSET_AUDIT_V1 = BusinessFlowDefinition(
    flow_key="project_asset_audit",
    definition_key="project_asset_audit",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(
            step_key="list_assets",
            tool_name="assets_list",
            action_kind="read",
            input_keys=("limit",),
        ),
        FlowStepSpec(
            step_key="read_asset",
            tool_name="asset_get",
            action_kind="read",
            dependencies=("list_assets",),
            input_keys=("asset_id",),
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="project_asset_audit_v1",
)

SOURCE_EXTRACT_V1 = BusinessFlowDefinition(
    flow_key="source_extract_v1",
    definition_key="source_extract_v1",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(
            step_key="extract_source",
            tool_name="project_file.extraction_requested",
            action_kind="apply",
            input_keys=("file_revision_id", "attempt", "processor_profile_revision", "event_id"),
            completion_rule_id="accepted_source_extraction",
            domain_receipt="source_extraction",
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="source_extract_v1",
)

RESEARCH_IMPORT_V1 = BusinessFlowDefinition(
    flow_key="research_import_v1",
    definition_key="research_import_v1",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(
            step_key="analyze_source",
            tool_name="research_analysis",
            action_kind="apply",
            input_keys=(
                "file_revision_id", "source_extraction_id", "turn_id", "preview_fingerprint",
            ),
            completion_rule_id="published_research_analysis",
            domain_receipt="research_analysis",
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="research_import_v1",
)

DEFAULT_DEFINITIONS = BusinessFlowDefinitionRegistry(
    (
        SHOT_PROMPT_REVIEW_V1,
        SCENE_PROMPT_REVIEW_V1,
        SHOT_MODEL_CONTRACT_REVIEW_V1,
        PROJECT_ASSET_AUDIT_V1,
        SOURCE_EXTRACT_V1,
        RESEARCH_IMPORT_V1,
    )
)

SHOT_BATCH_PRODUCTION_V1 = BusinessFlowDefinition(
    flow_key="shot_batch_production",
    definition_key="shot_batch_production",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="shot",
    steps=(FlowStepSpec(
        step_key="produce",
        tool_name=SHOT_BATCH_ACTION,
        action_kind="production",
        input_keys=("shot_id",),
        domain_receipt="shot_batch",
    ),),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="shot_batch_production_v1",
)


@cache
def definition_registry() -> BusinessFlowDefinitionRegistry:
    """Process-wide registry; tests may register fixtures on a private instance."""
    from app.director.complete_film_plan import complete_film_definitions

    DEFAULT_DEFINITIONS.register(SHOT_BATCH_PRODUCTION_V1)
    for definition in complete_film_definitions():
        DEFAULT_DEFINITIONS.register(definition)
    return DEFAULT_DEFINITIONS

def with_step(
    definition: BusinessFlowDefinition, step: FlowStepSpec
) -> BusinessFlowDefinition:
    """Return a copy with one step replaced (test fixtures and versioning)."""
    steps = tuple(step if item.step_key == step.step_key else item for item in definition.steps)
    return replace(definition, steps=steps)
