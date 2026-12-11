"""Domain observation and plan-flow contracts for business flow actions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

from app.director.business_flow_definitions import (
    FLOW_SCOPE_TYPES,
    PLAN_FLOW_KEYS,
    BusinessFlowDefinition,
)
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
)
from app.director.master_run_models import DirectorMasterRun
from app.shared.errors import ValidationAppError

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
