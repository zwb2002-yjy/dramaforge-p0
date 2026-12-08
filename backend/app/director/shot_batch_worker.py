"""Advance a confirmed shot batch from its canonical production receipt."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.director_shot_batch import SHOT_BATCH_SCHEMA, ShotBatchProposalInput
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_facts import ACTIVE_NODE_RUN_STATUSES, SUCCESSFUL_NODE_RUN_STATUSES
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import BusinessFlowService, DomainFlowObservation
from app.director.fixed_file_flows import lock_file_run
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.planned_dispatch import planned_execution_expired, require_planned_execution
from app.director.shot_batch_plan import match_frozen_batch_shot, shot_batch_project_version
from app.production.application.director_shot_batch import compile_director_shot_batch
from app.production.application.commands import ProductionCommands
from app.production.application.facts import ProductionFacts
from app.shared.errors import AppError


async def advance_shot_batch(
    session: AsyncSession, *, actor: User, project: Project, service: BusinessFlowService,
    instance: DirectorBusinessFlowInstance,
) -> DirectorBusinessFlowInstance:
    await session.scalar(
        select(Project).where(Project.id == project.id)
        .with_for_update().execution_options(populate_existing=True)
    )
    run = await lock_file_run(session, instance)
    await session.refresh(instance)
    if (
        run.actor_id != actor.id or run.current_plan_id != instance.plan_id
        or run.status not in {"waiting", "running"} or run.desired_state != "run"
        or instance.status in {"succeeded", "failed", "cancelled"}
    ):
        return instance
    plan = await session.get(DirectorMasterRunPlan, run.current_plan_id)
    if plan is None or plan.schema_version != SHOT_BATCH_SCHEMA:
        return instance
    step, = await service.steps(instance.id)
    attempt = await service.latest_domain_attempt(step)
    if attempt is not None:
        if attempt.node_run_id is None:
            return instance
        fact = await ProductionFacts(session).flow_observation(project.id, attempt.node_run_id)
        if fact is None:
            return instance
        receipt: dict[str, object] = {"node_run_id": str(fact.id), "status": fact.status}
        if any(status == "unknown_submission" for _, status in fact.operations):
            observation = DomainFlowObservation(
                "waiting_execution", detail="unknown_submission", evidence=receipt,
                unresolved_external=True,
            )
        elif fact.status in ACTIVE_NODE_RUN_STATUSES:
            observation = DomainFlowObservation(
                "waiting_execution", detail="production_pending", evidence=receipt,
            )
        elif fact.status in SUCCESSFUL_NODE_RUN_STATUSES and fact.artifact_id is not None:
            observation = DomainFlowObservation(
                "succeeded", evidence=receipt,
                references=[{"kind": "artifact", "id": str(fact.artifact_id)}],
            )
        else:
            observation = DomainFlowObservation(
                "failed", detail=fact.error_code or "SHOT_BATCH_PRODUCTION_FAILED",
                evidence=receipt,
            )
    else:
        scope = PlannedExecution(
            project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
            master_run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
            plan_hash=plan.plan_hash, control_epoch=run.control_epoch,
            project_version=shot_batch_project_version(plan), command_key=f"flow:{step.id}:1",
        )
        try:
            async with session.begin_nested():
                await require_planned_execution(session, scope)
                shot = match_frozen_batch_shot(plan, instance.scope_entity_id)
                if shot is None or step.input_refs != {"shot_id": str(shot.shot_id)}:
                    raise planned_execution_expired()
                selection = ShotBatchProposalInput.model_validate({
                    "stage": shot.command.stage,
                    "shots": [{
                        "shot_id": shot.shot_id,
                        "expected_shot_version": shot.command.expected_shot_version,
                        "requested_binding_id": shot.command.requested_binding_id,
                    }],
                    "max_provider_calls": 1,
                })
                current = await compile_director_shot_batch(
                    session, project=project, actor=actor, selection=selection,
                )
                if current.shots != (shot,):
                    raise planned_execution_expired()
                accepted = await ProductionCommands(session).submit_user_execution(
                    actor=actor, project_id=project.id, shot_id=shot.shot_id,
                    body=shot.command, command_key=scope.command_key, planned_execution=scope,
                )
        except AppError as exc:
            observation = DomainFlowObservation(
                "failed", detail=str(exc.details.get("code") or exc.code),
            )
        else:
            observation = DomainFlowObservation(
                "waiting_execution", detail="production_pending",
                evidence={"node_run_id": str(accepted.node_run_id), "status": accepted.status},
            )
    result = await service.record_domain_observation(
        run=run, instance=instance, step=step, observation=observation,
        observed_control_epoch=run.control_epoch,
    )
    await service.settle_domain_goal(run, result)
    return result
