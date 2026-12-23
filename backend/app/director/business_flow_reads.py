"""Read-side projections of business flow runs, steps and attempts."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.access.models import Project, User
from app.contracts.production_facts import ProductionRunPort
from app.director.business_flow_actions import (
    normalize_dispositions,
    validate_plan_flows,
)
from app.director.business_flow_definitions import (
    _ACTIVE_OPERATIONS,
    _RUN_WAIT_PRIORITY,
    INSTANCE_TERMINAL,
    BusinessFlowDefinitionRegistry,
    content_hash,
    definition_registry,
)
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.shared.errors import ConflictError, NotFoundError


class BusinessFlowReads:
    """Caller owns the transaction; every read re-checks project ownership."""
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._registry = registry or definition_registry()
        self._run_production = run_production

    async def list_for_run(self, run_id: UUID) -> list[DirectorBusinessFlowInstance]:
        require_project_scope(self._session, self._project.id)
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
        require_project_scope(self._session, self._project.id)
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
        require_project_scope(self._session, self._project.id)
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
        attempt: DirectorBusinessFlowStepAttempt | None = await self._session.scalar(
            query.with_for_update() if lock else query,
        )
        return attempt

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
            edge["before"] for edge in cast(list[dict[str, str]], plan.plan_data["dependencies"])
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
        if self._run_production is None:
            return False
        return await self._run_production.first_send_never_started(
            self._project.id, node_run_id,
        )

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
        unresolved_external_count: int, stale_flow_keys: set[str] | None = None,
    ) -> tuple[str, str | None]:
        """Read the active plan's runnable steps and the original execution receipts."""
        from app.director.complete_film_plan import COMPLETE_FILM_DEFINITIONS

        instances = await self._effective_instances(run=run, plan=plan)
        live = [instance for instance in instances if instance.status not in INSTANCE_TERMINAL]
        waiting = {"unknown_submission"} if unresolved_external_count else set()
        stale_instances = {
            instance.id for instance in live if instance.flow_key in (stale_flow_keys or ())
        }
        if stale_instances:
            waiting.add("input_stale")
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
        active = any(
            step.instance_id not in stale_instances and step.status in {"ready", "running"}
            for step in steps
        )
        if nodes:
            if self._run_production is None:
                raise ConflictError(
                    "当前生产回执无法读取", details={"code": "PRODUCTION_FACTS_UNAVAILABLE"},
                )
            for fact in await self._run_production.activity(self._project.id, tuple(nodes)):
                node_id, status = fact.node_run_id, fact.status
                error, operation = fact.error_code, fact.operation_status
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
        dependencies = cast(list[dict[str, str]], plan.plan_data["dependencies"])
        for instance in live:
            if (
                not active and instance.definition_key in COMPLETE_FILM_DEFINITIONS
                and instance.status != "paused"
                and instance.id not in blocked_instances
                and instance.id not in stale_instances
                and all(edge["before"] in succeeded for edge in dependencies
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
        if code == "PROVIDER_MEDIA_DOWNLOAD_FAILED":
            return "media_download_failed"
        if code in {
            "COMPLETE_FILM_INPUT_CHANGED", "COMPLETE_FILM_PLAN_STALE",
            "PLANNED_EXECUTION_STALE", "PLANNED_FORMAL_SELECTION_STALE",
            "PLANNED_TIMELINE_STALE", "SHOT_VERSION_MISMATCH",
        }:
            return "input_stale"
        return fallback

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
