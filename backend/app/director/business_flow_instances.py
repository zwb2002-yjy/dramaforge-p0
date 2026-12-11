"""Create, dispose and cancel business flow instances from confirmed plans."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.contracts.production_facts import ProductionRunPort
from app.director.agent_tools import ToolRegistry
from app.director.business_flow_actions import (
    validate_plan_flows,
)
from app.director.business_flow_definitions import (
    INSTANCE_TERMINAL,
    STEP_TERMINAL,
    BusinessFlowDefinitionRegistry,
    content_hash,
    definition_registry,
)
from app.director.business_flow_engine import BusinessFlowEngine
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
)
from app.director.business_flow_reads import BusinessFlowReads
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.plan_retirement import RETIRED_FILM_DEFINITIONS
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError


class BusinessFlowInstances:
    """Caller owns the transaction; every method re-checks project ownership."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
        reads: BusinessFlowReads | None = None,
        engine: BusinessFlowEngine,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._registry = registry or definition_registry()
        self._run_production = run_production
        self._reads = reads if reads is not None else BusinessFlowReads(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production,
        )
        self._engine = engine

    async def cancel_run(self, run: DirectorMasterRun, *, reason: str) -> int:
        """Cancel unfinished flows of a stopped run; successes stay readable."""
        cancelled = 0
        for instance in await self._reads.list_for_run(run.id):
            if instance.status in INSTANCE_TERMINAL:
                continue
            await self._cancel_instance(instance, terminal_reason=reason or "cancelled")
            cancelled += 1
        return cancelled

    # ----- execution -------------------------------------------------------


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
        for step in await self._reads._steps_of(instance.id):
            if step.status in STEP_TERMINAL:
                continue
            step.status = "cancelled"
            step.wait_reason = None
            step.revision += 1
            step.updated_at = now
            await self._engine._notify_step(step)
        await self._session.flush()
        await self._engine._notify_instance(instance)


    async def apply_dispositions(
        self,
        *,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        dispositions: Mapping[str, str] | None,
    ) -> dict[str, object]:
        """Retain/supersede/cancel every prior non-terminal instance exactly once."""
        instances = await self._reads.list_for_run(run.id)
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
                    or instance.definition_key in RETIRED_FILM_DEFINITIONS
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
            external = all(
                step.domain_receipt in {"source_extraction", "research_analysis"}
                for step in definition.steps
            )
            unknown_tools = sorted(
                {step.tool_name for step in definition.steps if step.domain_receipt is None}
                - controlled
            )
            if unknown_tools:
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
                status="waiting" if external else "pending",
                wait_reason="production_pending" if external else None,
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
                        status="waiting_execution" if external else "pending",
                        wait_reason=f"{step_spec.domain_receipt}_pending" if external else None,
                    )
                )
            await self._session.flush()
            await self._engine._notify_instance(instance)
            created.append(instance)
        return created
