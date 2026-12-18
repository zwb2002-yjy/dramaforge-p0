"""Business flow service: plan execution over immutable flow definitions.

Definitions and the registry live in business_flow_definitions, domain
observation and plan-flow contracts in business_flow_actions, read projections
in business_flow_reads, instance creation and disposal in
business_flow_instances, and step execution in business_flow_engine. This
module remains the public surface importers depend on.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.production_facts import ProductionRunPort
from app.director.business_flow_actions import (
    DomainFlowObservation,
    FlowActionError,
    FlowActionExecutor,
    FlowDomainObserver,
    PlanFlowSpec,
    normalize_dispositions,
    project_flow,
    validate_plan_flows,
)
from app.director.business_flow_definitions import (
    COMPLETION_RULE_IDS,
    DEFAULT_DEFINITIONS,
    DOMAIN_RECEIPTS,
    PROJECT_ASSET_AUDIT_V1,
    RESEARCH_IMPORT_V1,
    SCENE_PROMPT_REVIEW_V1,
    SHOT_BATCH_PRODUCTION_V1,
    SHOT_MODEL_CONTRACT_REVIEW_V1,
    SHOT_PROMPT_REVIEW_V1,
    SOURCE_EXTRACT_V1,
    BusinessFlowDefinition,
    BusinessFlowDefinitionRegistry,
    FlowStepSpec,
    content_hash,
    definition_registry,
    with_step,
)
from app.director.business_flow_engine import BusinessFlowEngine
from app.director.business_flow_instances import BusinessFlowInstances
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flow_reads import BusinessFlowReads
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan

__all__ = [
    "BusinessFlowDefinition",
    "BusinessFlowDefinitionRegistry",
    "BusinessFlowService",
    "COMPLETION_RULE_IDS",
    "DEFAULT_DEFINITIONS",
    "DOMAIN_RECEIPTS",
    "DomainFlowObservation",
    "FlowActionError",
    "FlowActionExecutor",
    "FlowDomainObserver",
    "FlowStepSpec",
    "PlanFlowSpec",
    "PROJECT_ASSET_AUDIT_V1",
    "RESEARCH_IMPORT_V1",
    "SCENE_PROMPT_REVIEW_V1",
    "SHOT_BATCH_PRODUCTION_V1",
    "SHOT_MODEL_CONTRACT_REVIEW_V1",
    "SHOT_PROMPT_REVIEW_V1",
    "SOURCE_EXTRACT_V1",
    "content_hash",
    "definition_registry",
    "normalize_dispositions",
    "project_flow",
    "validate_plan_flows",
    "with_step",
]


class BusinessFlowService:
    """Use cases share the caller-owned transaction and project scope."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
    ) -> None:
        self._reads = BusinessFlowReads(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production,
        )
        self._engine = BusinessFlowEngine(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production, reads=self._reads,
        )
        self._instances = BusinessFlowInstances(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production, reads=self._reads, engine=self._engine,
        )

    # ----- reads -----------------------------------------------------------

    async def list_for_run(
        self, run_id: UUID,
    ) -> list[DirectorBusinessFlowInstance]:
        return await self._reads.list_for_run(run_id)

    async def get(self, instance_id: UUID) -> DirectorBusinessFlowInstance:
        return await self._reads.get(instance_id)

    async def steps(self, instance_id: UUID) -> list[DirectorBusinessFlowStep]:
        return await self._reads.steps(instance_id)

    async def attempts(self, step_id: UUID) -> list[DirectorBusinessFlowStepAttempt]:
        return await self._reads.attempts(step_id)

    async def ready_steps(
        self, instance: DirectorBusinessFlowInstance,
    ) -> list[DirectorBusinessFlowStep]:
        return await self._reads.ready_steps(instance)

    async def complete_film_receipts(
        self, instance_id: UUID,
    ) -> dict[str, dict[str, object]]:
        return await self._reads.complete_film_receipts(instance_id)

    async def latest_domain_attempt(
        self, step: DirectorBusinessFlowStep, *, lock: bool = True,
    ) -> DirectorBusinessFlowStepAttempt | None:
        return await self._reads.latest_domain_attempt(step, lock=lock)

    async def complete_film_steps(
        self, plan: DirectorMasterRunPlan, *, instance_id: UUID | None = None,
    ) -> list[tuple[
        DirectorBusinessFlowInstance,
        DirectorBusinessFlowStep,
        DirectorBusinessFlowStepAttempt | None,
    ]]:
        return await self._reads.complete_film_steps(plan, instance_id=instance_id)

    async def complete_film_predecessors(
        self, plan: DirectorMasterRunPlan, instance: DirectorBusinessFlowInstance,
    ) -> dict[str, dict[str, dict[str, object]]] | None:
        return await self._reads.complete_film_predecessors(plan, instance)

    async def generation_did_not_start(self, node_run_id: UUID) -> bool:
        return await self._reads.generation_did_not_start(node_run_id)

    async def effective_flow(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan, flow_key: str,
    ) -> DirectorBusinessFlowInstance | None:
        return await self._reads.effective_flow(run, plan, flow_key)

    async def _effective_instances(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> list[DirectorBusinessFlowInstance]:
        return await self._reads._effective_instances(run=run, plan=plan)

    async def run_activity(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
        unresolved_external_count: int, stale_flow_keys: set[str] | None = None,
    ) -> tuple[str, str | None]:
        return await self._reads.run_activity(
            run=run, plan=plan, unresolved_external_count=unresolved_external_count,
            stale_flow_keys=stale_flow_keys,
        )

    async def progress(self, run_id: UUID) -> dict[str, int]:
        return await self._reads.progress(run_id)

    async def completion(
        self, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> dict[str, object]:
        return await self._reads.completion(run=run, plan=plan)

    # ----- instance lifecycle ---------------------------------------------

    async def create_from_plan(
        self,
        *,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        created_by_turn_id: UUID | None = None,
        skip_flow_keys: Collection[str] = (),
    ) -> list[DirectorBusinessFlowInstance]:
        return await self._instances.create_from_plan(
            run=run, plan=plan, created_by_turn_id=created_by_turn_id,
            skip_flow_keys=skip_flow_keys,
        )

    async def apply_dispositions(
        self,
        *,
        run: DirectorMasterRun,
        plan: DirectorMasterRunPlan,
        dispositions: Mapping[str, str] | None,
    ) -> dict[str, object]:
        return await self._instances.apply_dispositions(
            run=run, plan=plan, dispositions=dispositions,
        )

    async def cancel_run(self, run: DirectorMasterRun, *, reason: str) -> int:
        return await self._instances.cancel_run(run, reason=reason)

    # ----- execution -------------------------------------------------------

    async def retry_complete_film(
        self, *, run: DirectorMasterRun, instance_id: UUID, step_key: str,
    ) -> DirectorBusinessFlowStep:
        return await self._engine.retry_complete_film(
            run=run, instance_id=instance_id, step_key=step_key,
        )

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
        return await self._engine.record_domain_observation(
            run=run, instance=instance, step=step, observation=observation,
            observed_control_epoch=observed_control_epoch, attempt_no=attempt_no,
        )

    async def advance(
        self,
        instance: DirectorBusinessFlowInstance,
        *,
        executor: FlowActionExecutor,
        max_parallel: int = 2,
        domain: tuple[DirectorMasterRun, FlowDomainObserver] | None = None,
    ) -> DirectorBusinessFlowInstance:
        return await self._engine.advance(
            instance, executor=executor, max_parallel=max_parallel, domain=domain,
        )

    async def settle_domain_goal(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
    ) -> None:
        return await self._engine.settle_domain_goal(run, instance)
