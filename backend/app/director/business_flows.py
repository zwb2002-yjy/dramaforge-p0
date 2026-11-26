"""Registered BusinessFlow definitions and their durable coordination service.

Definitions are versioned code registrations: key, version, contract hash, step
specs, completion rules and a LangGraph entrypoint name. Clients never supply
function names or arbitrary DAGs. The service owns instance/step/attempt
coordination only; every action runs through the existing controlled tool
registry, and Production receipts stay in the original NodeRun facts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.contracts.delivery_verification import (
    BoundDeliveryOutput,
    DeliverySlotRead,
    EpisodeArrangementSlot,
    SeriesSlot,
)
from app.contracts.domain_events import BusinessFlowChanged, BusinessStepChanged, MasterRunChanged
from app.director.agent_tools import ToolRegistry
from app.director.business_flow_models import (
    FLOW_TERMINAL_STATUSES,
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_notices import append_master_run_notice
from app.director.proposal_models import DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

STEP_ACTION_KINDS = frozenset({"read", "proposal", "apply", "production", "repair", "review"})
INSTANCE_TERMINAL = FLOW_TERMINAL_STATUSES
STEP_TERMINAL = frozenset({"succeeded", "failed", "skipped", "cancelled", "superseded"})
FLOW_SCOPE_TYPES = frozenset({"project", "scene", "shot"})
DOMAIN_RECEIPTS = frozenset({
    "source_extraction", "research_analysis", "work_delivery",
    "story_basis", "story_propose", "story_apply", "asset_setting", "asset_ready",
    "complete_film",
})
# Read/proposal actions are database-only; a running attempt older than this lost
# its owner. It is failed, never replayed (a proposal may already be committed).
FLOW_ATTEMPT_STALE_SECONDS = 300
_RUN_WAIT_PRIORITY = (
    "unknown_submission", "permission_revoked", "policy_denied", "definition_unavailable",
    "input_stale", "review_required", "authorization_required", "user_decision",
    "production_pending", "resource_unavailable",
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

SERIES_EXPORTS = BusinessFlowDefinition(
    flow_key="episode_delivery",
    definition_key="episode_delivery",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(
            step_key="collect_exports",
            tool_name="final_film.export_receipts",
            action_kind="review",
            input_keys=("planned_episode_count",),
            completion_rule_id="confirmed_episode_exports",
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="episode_delivery_v1",
)

SERIES_ARRANGEMENT = BusinessFlowDefinition(
    flow_key="episode_arrangement",
    definition_key="episode_arrangement",
    definition_version="1",
    state_schema_version="business-flow-state-v1",
    scope_type="project",
    steps=(
        FlowStepSpec(
            step_key="apply_episodes",
            tool_name="story.upsert_episode",
            action_kind="apply",
            input_keys=("planned_episode_count",),
            completion_rule_id="confirmed_episode_items",
        ),
    ),
    completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
    resume_rule_id="retain_completed_steps",
    graph_entrypoint="episode_arrangement_v1",
)


def slot_definition(slot: SeriesSlot) -> BusinessFlowDefinition:
    return SERIES_ARRANGEMENT if isinstance(slot, EpisodeArrangementSlot) else SERIES_EXPORTS


def series_flow(project_id: UUID, episode_count: int, slot: SeriesSlot) -> dict[str, object]:
    definition = slot_definition(slot)
    return {
        "flow_key": definition.flow_key,
        "definition_key": definition.definition_key,
        "definition_version": definition.definition_version,
        "scope_type": "project",
        "scope_entity_id": str(project_id),
        "input": {"planned_episode_count": episode_count},
    }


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
        SERIES_EXPORTS,
        SERIES_ARRANGEMENT,
        SOURCE_EXTRACT_V1,
        RESEARCH_IMPORT_V1,
    )
)

@cache
def definition_registry() -> BusinessFlowDefinitionRegistry:
    """Process-wide registry; tests may register fixtures on a private instance."""
    from app.director.complete_film_plan import complete_film_definitions
    from app.director.creative_goal_flows import creative_goal_definitions
    from app.director.work_delivery_flows import work_delivery_definitions

    for definition in (
        *creative_goal_definitions(), *work_delivery_definitions(),
        *complete_film_definitions(),
    ):
        DEFAULT_DEFINITIONS.register(definition)
    return DEFAULT_DEFINITIONS


# ---------------------------------------------------------------------------
# Action execution port
# ---------------------------------------------------------------------------


class FlowActionError(Exception):
    """A bounded action failure; ``unknown_submission`` keeps its slot."""

    def __init__(self, code: str, *, unknown_submission: bool = False) -> None:
        self.code = code
        self.unknown_submission = unknown_submission
        super().__init__(code)


@dataclass(frozen=True)
class DomainFlowObservation:
    status: Literal["waiting_execution", "waiting_user", "succeeded", "failed"]
    detail: str | None = None
    evidence: dict[str, object] = field(default_factory=dict)
    references: list[object] = field(default_factory=list)
    unresolved_external: bool = False


class FlowActionExecutor(Protocol):
    """Executes one registered controlled tool for a flow attempt."""

    async def execute(
        self,
        *,
        action_key: str,
        arguments: Mapping[str, object],
        call_id: str,
        scope_type: str,
        scope_entity_id: UUID,
        attempt_id: UUID,
        thread_id: UUID | None,
    ) -> dict[str, object]: ...


class FlowDomainObserver(Protocol):
    async def observe(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep, receipt_kind: str,
    ) -> DomainFlowObservation: ...


@dataclass(frozen=True)
class PlanFlowSpec:
    flow_key: str
    definition_key: str
    definition_version: str
    scope_type: str
    scope_entity_id: UUID
    input: dict[str, object]


def project_flow(
    definition: BusinessFlowDefinition, project_id: UUID, inputs: dict[str, object],
) -> dict[str, object]:
    return {
        "flow_key": definition.flow_key,
        "definition_key": definition.definition_key,
        "definition_version": definition.definition_version,
        "scope_type": "project",
        "scope_entity_id": str(project_id),
        "input": inputs,
    }


def normalize_dispositions(value: object) -> dict[str, str] | None:
    """Accept the frozen plan shape: ``[{instance_id, disposition}]`` or a mapping."""
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(key): str(item) for key, item in value.items()}
    if isinstance(value, list):
        result: dict[str, str] = {}
        for item in value:
            if not isinstance(item, dict) or set(item) != {"instance_id", "disposition"}:
                raise ValidationAppError(
                    "flow_dispositions 项必须只含 instance_id 与 disposition",
                    details={"code": "BUSINESS_FLOW_DISPOSITION_SHAPE"},
                )
            result[str(item["instance_id"])] = str(item["disposition"])
        return result
    raise ValidationAppError(
        "flow_dispositions 必须是列表或对象",
        details={"code": "BUSINESS_FLOW_DISPOSITION_SHAPE"},
    )


def validate_plan_flows(value: object, *, allow_empty: bool = False) -> list[PlanFlowSpec]:
    """Validate the plan's ``flows`` array before any instance is created."""
    if not isinstance(value, list):
        raise ValidationAppError(
            "计划的 flows 必须是数组", details={"code": "BUSINESS_FLOW_PLAN_SHAPE"},
        )
    if not value:
        if allow_empty:
            return []
        raise ValidationAppError(
            "计划必须列出至少一个业务流程", details={"code": "BUSINESS_FLOW_PLAN_EMPTY"},
        )
    specs: list[PlanFlowSpec] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict) or set(raw) - PLAN_FLOW_KEYS or not {
            "flow_key", "definition_key", "definition_version", "scope_type",
            "scope_entity_id", "input",
        } <= set(raw):
            raise ValidationAppError(
                "计划中的流程字段不完整或包含未知字段",
                details={"code": "BUSINESS_FLOW_PLAN_SHAPE"},
            )
        scope_type = raw["scope_type"]
        if not isinstance(scope_type, str) or scope_type not in FLOW_SCOPE_TYPES:
            raise ValidationAppError(
                "流程作用域不受支持", details={"code": "BUSINESS_FLOW_SCOPE"},
            )
        try:
            scope_entity_id = UUID(str(raw["scope_entity_id"]))
        except ValueError as exc:
            raise ValidationAppError(
                "流程作用域标识无效", details={"code": "BUSINESS_FLOW_SCOPE"},
            ) from exc
        flow_key = raw["flow_key"]
        if not isinstance(flow_key, str) or not flow_key.strip() or len(flow_key) > 120:
            raise ValidationAppError(
                "流程键无效", details={"code": "BUSINESS_FLOW_PLAN_SHAPE"},
            )
        if flow_key in seen:
            raise ValidationAppError(
                "同一计划内流程键必须唯一", details={"code": "BUSINESS_FLOW_PLAN_DUPLICATE"},
            )
        seen.add(flow_key)
        definition_key = raw["definition_key"]
        definition_version = raw["definition_version"]
        if not isinstance(definition_key, str) or not isinstance(definition_version, str):
            raise ValidationAppError(
                "业务定义标识无效", details={"code": "BUSINESS_FLOW_PLAN_SHAPE"},
            )
        input_data = raw["input"]
        if not isinstance(input_data, dict):
            raise ValidationAppError(
                "流程输入必须是对象", details={"code": "BUSINESS_FLOW_PLAN_SHAPE"},
            )
        specs.append(
            PlanFlowSpec(
                flow_key=flow_key,
                definition_key=definition_key,
                definition_version=definition_version,
                scope_type=scope_type,
                scope_entity_id=scope_entity_id,
                input=dict(input_data),
            )
        )
    return specs


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class BusinessFlowService:
    """Caller owns the transaction; every method re-checks project ownership."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        registry: BusinessFlowDefinitionRegistry | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._registry = registry or definition_registry()

    # ----- reads -----------------------------------------------------------
    async def list_for_run(self, run_id: UUID) -> list[DirectorBusinessFlowInstance]:
        return list(
            await self._session.scalars(
                select(DirectorBusinessFlowInstance)
                .where(
                    DirectorBusinessFlowInstance.project_id == self._project.id,
                    DirectorBusinessFlowInstance.supervisor_run_id == run_id,
                )
                .order_by(
                    DirectorBusinessFlowInstance.created_at,
                    DirectorBusinessFlowInstance.id,
                )
            )
        )

    async def get(self, instance_id: UUID) -> DirectorBusinessFlowInstance:
        instance = await self._session.scalar(
            select(DirectorBusinessFlowInstance).where(
                DirectorBusinessFlowInstance.id == instance_id,
                DirectorBusinessFlowInstance.project_id == self._project.id,
            )
        )
        if instance is None:
            raise NotFoundError("business flow not found")
        return instance

    async def steps(self, instance_id: UUID) -> list[DirectorBusinessFlowStep]:
        await self.get(instance_id)
        return list(
            await self._session.scalars(
                select(DirectorBusinessFlowStep)
                .where(
                    DirectorBusinessFlowStep.instance_id == instance_id,
                    DirectorBusinessFlowStep.project_id == self._project.id,
                )
                .order_by(DirectorBusinessFlowStep.step_key)
            )
        )

    async def attempts(self, step_id: UUID) -> list[DirectorBusinessFlowStepAttempt]:
        return list(
            await self._session.scalars(
                select(DirectorBusinessFlowStepAttempt)
                .where(
                    DirectorBusinessFlowStepAttempt.step_id == step_id,
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                )
                .order_by(DirectorBusinessFlowStepAttempt.attempt_no)
            )
        )

    # ----- creation --------------------------------------------------------
    async def create_from_plan(
        self,
        *,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        created_by_turn_id: UUID | None = None,
        skip_flow_keys: Collection[str] = (),
    ) -> list[DirectorBusinessFlowInstance]:
        """Create one frozen instance per plan flow; idempotent per (run, plan, key).

        ``skip_flow_keys`` names flows retained from an earlier plan: their
        instance keeps its original plan identity, so no duplicate is created.
        """
        if plan.master_run_id != run.id or plan.project_id != self._project.id:
            raise ConflictError(
                "计划不属于该持续目标", details={"code": "BUSINESS_FLOW_PLAN_SCOPE"},
            )
        specs = validate_plan_flows(plan.plan_data.get("flows"), allow_empty=True)
        controlled = {spec.name for spec in ToolRegistry().specs()}
        created: list[DirectorBusinessFlowInstance] = []
        for spec in specs:
            if spec.flow_key in skip_flow_keys:
                continue
            definition = self._registry.require(spec.definition_key, spec.definition_version)
            if definition.scope_type != spec.scope_type:
                raise ValidationAppError(
                    "流程作用域与注册定义不一致",
                    details={"code": "BUSINESS_FLOW_SCOPE"},
                )
            # This registered review step observes explicitly requested exports at Verify.
            # It never dispatches a model tool or a production command from the worker.
            manual = definition in (SERIES_EXPORTS, SERIES_ARRANGEMENT)
            external = all(
                step.domain_receipt in {"work_delivery", "source_extraction", "research_analysis"}
                for step in definition.steps
            )
            unknown_tools = sorted(
                {step.tool_name for step in definition.steps if step.domain_receipt is None}
                - controlled
            )
            if unknown_tools and not manual:
                raise ValidationAppError(
                    "流程引用了未注册的受控工具",
                    details={
                        "code": "BUSINESS_FLOW_TOOL_UNKNOWN",
                        "tool_name": unknown_tools[0],
                    },
                )
            await self._require_scope(spec.scope_type, spec.scope_entity_id)
            existing = await self._session.scalar(
                select(DirectorBusinessFlowInstance).where(
                    DirectorBusinessFlowInstance.project_id == self._project.id,
                    DirectorBusinessFlowInstance.supervisor_run_id == run.id,
                    DirectorBusinessFlowInstance.plan_id == plan.id,
                    DirectorBusinessFlowInstance.flow_key == spec.flow_key,
                )
            )
            if existing is not None:
                created.append(existing)
                continue
            instance = DirectorBusinessFlowInstance(
                project_id=self._project.id,
                supervisor_run_id=run.id,
                plan_id=plan.id,
                plan_revision=plan.revision,
                flow_key=spec.flow_key,
                definition_key=definition.definition_key,
                definition_version=definition.definition_version,
                contract_hash=definition.contract_hash,
                input_hash=content_hash(spec.input),
                input_data=spec.input,
                scope_type=spec.scope_type,
                scope_entity_id=spec.scope_entity_id,
                created_by_turn_id=created_by_turn_id,
                status="waiting" if manual or external else "pending",
                wait_reason=(
                    "user_decision" if manual else "production_pending" if external else None
                ),
                revision=1,
            )
            self._session.add(instance)
            await self._session.flush()
            for step_spec in definition.steps:
                self._session.add(
                    DirectorBusinessFlowStep(
                        project_id=self._project.id,
                        instance_id=instance.id,
                        supervisor_run_id=run.id,
                        plan_id=plan.id,
                        plan_revision=plan.revision,
                        step_key=step_spec.step_key,
                        scope_type=spec.scope_type,
                        scope_entity_id=spec.scope_entity_id,
                        required=step_spec.required,
                        input_refs={
                            key: spec.input[key]
                            for key in step_spec.input_keys
                            if key in spec.input
                        },
                        completion_spec={"rule_id": step_spec.completion_rule_id},
                        dependencies=list(step_spec.dependencies),
                        result_refs=[],
                        status=(
                            "waiting_user" if manual
                            else "waiting_execution" if external
                            else "pending"
                        ),
                        wait_reason=(
                            definition.steps[0].completion_rule_id if manual
                            else f"{step_spec.domain_receipt}_pending" if external
                            else None
                        ),
                    )
                )
            await self._session.flush()
            await self._notify_instance(instance)
            created.append(instance)
        return created

    async def _require_scope(self, scope_type: str, scope_entity_id: UUID) -> None:
        if scope_type == "project":
            if scope_entity_id != self._project.id:
                raise NotFoundError("flow scope not found")
            return
        if scope_type == "scene":
            found = await self._session.scalar(
                select(Scene.id)
                .join(Episode, Episode.id == Scene.episode_id)
                .where(
                    Scene.id == scope_entity_id,
                    Episode.project_id == self._project.id,
                )
            )
        else:
            found = await self._session.scalar(
                select(Shot.id).where(
                    Shot.id == scope_entity_id,
                    Shot.project_id == self._project.id,
                )
            )
        if found is None:
            raise NotFoundError("flow scope not found")

    # ----- dispositions ----------------------------------------------------
    async def apply_dispositions(
        self,
        *,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        dispositions: Mapping[str, str] | None,
    ) -> dict[str, object]:
        """Retain/supersede/cancel every prior non-terminal instance exactly once."""
        instances = await self.list_for_run(run.id)
        prior = [
            instance
            for instance in instances
            if instance.plan_id != plan.id and instance.status not in INSTANCE_TERMINAL
        ]
        chosen = dict(dispositions or {})
        unknown = set(chosen) - {str(instance.id) for instance in prior}
        if unknown:
            raise ValidationAppError(
                "flow_dispositions 只能引用当前计划之前的非终态流程",
                details={"code": "BUSINESS_FLOW_DISPOSITION_UNKNOWN"},
            )
        missing = [str(instance.id) for instance in prior if str(instance.id) not in chosen]
        if missing:
            raise ConflictError(
                "新计划必须为每个既有非终态流程给出 retain/supersede/cancel",
                details={
                    "code": "BUSINESS_FLOW_DISPOSITION_REQUIRED",
                    "missing": missing,
                },
            )
        counts = {"retain": 0, "supersede": 0, "cancel": 0}
        retained: list[str] = []
        current = {
            spec.flow_key: spec
            for spec in validate_plan_flows(plan.plan_data.get("flows"), allow_empty=True)
        }
        for instance in prior:
            decision = chosen[str(instance.id)]
            if decision == "retain":
                spec = current.get(instance.flow_key)
                if (
                    spec is None
                    or instance.definition_key
                    in {SERIES_EXPORTS.definition_key, SERIES_ARRANGEMENT.definition_key}
                    or spec.definition_key != instance.definition_key
                    or spec.definition_version != instance.definition_version
                    or spec.scope_type != instance.scope_type
                    or spec.scope_entity_id != instance.scope_entity_id
                    or content_hash(spec.input) != instance.input_hash
                ):
                    raise ConflictError(
                        "输入或定义已变化的流程不能 retain",
                        details={
                            "code": "BUSINESS_FLOW_RETAIN_INELIGIBLE",
                            "instance_id": str(instance.id),
                        },
                    )
                counts["retain"] += 1
                retained.append(instance.flow_key)
                continue
            if decision not in {"supersede", "cancel"}:
                raise ValidationAppError(
                    "不支持的流程处置", details={"code": "BUSINESS_FLOW_DISPOSITION_UNKNOWN"},
                )
            await self._cancel_instance(
                instance,
                terminal_reason="superseded" if decision == "supersede" else "cancelled",
            )
            counts[decision] += 1
        result: dict[str, object] = dict(counts)
        result["retained_flow_keys"] = retained
        return result

    async def _cancel_instance(
        self, instance: DirectorBusinessFlowInstance, *, terminal_reason: str,
    ) -> None:
        now = datetime.now(UTC)
        instance.status = "cancelled"
        instance.terminal_reason = terminal_reason
        instance.wait_reason = None
        instance.finished_at = now
        instance.revision += 1
        instance.updated_at = now
        for step in await self._steps_of(instance.id):
            if step.status in STEP_TERMINAL:
                continue
            step.status = "cancelled"
            step.wait_reason = None
            step.revision += 1
            step.updated_at = now
            await self._notify_step(step)
        await self._session.flush()
        await self._notify_instance(instance)

    async def cancel_run(self, run: DirectorMasterRun, *, reason: str) -> int:
        """Cancel unfinished flows of a stopped run; successes stay readable."""
        cancelled = 0
        for instance in await self.list_for_run(run.id):
            if instance.status in INSTANCE_TERMINAL:
                continue
            await self._cancel_instance(instance, terminal_reason=reason or "cancelled")
            cancelled += 1
        return cancelled

    # ----- execution -------------------------------------------------------
    async def ready_steps(
        self, instance: DirectorBusinessFlowInstance
    ) -> list[DirectorBusinessFlowStep]:
        steps = await self._steps_of(instance.id)
        by_key = {step.step_key: step for step in steps}
        ready: list[DirectorBusinessFlowStep] = []
        for step in steps:
            if step.status != "pending":
                continue
            dependencies = [str(key) for key in (step.dependencies or [])]
            if all(
                by_key.get(key) is not None
                and by_key[key].status in {"succeeded", "skipped"}
                for key in dependencies
            ):
                ready.append(step)
        return ready

    async def complete_film_receipts(self, instance_id: UUID) -> dict[str, dict[str, object]]:
        """Only succeeded step attempts can supply committed domain identities."""
        rows = await self._session.execute(
            select(DirectorBusinessFlowStep.step_key, DirectorBusinessFlowStepAttempt.receipt_ref)
            .join(DirectorBusinessFlowStepAttempt,
                  DirectorBusinessFlowStepAttempt.step_id == DirectorBusinessFlowStep.id)
            .where(DirectorBusinessFlowStep.instance_id == instance_id,
                   DirectorBusinessFlowStep.project_id == self._project.id,
                   DirectorBusinessFlowStep.status == "succeeded",
                   DirectorBusinessFlowStepAttempt.status == "succeeded")
            .order_by(DirectorBusinessFlowStepAttempt.attempt_no)
        )
        return {key: receipt for key, receipt in rows if receipt is not None}

    async def latest_domain_attempt(
        self, step: DirectorBusinessFlowStep, *, lock: bool = True,
    ) -> DirectorBusinessFlowStepAttempt | None:
        query = select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.step_id == step.id,
            DirectorBusinessFlowStepAttempt.project_id == self._project.id,
        ).order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc()).limit(1)
        return await self._session.scalar(query.with_for_update() if lock else query)

    async def complete_film_steps(
        self, plan: DirectorMasterRunPlan, *, instance_id: UUID | None = None,
    ) -> list[tuple[
        DirectorBusinessFlowInstance,
        DirectorBusinessFlowStep,
        DirectorBusinessFlowStepAttempt | None,
    ]]:
        query = select(DirectorBusinessFlowInstance).where(
            DirectorBusinessFlowInstance.supervisor_run_id == plan.master_run_id,
            DirectorBusinessFlowInstance.plan_id == plan.id,
            DirectorBusinessFlowInstance.project_id == self._project.id,
        )
        if instance_id is not None:
            query = query.where(DirectorBusinessFlowInstance.id == instance_id)
        instances = await self._session.scalars(query)
        return [(instance, step, await self.latest_domain_attempt(step, lock=False))
                for instance in instances for step in await self._steps_of(instance.id)]

    async def complete_film_predecessors(
        self, plan: DirectorMasterRunPlan, instance: DirectorBusinessFlowInstance,
    ) -> dict[str, dict[str, dict[str, object]]] | None:
        """Cross-instance edges are frozen in this exact Plan and require durable success."""
        prerequisites = {
            str(edge["before"]) for edge in plan.plan_data["dependencies"]
            if edge["after"] == instance.flow_key
        }
        if not prerequisites:
            return {}
        ready = list(await self._session.scalars(select(DirectorBusinessFlowInstance).where(
            DirectorBusinessFlowInstance.supervisor_run_id == plan.master_run_id,
            DirectorBusinessFlowInstance.plan_id == plan.id,
            DirectorBusinessFlowInstance.project_id == self._project.id,
            DirectorBusinessFlowInstance.flow_key.in_(prerequisites),
            DirectorBusinessFlowInstance.status == "succeeded",
        )))
        if {row.flow_key for row in ready} != prerequisites:
            return None
        return {row.flow_key: await self.complete_film_receipts(row.id) for row in ready}

    async def generation_did_not_start(self, node_run_id: UUID) -> bool:
        """A stale first-send fence and absence of an operation prove no Create."""
        node = await self._session.scalar(select(NodeRun).where(
            NodeRun.id == node_run_id, NodeRun.project_id == self._project.id,
            NodeRun.status == "failed", NodeRun.error_code == "PLANNED_EXECUTION_STALE",
        ).with_for_update(read=True))
        if node is None:
            return False
        operation = await self._session.scalar(select(ProviderOperation.id).where(
            ProviderOperation.node_run_id == node.id,
        ).limit(1))
        return operation is None

    async def retry_complete_film(
        self, *, run: DirectorMasterRun, instance_id: UUID, step_key: str,
    ) -> DirectorBusinessFlowStep:
        from app.director.complete_film_plan import COMPLETE_FILM_DEFINITIONS

        instance = await self._session.scalar(
            select(DirectorBusinessFlowInstance).where(
                DirectorBusinessFlowInstance.id == instance_id,
                DirectorBusinessFlowInstance.plan_id == run.current_plan_id,
                DirectorBusinessFlowInstance.supervisor_run_id == run.id,
                DirectorBusinessFlowInstance.project_id == self._project.id,
                DirectorBusinessFlowInstance.definition_key.in_(COMPLETE_FILM_DEFINITIONS),
            ).with_for_update()
        )
        if instance is None or instance.status != "waiting":
            raise ConflictError("当前成片计划没有可重试步骤")
        steps = {row.step_key: row for row in await self._steps_of(instance.id)}
        step = steps.get(step_key)
        if step is None or step.status != "waiting_user":
            raise ConflictError("该步骤当前不可重试")
        attempt = await self.latest_domain_attempt(step)
        if (
            attempt is None or attempt.status != "waiting_user" or attempt.unresolved_external
            or (attempt.receipt_ref or {}).get("retryable") is not True
        ):
            raise ConflictError("该步骤当前不可重试")
        now = datetime.now(UTC)
        attempt.status = "failed"
        attempt.error_code = str(
            (attempt.receipt_ref or {}).get("code") or "COMPLETE_FILM_STEP_FAILED"
        )
        attempt.revision += 1
        attempt.updated_at = now
        restart = [step]
        if step_key == "deliver":
            queued = steps["queue_export"]
            if queued.status != "succeeded":
                raise ConflictError("找不到原成片任务的受理回执")
            restart.append(queued)
        elif step_key == "adopt_media":
            generated = steps["generate_media"]
            accepted = await self.latest_domain_attempt(generated)
            raw_node = (accepted.receipt_ref or {}).get("node_run_id") if accepted else None
            if (
                generated.status != "succeeded" or accepted is None or not isinstance(raw_node, str)
                or not await self.generation_did_not_start(UUID(raw_node))
            ):
                raise ConflictError("原生成请求仍须核对，不能重试")
            origin = await self._session.scalar(select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.generate_media",
                DirectorBusinessFlowStepAttempt.node_run_id == UUID(raw_node),
                DirectorBusinessFlowStepAttempt.status == "succeeded",
                DirectorBusinessFlowStepAttempt.unresolved_external.is_(False),
            ).with_for_update())
            if origin is None:
                raise ConflictError("缺少原生成请求的受理回执")
            for generation_attempt in {origin, accepted}:
                generation_attempt.status = "failed"
                generation_attempt.error_code = "PLANNED_EXECUTION_STALE"
                generation_attempt.receipt_ref = {
                    **(generation_attempt.receipt_ref or {}), "first_send_never_started": True,
                }
                generation_attempt.revision += 1
                generation_attempt.updated_at = now
            restart.append(generated)
        for row in restart:
            row.status = "pending"
            row.wait_reason = None
            row.revision += 1
            row.updated_at = now
        await self._session.flush()
        for row in restart:
            await self._notify_step(row)
        await self._settle_instance(instance)
        return step

    async def record_domain_observation(
        self,
        *,
        run: DirectorMasterRun,
        instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep,
        observation: DomainFlowObservation,
        observed_control_epoch: int | None = None,
        attempt_no: int = 1,
    ) -> DirectorBusinessFlowInstance:
        """Reconcile an original domain receipt while the owning run is locked."""
        definition = self._registry.require(instance.definition_key, instance.definition_version)
        spec = next((item for item in definition.steps if item.step_key == step.step_key), None)
        if (
            instance.contract_hash != definition.contract_hash
            or instance.supervisor_run_id != run.id
            or instance.project_id != self._project.id
            or step.instance_id != instance.id
            or spec is None
            or spec.domain_receipt is None
        ):
            raise ConflictError("该领域回执不属于当前流程")
        if step.status in {"succeeded", "failed", "skipped"}:
            return instance
        attempt = await self._session.scalar(
            select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.step_id == step.id,
                DirectorBusinessFlowStepAttempt.attempt_no == attempt_no,
            ).with_for_update()
        )
        now = datetime.now(UTC)
        if attempt is None:
            attempt = DirectorBusinessFlowStepAttempt(
                project_id=self._project.id,
                step_id=step.id,
                instance_id=instance.id,
                supervisor_run_id=run.id,
                plan_id=instance.plan_id,
                plan_revision=instance.plan_revision,
                scope_type=step.scope_type,
                scope_entity_id=step.scope_entity_id,
                attempt_no=attempt_no,
                control_epoch=run.control_epoch,
                input_hash=content_hash(step.input_refs),
                payload_hash=content_hash({"action": spec.tool_name, "input": step.input_refs}),
                input_snapshot=dict(step.input_refs),
                action_kind=spec.action_kind,
                action_key=spec.tool_name,
                command_key=f"flow:{step.id}:{attempt_no}",
                status="pending",
                revision=0,
            )
            self._session.add(attempt)
        if (
            spec.tool_name == "complete_film.generate_media" and observation.status == "succeeded"
            and observation.evidence.get("retained") is not True
        ):
            attempt.node_run_id = UUID(str(observation.evidence["node_run_id"]))
        attempt_status = (
            "unknown_submission" if observation.unresolved_external else observation.status
        )
        error = observation.detail if observation.status == "failed" else None
        evidence = dict(observation.evidence)
        if spec.domain_receipt == "source_extraction" and attempt.receipt_ref:
            stored = attempt.receipt_ref.get("blocks")
            snapshot = evidence.get("blocks")
            if isinstance(stored, list) and (
                not isinstance(snapshot, list) or len(stored) > len(snapshot)
            ):
                evidence["blocks"] = stored
        if (
            attempt.status != attempt_status
            or attempt.receipt_ref != evidence
            or attempt.result_refs != observation.references
            or attempt.error_code != error
            or attempt.unresolved_external != observation.unresolved_external
        ):
            attempt.status = attempt_status
            attempt.receipt_ref = evidence
            attempt.result_refs = observation.references
            attempt.error_code = error
            attempt.unresolved_external = observation.unresolved_external
            attempt.revision += 1
            attempt.updated_at = now
        if (
            run.desired_state != "run" or instance.status in INSTANCE_TERMINAL
            or observed_control_epoch is not None and observed_control_epoch != run.control_epoch
        ):
            await self._session.flush()
            return instance
        if (
            step.status != observation.status
            or step.wait_reason != observation.detail
            or step.result_refs != observation.references
        ):
            step.status = observation.status
            step.wait_reason = (
                observation.detail if observation.status.startswith("waiting_") else None
            )
            step.result_refs = observation.references
            step.revision += 1
            step.updated_at = now
            await self._session.flush()
            await self._notify_step(step)
            return await self._settle_instance(instance)
        return instance

    async def advance(
        self,
        instance: DirectorBusinessFlowInstance,
        *,
        executor: FlowActionExecutor,
        max_parallel: int = 2,
        domain: tuple[DirectorMasterRun, FlowDomainObserver] | None = None,
    ) -> DirectorBusinessFlowInstance:
        """Run dependency-ready steps through the controlled tool registry.

        Read/proposal/apply actions are database-only in this batch, so the
        caller's transaction stays short. Production/repair actions are recorded
        as waiting until the authorized admission port is wired (I6b); this
        service never submits a Provider create on its own.
        """
        if not 1 <= max_parallel <= 4:
            raise ValidationAppError("max_parallel must be between 1 and 4")
        if instance.status in INSTANCE_TERMINAL:
            return instance
        if domain is not None and domain[0].desired_state != "run":
            return instance
        definition = self._registry.get_versioned(
            instance.definition_key, instance.definition_version
        )
        if definition is None or instance.contract_hash != definition.contract_hash:
            if instance.wait_reason != "definition_unavailable":
                instance.status = "waiting"
                instance.wait_reason = "definition_unavailable"
                instance.revision += 1
                await self._session.flush()
                await self._notify_instance(instance)
            return instance
        specs = {spec.step_key: spec for spec in definition.steps}
        semaphore = asyncio.Semaphore(max_parallel)
        await self._recover_stuck_attempts(instance)
        if instance.status in INSTANCE_TERMINAL:
            return instance

        async def invoke(
            step: DirectorBusinessFlowStep,
            spec: FlowStepSpec,
            attempt: DirectorBusinessFlowStepAttempt,
            thread_id: UUID | None,
        ) -> dict[str, object] | FlowActionError:
            async with semaphore:
                try:
                    return await executor.execute(
                        action_key=spec.tool_name,
                        arguments=dict(step.input_refs or {}),
                        call_id=attempt.command_key,
                        scope_type=step.scope_type,
                        scope_entity_id=step.scope_entity_id,
                        attempt_id=attempt.id,
                        thread_id=thread_id,
                    )
                except FlowActionError as exc:
                    return exc

        # Each wave prepares attempts in the session, runs the tool calls
        # concurrently without touching it, then records results sequentially.
        # SQLAlchemy sessions are not concurrency-safe, so this is the only
        # supported shape for controlled parallelism.
        for _wave in range(len(definition.steps) + 1):
            ready = await self.ready_steps(instance)
            if not ready:
                break
            instance.status = "running"
            instance.wait_reason = "flow_running"
            instance.revision += 1
            instance.updated_at = datetime.now(UTC)
            await self._session.flush()
            await self._notify_instance(instance)
            prepared: list[
                tuple[
                    DirectorBusinessFlowStep,
                    FlowStepSpec,
                    DirectorBusinessFlowStepAttempt,
                    UUID | None,
                ]
            ] = []
            thread_id = await self._origin_thread_id(instance)
            for step in ready:
                spec = specs[step.step_key]
                if domain is not None and spec.domain_receipt is not None:
                    run, observer = domain
                    observation = await observer.observe(run, instance, step, spec.domain_receipt)
                    await self.record_domain_observation(
                        run=run, instance=instance, step=step, observation=observation,
                    )
                    continue
                attempt = await self._prepare_attempt(instance, step, spec)
                if attempt is not None:
                    prepared.append((step, spec, attempt, thread_id))
            await self._session.flush()
            if not prepared:
                continue
            outcomes = await asyncio.gather(
                *(invoke(step, spec, attempt, thread) for step, spec, attempt, thread in prepared)
            )
            for (step, _spec, attempt, _thread), outcome in zip(
                prepared, outcomes, strict=True
            ):
                if isinstance(outcome, FlowActionError):
                    await self._record_failure(attempt, step, outcome)
                else:
                    await self._record_result(attempt, step, outcome)
        return await self._settle_instance(instance)

    async def _origin_thread_id(
        self, instance: DirectorBusinessFlowInstance
    ) -> UUID | None:
        if instance.created_by_turn_id is None:
            return None
        turn = await self._session.get(DirectorTurn, instance.created_by_turn_id)
        return turn.thread_id if turn is not None else None

    async def _recover_stuck_attempts(
        self, instance: DirectorBusinessFlowInstance
    ) -> None:
        """Fail attempts whose owner vanished; never replay their side effects."""
        cutoff = datetime.now(UTC) - timedelta(seconds=FLOW_ATTEMPT_STALE_SECONDS)
        stuck = [
            attempt
            for attempt in await self._session.scalars(
                select(DirectorBusinessFlowStepAttempt).where(
                    DirectorBusinessFlowStepAttempt.instance_id == instance.id,
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                    DirectorBusinessFlowStepAttempt.status == "running",
                )
            )
            if attempt.updated_at is not None and _utc(attempt.updated_at) < cutoff
        ]
        if not stuck:
            return
        now = datetime.now(UTC)
        for attempt in stuck:
            attempt.status = "failed"
            attempt.error_code = "FLOW_ATTEMPT_STALE"
            attempt.revision += 1
            attempt.updated_at = now
            step = await self._session.get(DirectorBusinessFlowStep, attempt.step_id)
            if step is not None and step.status == "running":
                step.status = "failed"
                step.wait_reason = None
                step.revision += 1
                step.updated_at = now
                await self._notify_step(step)
        await self._session.flush()
        await self._settle_instance(instance)

    async def _prepare_attempt(
        self,
        instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep,
        spec: FlowStepSpec,
    ) -> DirectorBusinessFlowStepAttempt | None:
        if spec.action_kind in {"production", "repair"}:
            # Authorized production admission belongs to I6b; never create here.
            step.status = "waiting_execution"
            step.wait_reason = "production_admission_pending"
            step.revision += 1
            step.updated_at = datetime.now(UTC)
            await self._notify_step(step)
            return None
        if spec.domain_receipt is not None:
            step.status = "waiting_execution"
            step.wait_reason = f"{spec.domain_receipt}_pending"
            step.revision += 1
            step.updated_at = datetime.now(UTC)
            await self._notify_step(step)
            return None
        attempt_no = int(
            await self._session.scalar(
                select(func.coalesce(func.max(DirectorBusinessFlowStepAttempt.attempt_no), 0))
                .where(DirectorBusinessFlowStepAttempt.step_id == step.id)
            )
            or 0
        ) + 1
        attempt = DirectorBusinessFlowStepAttempt(
            project_id=self._project.id,
            step_id=step.id,
            instance_id=instance.id,
            supervisor_run_id=instance.supervisor_run_id,
            plan_id=instance.plan_id,
            plan_revision=instance.plan_revision,
            scope_type=step.scope_type,
            scope_entity_id=step.scope_entity_id,
            attempt_no=attempt_no,
            control_epoch=0,
            input_hash=content_hash(dict(step.input_refs or {})),
            payload_hash=content_hash({"tool": spec.tool_name, "input": step.input_refs}),
            input_snapshot=dict(step.input_refs or {}),
            action_kind=spec.action_kind,
            action_key=spec.tool_name,
            command_key=f"flow:{step.id}:{attempt_no}",
            status="running",
            revision=1,
        )
        self._session.add(attempt)
        step.status = "running"
        step.revision += 1
        step.updated_at = datetime.now(UTC)
        await self._notify_step(step)
        return attempt

    async def _record_result(
        self,
        attempt: DirectorBusinessFlowStepAttempt,
        step: DirectorBusinessFlowStep,
        result: Mapping[str, object],
    ) -> None:
        now = datetime.now(UTC)
        ok = result.get("ok") is True
        attempt.receipt_ref = dict(result)
        attempt.status = "succeeded" if ok else "failed"
        attempt.error_code = None if ok else str(result.get("error_code") or "ACTION_FAILED")[:80]
        attempt.result_refs = _result_refs(result)
        attempt.revision += 1
        attempt.updated_at = now
        step.result_refs = attempt.result_refs
        if ok:
            raw_ids = result.get("proposal_ids")
            proposal_ids = (
                [str(value) for value in raw_ids if value is not None]
                if isinstance(raw_ids, list)
                else []
            )
            step.status = "waiting_user" if proposal_ids else "succeeded"
            step.wait_reason = "proposal_pending" if proposal_ids else None
        else:
            denied = attempt.error_code == "ToolPermissionDenied"
            step.status = "blocked" if denied else "failed"
            step.wait_reason = "permission_denied" if denied else None
        step.revision += 1
        step.updated_at = now
        await self._session.flush()
        await self._notify_step(step)

    async def _record_failure(
        self,
        attempt: DirectorBusinessFlowStepAttempt,
        step: DirectorBusinessFlowStep,
        error: FlowActionError,
    ) -> None:
        now = datetime.now(UTC)
        attempt.error_code = error.code[:80]
        attempt.status = "unknown_submission" if error.unknown_submission else "failed"
        attempt.unresolved_external = error.unknown_submission
        attempt.revision += 1
        attempt.updated_at = now
        step.status = "waiting_execution" if error.unknown_submission else "failed"
        step.wait_reason = "unknown_submission" if error.unknown_submission else None
        step.revision += 1
        step.updated_at = now
        await self._session.flush()
        await self._notify_step(step)

    async def _settle_instance(
        self, instance: DirectorBusinessFlowInstance
    ) -> DirectorBusinessFlowInstance:
        if instance.status in INSTANCE_TERMINAL:
            return instance
        steps = await self._steps_of(instance.id)
        required = [step for step in steps if step.required]
        now = datetime.now(UTC)
        if required and all(step.status == "succeeded" for step in required):
            instance.status = "succeeded"
            instance.terminal_reason = "all_required_steps_succeeded"
            instance.wait_reason = None
            instance.finished_at = now
        elif any(step.status in {"failed", "blocked"} for step in steps):
            instance.status = "failed"
            instance.terminal_reason = "step_failed"
            instance.wait_reason = None
            instance.finished_at = now
        elif any(step.status == "waiting_user" for step in steps):
            instance.status = "waiting"
            instance.wait_reason = "user_decision"
        elif any(step.status == "waiting_execution" for step in steps):
            instance.status = "waiting"
            instance.wait_reason = next(
                (step.wait_reason for step in steps if step.wait_reason == "unknown_submission"),
                "production_pending",
            )
        elif required and all(step.status in STEP_TERMINAL for step in required):
            instance.status = "succeeded"
            instance.terminal_reason = "required_steps_terminal"
            instance.wait_reason = None
            instance.finished_at = now
        else:
            instance.status = "waiting"
            instance.wait_reason = "flow_progress_pending"
        instance.revision += 1
        instance.updated_at = now
        await self._session.flush()
        await self._notify_instance(instance)
        return instance

    # ----- projections -----------------------------------------------------
    async def _effective_instances(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> list[DirectorBusinessFlowInstance]:
        """Plan flows plus instances retained from an earlier plan (same identity)."""
        instances = await self.list_for_run(run.id)
        dispositions = normalize_dispositions(plan.plan_data.get("flow_dispositions")) or {}
        effective: list[DirectorBusinessFlowInstance] = []
        for spec in validate_plan_flows(plan.plan_data.get("flows"), allow_empty=True):
            definition = self._registry.get_versioned(spec.definition_key, spec.definition_version)
            matches = [
                item
                for item in instances
                if (item.plan_id == plan.id or dispositions.get(str(item.id)) == "retain")
                and item.flow_key == spec.flow_key
                and item.definition_key == spec.definition_key
                and item.definition_version == spec.definition_version
                and definition is not None
                and item.contract_hash == definition.contract_hash
                and item.scope_type == spec.scope_type
                and item.scope_entity_id == spec.scope_entity_id
                and item.input_hash == content_hash(spec.input)
            ]
            if len(matches) == 1:
                effective.append(matches[0])
        return effective

    async def effective_flow(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan, flow_key: str,
    ) -> DirectorBusinessFlowInstance | None:
        return next(
            (
                instance for instance in await self._effective_instances(run=run, plan=plan)
                if instance.flow_key == flow_key
            ),
            None,
        )

    async def run_activity(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
        unresolved_external_count: int,
    ) -> tuple[str, str | None]:
        """Read the active plan's runnable steps and the original execution receipts."""
        from app.director.complete_film_plan import COMPLETE_FILM_DEFINITIONS

        instances = await self._effective_instances(run=run, plan=plan)
        live = [instance for instance in instances if instance.status not in INSTANCE_TERMINAL]
        waiting = {"unknown_submission"} if unresolved_external_count else set()
        if any(instance.status == "failed" for instance in instances):
            waiting.add("resource_unavailable")
        if len(instances) != len(validate_plan_flows(plan.plan_data["flows"], allow_empty=True)):
            waiting.add("definition_unavailable")
        steps = list(await self._session.scalars(select(DirectorBusinessFlowStep).where(
            DirectorBusinessFlowStep.project_id == self._project.id,
            DirectorBusinessFlowStep.instance_id.in_([instance.id for instance in live]),
            DirectorBusinessFlowStep.required.is_(True),
        ))) if live else []
        nodes = await self._active_plan_node_ids(steps)
        blocked_instances: set[UUID] = set()
        active = any(step.status in {"ready", "running"} for step in steps)
        if nodes:
            rows = await self._session.execute(
                select(NodeRun.id, NodeRun.status, NodeRun.error_code, ProviderOperation.status)
                .outerjoin(ProviderOperation, (ProviderOperation.node_run_id == NodeRun.id)
                           & (ProviderOperation.purpose == "primary"))
                .where(NodeRun.project_id == self._project.id, NodeRun.id.in_(nodes))
            )
            for node_id, status, error, operation in rows:
                if operation == "unknown_submission" or error == "PROVIDER_SUBMISSION_UNKNOWN":
                    waiting.add("unknown_submission")
                    blocked_instances.update(nodes[node_id])
                elif status in {"running", "cancel_requested"} or operation in _ACTIVE_OPERATIONS:
                    active = True
                elif status in {"queued", "failed", "cancelled"}:
                    fallback = (
                        "production_pending" if status == "queued" else "resource_unavailable"
                    )
                    waiting.add(self._goal_wait_reason(error, fallback=fallback))
                    blocked_instances.update(nodes[node_id])

        for step in steps:
            if step.status == "waiting_user":
                waiting.add(self._goal_wait_reason(step.wait_reason, fallback="user_decision"))
            elif step.status == "waiting_execution":
                waiting.add(self._goal_wait_reason(step.wait_reason, fallback="production_pending"))
        succeeded = {instance.flow_key for instance in instances if instance.status == "succeeded"}
        for instance in live:
            if (
                not active and instance.definition_key in COMPLETE_FILM_DEFINITIONS
                and instance.status != "paused"
                and instance.id not in blocked_instances
                and all(edge["before"] in succeeded for edge in plan.plan_data["dependencies"]
                        if edge["after"] == instance.flow_key)
                and await self.ready_steps(instance)
            ):
                active = True
        if active:
            return "running", None
        reason = next((item for item in _RUN_WAIT_PRIORITY if item in waiting), None)
        return "waiting", reason or run.wait_reason or "production_pending"

    async def _active_plan_node_ids(
        self, steps: list[DirectorBusinessFlowStep],
    ) -> dict[UUID, set[UUID]]:
        if not steps:
            return {}
        attempts = await self._session.scalars(select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.project_id == self._project.id,
            DirectorBusinessFlowStepAttempt.step_id.in_([step.id for step in steps]),
        ).order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc()))
        seen: set[UUID] = set()
        nodes: dict[UUID, set[UUID]] = {}
        for attempt in attempts:
            if attempt.step_id in seen:
                continue
            seen.add(attempt.step_id)
            identity = attempt.node_run_id or (attempt.receipt_ref or {}).get("node_run_id")
            try:
                node_id = UUID(str(identity))
            except ValueError:
                continue
            nodes.setdefault(node_id, set()).add(attempt.instance_id)
        return nodes

    @staticmethod
    def _goal_wait_reason(reason: str | None, *, fallback: str) -> str:
        if reason in _RUN_WAIT_PRIORITY:
            return reason
        code = (reason or "").upper()
        if code.lower() in _RUN_WAIT_PRIORITY:
            return code.lower()
        if code.startswith("EGRESS_") or code == "SOURCE_USE_BLOCKED":
            return "policy_denied"
        if "REVIEW" in code:
            return "review_required"
        if "AUTHORIZATION" in code or code == "FLOW_PRODUCTION_LIMIT":
            return "authorization_required"
        if code in {
            "PLANNED_EXECUTION_STALE", "COMPLETE_FILM_INPUT_CHANGED", "SHOT_VERSION_MISMATCH",
        }:
            return "input_stale"
        return fallback

    async def settle_domain_goal(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
    ) -> None:
        """Complete an exact receipt-only plan after all its required flow checks."""
        if (
            run.desired_state != "run"
            or run.status not in {"running", "waiting"}
            or run.current_plan_id != instance.plan_id
            or instance.status not in {"succeeded", "failed"}
        ):
            return
        plan = await self._session.get(DirectorMasterRunPlan, instance.plan_id)
        if plan is None or plan.plan_data.get("completion") != [
            {"rule_id": "business_flow_completed_v1"}
        ]:
            return
        if instance.status == "succeeded":
            completion = await self.completion(run=run, plan=plan)
            if completion["satisfied"] is not True:
                return
        elif len(validate_plan_flows(plan.plan_data.get("flows"))) != 1:
            return
        now = datetime.now(UTC)
        run.status = instance.status
        run.wait_reason = None
        run.finished_at = now
        run.updated_at = now
        run.revision += 1
        await append_master_run_notice(
            self._session, project_id=run.project_id, actor_id=run.actor_id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )

    async def delivery_output(
        self,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        slot: SeriesSlot,
        count: int,
    ) -> BoundDeliveryOutput | None:
        definition = slot_definition(slot)
        instance = await self._session.scalar(
            select(DirectorBusinessFlowInstance)
            .where(
                DirectorBusinessFlowInstance.project_id == self._project.id,
                DirectorBusinessFlowInstance.supervisor_run_id == run.id,
                DirectorBusinessFlowInstance.plan_id == plan.id,
                DirectorBusinessFlowInstance.plan_revision == plan.revision,
                DirectorBusinessFlowInstance.flow_key == slot.flow_key,
                DirectorBusinessFlowInstance.status.in_(("waiting", "running", "succeeded")),
                DirectorBusinessFlowInstance.definition_key == definition.definition_key,
                DirectorBusinessFlowInstance.definition_version
                == definition.definition_version,
                DirectorBusinessFlowInstance.contract_hash == definition.contract_hash,
                DirectorBusinessFlowInstance.scope_entity_id == self._project.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if instance is None or instance.input_hash != content_hash(
            {"planned_episode_count": count}
        ):
            return None
        step = await self._session.scalar(
            select(DirectorBusinessFlowStep)
            .where(
                DirectorBusinessFlowStep.instance_id == instance.id,
                DirectorBusinessFlowStep.plan_id == plan.id,
                DirectorBusinessFlowStep.step_key == slot.step_key,
                DirectorBusinessFlowStep.scope_type == "project",
                DirectorBusinessFlowStep.scope_entity_id == self._project.id,
                DirectorBusinessFlowStep.status.in_(("waiting_user", "succeeded")),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if step is None or step.input_refs != {"planned_episode_count": count}:
            return None
        return BoundDeliveryOutput(
            master_run_id=run.id, control_epoch=run.control_epoch,
            plan_id=plan.id,
            project_id=self._project.id,
            flow_instance_id=instance.id,
            step_id=step.id,
            plan_revision=plan.revision,
            plan_hash=plan.plan_hash,
            definition_hash=instance.contract_hash,
            slot=slot,
        )

    async def record_episode_apply(
        self, binding: BoundDeliveryOutput, item: DirectorProposalItem, episode: Episode,
    ) -> None:
        from app.director.story_arrangement import record_episode

        step, complete = await record_episode(self._session, binding, item, episode)
        await self._notify_step(step)
        if complete:
            instance = await self.get(binding.flow_instance_id)
            await self._settle_instance(instance)

    async def observe_episode_exports(
        self,
        run: DirectorMasterRun,
        binding: BoundDeliveryOutput,
        result: DeliverySlotRead,
    ) -> None:
        step = await self._session.get(DirectorBusinessFlowStep, binding.step_id)
        instance = await self._session.get(DirectorBusinessFlowInstance, binding.flow_instance_id)
        assert step is not None and instance is not None
        if step.status == "succeeded":
            return
        refs: list[object] = [
            {
                "kind": "export",
                "id": str(p.export_id),
                "episode_id": str(p.episode_id),
                "node_run_id": str(p.render_node_run_id),
            }
            for p in result.packages
        ]
        self._session.add(
            DirectorBusinessFlowStepAttempt(
                project_id=self._project.id,
                step_id=step.id,
                instance_id=instance.id,
                supervisor_run_id=run.id,
                plan_id=binding.plan_id,
                plan_revision=binding.plan_revision,
                scope_type="project",
                scope_entity_id=self._project.id,
                attempt_no=1,
                control_epoch=run.control_epoch,
                input_hash=instance.input_hash,
                payload_hash=content_hash(refs),
                input_snapshot=binding.model_dump(mode="json"),
                action_kind="review",
                action_key=SERIES_EXPORTS.steps[0].tool_name,
                command_key=f"flow:{step.id}:1",
                status="succeeded",
                revision=1,
                receipt_ref={"field": binding.slot.field, "exports": refs},
                result_refs=refs,
            )
        )
        step.status, step.wait_reason = "succeeded", None
        step.result_refs = refs
        step.revision += 1
        await self._session.flush()
        await self._notify_step(step)
        await self._settle_instance(instance)

    async def progress(self, run_id: UUID) -> dict[str, int]:
        steps = list(
            await self._session.scalars(
                select(DirectorBusinessFlowStep).where(
                    DirectorBusinessFlowStep.project_id == self._project.id,
                    DirectorBusinessFlowStep.supervisor_run_id == run_id,
                )
            )
        )
        required = [step for step in steps if step.required]
        unresolved = int(
            await self._session.scalar(
                select(func.count(DirectorBusinessFlowStepAttempt.id)).where(
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                    DirectorBusinessFlowStepAttempt.supervisor_run_id == run_id,
                    DirectorBusinessFlowStepAttempt.unresolved_external.is_(True),
                )
            )
            or 0
        )
        return {
            "required_steps": len(required),
            "completed_steps": sum(1 for step in required if step.status == "succeeded"),
            "waiting_user": sum(
                1 for step in required if step.status == "waiting_user"
            ),
            "waiting_execution": sum(
                1 for step in required if step.status == "waiting_execution"
            ),
            "blocked_steps": sum(1 for step in required if step.status == "blocked"),
            "unresolved_external_count": unresolved,
        }

    async def completion(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> dict[str, object]:
        """Evaluate registered completion rules over the plan's flow facts."""
        instances = await self._effective_instances(run=run, plan=plan)
        steps = [
            step
            for instance in instances
            for step in await self._steps_of(instance.id)
        ]
        required = [step for step in steps if step.required]
        unresolved = int(
            await self._session.scalar(
                select(func.count(DirectorBusinessFlowStepAttempt.id)).where(
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                    DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
                    DirectorBusinessFlowStepAttempt.unresolved_external.is_(True),
                )
            )
            or 0
        )
        specs = validate_plan_flows(plan.plan_data.get("flows"), allow_empty=True)
        active_production = int(
            await self._session.scalar(
                select(func.count(DirectorBusinessFlowStepAttempt.id)).where(
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                    DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
                    DirectorBusinessFlowStepAttempt.plan_id == plan.id,
                    DirectorBusinessFlowStepAttempt.action_kind.in_(("production", "repair")),
                    DirectorBusinessFlowStepAttempt.status.in_((
                        "pending", "running", "waiting_user", "waiting_execution",
                    )),
                )
            )
            or 0
        )
        complete_scope = bool(instances) and len(instances) == len(specs)
        required_keys = {
            (instance.id, spec.step_key)
            for instance in instances
            for spec in self._registry.require(
                instance.definition_key, instance.definition_version,
            ).steps
            if spec.required
        }
        all_succeeded = (
            complete_scope and bool(required)
            and {(step.instance_id, step.step_key) for step in required} == required_keys
            and all(step.status == "succeeded" for step in required)
        )
        flows_completed = complete_scope and all(
            instance.status == "succeeded" for instance in instances
        )
        checks = [
            {
                "rule_id": "all_required_steps_succeeded",
                "satisfied": all_succeeded,
                "required_steps": len(required),
                "completed_steps": sum(
                    1 for step in required if step.status == "succeeded"
                ),
            },
            {
                "rule_id": "no_unresolved_external",
                "satisfied": unresolved == 0 and active_production == 0,
                "unresolved_external_count": unresolved,
                **({"active_production_count": active_production} if active_production else {}),
            },
            {
                "rule_id": "business_flow_completed_v1",
                "satisfied": flows_completed,
                "flows": len(instances),
                "completed_flows": sum(
                    1 for instance in instances if instance.status == "succeeded"
                ),
            },
        ]
        return {
            "satisfied": all(bool(check["satisfied"]) for check in checks),
            "checks": checks,
        }

    # ----- helpers ---------------------------------------------------------
    async def _steps_of(self, instance_id: UUID) -> list[DirectorBusinessFlowStep]:
        return list(
            await self._session.scalars(
                select(DirectorBusinessFlowStep)
                .where(
                    DirectorBusinessFlowStep.instance_id == instance_id,
                    DirectorBusinessFlowStep.project_id == self._project.id,
                )
                .order_by(DirectorBusinessFlowStep.step_key)
            )
        )

    async def _notify_instance(self, instance: DirectorBusinessFlowInstance) -> None:
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=BusinessFlowChanged(
                run_id=instance.supervisor_run_id,
                instance_id=instance.id,
                revision=instance.revision,
                status=instance.status,
            ),
        )

    async def _notify_step(self, step: DirectorBusinessFlowStep) -> None:
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=BusinessStepChanged(
                instance_id=step.instance_id,
                step_id=step.id,
                revision=step.revision,
                status=step.status,
            ),
        )


def _result_refs(result: Mapping[str, object]) -> list[object]:
    refs: list[object] = []
    for key in ("proposal_ids", "artifact_ids", "asset_version_ids", "node_run_ids"):
        values = result.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            if value is not None:
                refs.append({"kind": key.removesuffix("_ids"), "id": str(value)})
    return refs


def with_step(
    definition: BusinessFlowDefinition, step: FlowStepSpec
) -> BusinessFlowDefinition:
    """Return a copy with one step replaced (test fixtures and versioning)."""
    steps = tuple(step if item.step_key == step.step_key else item for item in definition.steps)
    return replace(definition, steps=steps)


__all__ = [
    "BusinessFlowDefinition",
    "BusinessFlowDefinitionRegistry",
    "BusinessFlowService",
    "COMPLETION_RULE_IDS",
    "DEFAULT_DEFINITIONS",
    "FlowActionError",
    "FlowActionExecutor",
    "FlowStepSpec",
    "PlanFlowSpec",
    "SHOT_PROMPT_REVIEW_V1",
    "content_hash",
    "definition_registry",
    "validate_plan_flows",
    "with_step",
]
