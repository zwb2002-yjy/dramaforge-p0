"""Bind explicit production decisions to their original active goal and receipt."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion
from app.contracts.delivery_verification import (
    DeliveryPlanRef,
    ProjectDeliveryGoal,
    WorkReferenceReader,
)
from app.contracts.domain_events import BusinessStepChanged
from app.contracts.production_commands import ExecutionReceipt
from app.contracts.production_facts import (
    AssetFlowGrantWriter,
    FlowExecutionReader,
    FlowProductionGrant,
)
from app.director.business_flow_models import (
    FLOW_ACTIVE_ATTEMPT_STATUSES,
    FLOW_TERMINAL_STATUSES,
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import BusinessFlowService, content_hash
from app.director.creative_goal_flows import ASSET_KEY, reconcile_asset_flow_result
from app.director.goal_limits import (
    configured_limit,
    require_production_capacity,
    reserved_production_calls,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_notices import append_master_run_notice
from app.director.work_delivery_flows import (
    WORK_DELIVERY_KEYS,
    StoryScope,
    read_story_scope,
    story_delivery_targets,
    story_reference_basis,
)
from app.shared.errors import ConflictError, NotFoundError

_STORY_SCOPE = TypeAdapter(StoryScope)


@dataclass(frozen=True)
class ProductionGoalChoice:
    plan: DeliveryPlanRef
    title: str


async def _eligible_asset(
    session: AsyncSession,
    *,
    run: DirectorMasterRun,
    actor: User,
    project: Project,
    asset_id: UUID,
) -> DirectorBusinessFlowInstance | None:
    if (
        run.desired_state != "run" or run.status not in {"running", "waiting"}
        or run.current_plan_id is None or run.actor_id != actor.id
    ):
        return None
    plan = await session.get(DirectorMasterRunPlan, run.current_plan_id)
    if plan is None or configured_limit(plan, "max_provider_calls") == 0:
        return None
    flows = BusinessFlowService(session, project=project, actor=actor)
    instance = await flows.effective_flow(run, plan, ASSET_KEY)
    if (
        instance is None or instance.plan_id != plan.id
        or instance.status in FLOW_TERMINAL_STATUSES
        or instance.input_data.get("asset_id") != str(asset_id)
        or instance.input_data.get("needs_new_media") is not True
    ):
        return None
    raw_version_id = instance.input_data.get("asset_version_id")
    if not isinstance(raw_version_id, str):
        return None
    saved = await session.get(AssetVersion, UUID(raw_version_id), populate_existing=True)
    asset = await session.get(Asset, asset_id, populate_existing=True)
    if (
        saved is None or asset is None or asset.project_id != project.id
        or saved.project_id != project.id or saved.asset_id != asset.id
        or asset.status == "recycled"
        or (
            saved.status != "candidate"
            and not (saved.status == "formal" and asset.current_version_id == saved.id)
        )
    ):
        return None
    ready = await flows.steps(instance.id)
    return instance if any(
        item.step_key == "asset_setting" and item.status == "succeeded" for item in ready
    ) else None


async def _eligible_work(
    session: AsyncSession,
    *,
    run: DirectorMasterRun,
    actor: User,
    project: Project,
    shot_id: UUID,
    read_references: WorkReferenceReader,
) -> tuple[DirectorMasterRunPlan, DirectorBusinessFlowInstance, dict[str, str]] | None:
    if (
        run.actor_id != actor.id or run.desired_state != "run"
        or run.status not in {"waiting", "running"} or run.current_plan_id is None
    ):
        return None
    plan = await session.get(DirectorMasterRunPlan, run.current_plan_id)
    if (
        plan is None or plan.master_run_id != run.id or plan.project_id != project.id
        or configured_limit(plan, "max_provider_calls") == 0
    ):
        return None
    completion = plan.plan_data.get("completion")
    if not isinstance(completion, list) or len(completion) != 1:
        return None
    try:
        goal = ProjectDeliveryGoal.model_validate(completion[0])
    except ValidationError:
        return None
    if goal.work_type != project.work_type:
        return None
    flows = BusinessFlowService(session, project=project, actor=actor)
    instance = await flows.effective_flow(run, plan, WORK_DELIVERY_KEYS[goal.work_type])
    if (
        instance is None or instance.plan_id != plan.id
        or instance.status in FLOW_TERMINAL_STATUSES
    ):
        return None
    steps = {step.step_key: step for step in await flows.steps(instance.id)}
    adopted = steps.get("adopt_story")
    if adopted is None or adopted.status != "succeeded" or len(adopted.result_refs) != 1:
        return None
    recorded = adopted.result_refs[0]
    if not isinstance(recorded, dict):
        return None
    try:
        frozen = _STORY_SCOPE.validate_python(recorded.get("story_scope"))
    except ValidationError:
        return None
    if not any(shot_id in episode.shot_ids for episode in frozen):
        return None
    story = await read_story_scope(
        session, project_id=project.id, goal=goal,
        arrangement_targets=story_delivery_targets(frozen),
    )
    if story != frozen:
        return None
    references = await story_reference_basis(frozen, project.id, read_references)
    production = steps.get("produce_shots")
    if production is not None:
        for attempt in await flows.attempts(production.id):
            saved = (attempt.receipt_ref or {}).get("reference_scope")
            if saved is not None and saved != references:
                return None
    return plan, instance, references


async def current_shot_production_goals(
    session: AsyncSession, *, project: Project, actor: User, shot_id: UUID,
    read_references: WorkReferenceReader,
) -> list[ProductionGoalChoice]:
    runs = await session.scalars(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.project_id == project.id,
            DirectorMasterRun.actor_id == actor.id,
            DirectorMasterRun.desired_state == "run",
            DirectorMasterRun.status.in_(("waiting", "running")),
        )
        .order_by(DirectorMasterRun.updated_at.desc(), DirectorMasterRun.id)
        .limit(50)
    )
    result = []
    for run in runs:
        facts = await _eligible_work(
            session, run=run, actor=actor, project=project, shot_id=shot_id,
            read_references=read_references,
        )
        if facts is not None:
            plan, _instance, _references = facts
            used = await reserved_production_calls(session, project_id=project.id, run_id=run.id)
            if used >= configured_limit(plan, "max_provider_calls"):
                continue
            result.append(ProductionGoalChoice(
                plan=DeliveryPlanRef(
                    master_run_id=run.id, plan_id=plan.id, control_epoch=run.control_epoch,
                ),
                title=run.goal,
            ))
    return result


async def current_asset_production_goals(
    session: AsyncSession, *, project: Project, actor: User, asset_id: UUID,
) -> list[ProductionGoalChoice]:
    runs = await session.scalars(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.project_id == project.id,
            DirectorMasterRun.actor_id == actor.id,
            DirectorMasterRun.desired_state == "run",
            DirectorMasterRun.status.in_(("waiting", "running")),
        )
        .order_by(DirectorMasterRun.updated_at.desc(), DirectorMasterRun.id)
        .limit(50)
    )
    result = []
    for run in runs:
        instance = await _eligible_asset(
            session, run=run, actor=actor, project=project, asset_id=asset_id,
        )
        if instance is not None:
            plan = await session.get(DirectorMasterRunPlan, instance.plan_id)
            used = await reserved_production_calls(session, project_id=project.id, run_id=run.id)
            if plan is None or used >= configured_limit(plan, "max_provider_calls"):
                continue
            result.append(ProductionGoalChoice(
                plan=DeliveryPlanRef(
                    master_run_id=run.id, plan_id=instance.plan_id,
                    control_epoch=run.control_epoch,
                ),
                title=run.goal,
            ))
    return result


async def _lock_run(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, run_id: UUID,
) -> DirectorMasterRun:
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    run = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.actor_id == actor_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise NotFoundError("目标不存在")
    return run


async def bind_shot_flow_authorization(
    session: AsyncSession, *, project: Project, actor: User, delivery_plan: DeliveryPlanRef,
    shot_id: UUID, stage: str, grant: FlowProductionGrant, read_references: WorkReferenceReader,
) -> DirectorBusinessFlowStepAttempt:
    run = await _lock_run(
        session, project_id=project.id, actor_id=actor.id, run_id=delivery_plan.master_run_id,
    )
    if (
        grant.project_id != project.id or grant.actor_id != actor.id
        or grant.shot_id != shot_id or grant.body.get("stage") != stage
    ):
        raise ConflictError("授权不属于当前镜头和阶段")
    existing = await session.scalar(
        select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.project_id == project.id,
            DirectorBusinessFlowStepAttempt.command_key == grant.command_key,
        ),
    )
    if existing is not None:
        if (
            existing.supervisor_run_id != run.id or existing.plan_id != delivery_plan.plan_id
            or existing.control_epoch != delivery_plan.control_epoch
            or existing.authorization_ref != grant.id or existing.payload_hash != grant.request_hash
        ):
            raise ConflictError("已确认的操作属于其他计划")
        return existing
    if (
        run.current_plan_id != delivery_plan.plan_id
        or run.control_epoch != delivery_plan.control_epoch
    ):
        raise ConflictError("目标计划已变化，请重新预览", details={"code": "FLOW_SCOPE_STALE"})
    facts = await _eligible_work(
        session, run=run, actor=actor, project=project, shot_id=shot_id,
        read_references=read_references,
    )
    if facts is None:
        raise ConflictError("当前目标不接受此镜头的生产", details={"code": "FLOW_SCOPE_STALE"})
    plan, instance, references = facts
    step_key = f"shot:{shot_id}:{stage}"
    step = await session.scalar(
        select(DirectorBusinessFlowStep).where(
            DirectorBusinessFlowStep.instance_id == instance.id,
            DirectorBusinessFlowStep.step_key == step_key,
        ).with_for_update()
    )
    if step is None:
        step = DirectorBusinessFlowStep(
            project_id=project.id, instance_id=instance.id, supervisor_run_id=run.id,
            plan_id=instance.plan_id, plan_revision=instance.plan_revision,
            step_key=step_key, scope_type="shot", scope_entity_id=shot_id, required=False,
            input_refs={"stage": stage}, dependencies=["adopt_story"],
            completion_spec={"rule_id": "confirmed_shot_execution"},
            status="waiting_execution", wait_reason="production_admission_pending",
        )
        session.add(step)
        await session.flush()
    previous = await session.scalar(
        select(DirectorBusinessFlowStepAttempt)
        .where(DirectorBusinessFlowStepAttempt.step_id == step.id)
        .order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc()).limit(1)
        .with_for_update()
    )
    if previous is not None and (
        previous.status in FLOW_ACTIVE_ATTEMPT_STATUSES or previous.unresolved_external
    ):
        stale_admission = (
            previous.control_epoch != run.control_epoch and previous.node_run_id is None
            and not previous.unresolved_external
        )
        if not stale_admission:
            raise ConflictError(
                "此镜头已有待核对的生产操作", details={"code": "FLOW_PRODUCTION_OCCUPIED"},
            )
        previous.status = "failed"
        previous.error_code = "FLOW_SCOPE_STALE"
        previous.revision += 1
        previous.updated_at = datetime.now(UTC)
        await session.flush()
    await require_production_capacity(session, run=run, plan=plan, additional=1)
    inputs = {
        "plan_hash": plan.plan_hash,
        "reference_scope": references,
        "execution": grant.body,
        "authorization_id": str(grant.id),
        "max_provider_calls": 1,
    }
    attempt = DirectorBusinessFlowStepAttempt(
        project_id=project.id, step_id=step.id, instance_id=instance.id, supervisor_run_id=run.id,
        plan_id=step.plan_id, plan_revision=step.plan_revision, scope_type="shot",
        scope_entity_id=shot_id, attempt_no=1 if previous is None else previous.attempt_no + 1,
        control_epoch=run.control_epoch, input_hash=content_hash(inputs),
        payload_hash=grant.request_hash, input_snapshot=inputs, action_kind="production",
        action_key=stage, command_key=grant.command_key, authorization_ref=grant.id,
        status="waiting_execution",
    )
    session.add(attempt)
    await _set_step(session, step, actor.id, "waiting_execution", "production_admission_pending")
    return attempt


async def bind_asset_flow_authorization(
    session: AsyncSession, *, project: Project, actor: User, delivery_plan: DeliveryPlanRef,
    asset_id: UUID, stage: str, execution: dict[str, object], command_key: str,
    write_grant: AssetFlowGrantWriter,
) -> DirectorBusinessFlowStepAttempt:
    run = await _lock_run(
        session, project_id=project.id, actor_id=actor.id, run_id=delivery_plan.master_run_id,
    )
    payload_hash = content_hash(execution)
    existing = await session.scalar(
        select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.project_id == project.id,
            DirectorBusinessFlowStepAttempt.command_key == command_key,
        ),
    )
    if existing is not None:
        if (
            existing.supervisor_run_id != run.id or existing.plan_id != delivery_plan.plan_id
            or existing.control_epoch != delivery_plan.control_epoch
            or existing.payload_hash != payload_hash
            or existing.input_snapshot.get("asset_id") != str(asset_id)
            or existing.action_key != stage
        ):
            raise ConflictError("此制作决定已绑定其他目标范围")
        return existing
    if (
        run.current_plan_id != delivery_plan.plan_id
        or run.control_epoch != delivery_plan.control_epoch
    ):
        raise ConflictError("目标计划已变化，请重新预览", details={"code": "FLOW_SCOPE_STALE"})
    instance = await _eligible_asset(
        session, run=run, actor=actor, project=project, asset_id=asset_id,
    )
    asset = await session.get(Asset, asset_id, with_for_update=True, populate_existing=True)
    if (
        instance is None or asset is None or asset.project_id != project.id
        or asset.status == "recycled" or asset.version != execution.get("expected_asset_version")
    ):
        raise ConflictError("素材计划或设定已变化", details={"code": "FLOW_SCOPE_STALE"})
    step_key = f"asset:{asset_id}:{stage}"
    step = await session.scalar(
        select(DirectorBusinessFlowStep).where(
            DirectorBusinessFlowStep.instance_id == instance.id,
            DirectorBusinessFlowStep.step_key == step_key,
        ).with_for_update()
    )
    if step is None:
        step = DirectorBusinessFlowStep(
            project_id=project.id, instance_id=instance.id, supervisor_run_id=run.id,
            plan_id=instance.plan_id, plan_revision=instance.plan_revision,
            step_key=step_key, scope_type="project", scope_entity_id=project.id, required=False,
            input_refs={"asset_id": str(asset_id), "stage": stage}, dependencies=["asset_setting"],
            completion_spec={"rule_id": "confirmed_asset_execution"},
            status="waiting_execution", wait_reason="production_admission_pending",
        )
        session.add(step)
        await session.flush()
    previous = await session.scalar(
        select(DirectorBusinessFlowStepAttempt)
        .where(DirectorBusinessFlowStepAttempt.step_id == step.id)
        .order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc()).limit(1)
        .with_for_update()
    )
    if previous is not None and (
        previous.status in FLOW_ACTIVE_ATTEMPT_STATUSES or previous.unresolved_external
    ):
        raise ConflictError(
            "素材已有待核对的制作任务", details={"code": "FLOW_PRODUCTION_OCCUPIED"},
        )
    plan = await session.get(DirectorMasterRunPlan, instance.plan_id)
    if plan is None:
        raise ConflictError("目标计划不可用")
    maximum_raw = execution.get("max_provider_operations")
    maximum = maximum_raw if isinstance(maximum_raw, int) else 1
    await require_production_capacity(session, run=run, plan=plan, additional=maximum)
    grant = await write_grant()
    if (
        grant.project_id != project.id or grant.actor_id != actor.id or grant.asset_id != asset_id
        or grant.command_key != command_key or grant.request_hash != payload_hash
    ):
        raise ConflictError("素材制作授权与该流程不一致")
    inputs = {
        "asset_id": str(asset_id), "execution": execution,
        "authorization_id": str(grant.id), "max_provider_calls": maximum,
    }
    attempt = DirectorBusinessFlowStepAttempt(
        project_id=project.id, step_id=step.id, instance_id=instance.id,
        supervisor_run_id=run.id, plan_id=step.plan_id, plan_revision=step.plan_revision,
        scope_type="project", scope_entity_id=project.id,
        attempt_no=1 if previous is None else previous.attempt_no + 1,
        control_epoch=run.control_epoch, input_hash=content_hash(inputs), payload_hash=payload_hash,
        input_snapshot=inputs, action_kind="production", action_key=stage,
        command_key=command_key, authorization_ref=grant.id, status="waiting_execution",
    )
    session.add(attempt)
    await _set_step(session, step, actor.id, "waiting_execution", "production_admission_pending")
    return attempt


async def lock_production_flow(
    session: AsyncSession, *, project: Project, actor: User, attempt_id: UUID,
    grant: FlowProductionGrant, command_key: str, read_references: WorkReferenceReader,
) -> DirectorBusinessFlowStepAttempt:
    attempt = await session.get(DirectorBusinessFlowStepAttempt, attempt_id)
    if attempt is None or attempt.project_id != project.id:
        raise NotFoundError("制作流程尝试不存在")
    run = await _lock_run(
        session, project_id=project.id, actor_id=actor.id, run_id=attempt.supervisor_run_id,
    )
    await session.refresh(attempt, with_for_update=True)
    if (
        grant.project_id != project.id or grant.actor_id != actor.id
        or attempt.authorization_ref != grant.id or grant.command_key != command_key
        or attempt.command_key != command_key or attempt.payload_hash != grant.request_hash
        or attempt.scope_entity_id != grant.shot_id
        or attempt.action_key != grant.body.get("stage")
        or attempt.input_snapshot.get("execution") != grant.body
    ):
        raise ConflictError("制作授权与原尝试不一致")
    if grant.status == "accepted" and attempt.node_run_id == grant.node_run_id:
        return attempt
    if (
        attempt.control_epoch != run.control_epoch or attempt.plan_id != run.current_plan_id
        or attempt.unresolved_external
        or attempt.status not in {"waiting_execution", "running"}
    ):
        raise ConflictError("计划或生产授权已变化", details={"code": "FLOW_SCOPE_STALE"})
    facts = await _eligible_work(
        session, run=run, actor=actor, project=project, shot_id=attempt.scope_entity_id,
        read_references=read_references,
    )
    if facts is None or (
        facts[0].plan_hash != attempt.input_snapshot.get("plan_hash")
        or facts[1].id != attempt.instance_id
        or facts[2] != attempt.input_snapshot.get("reference_scope")
    ):
        raise ConflictError("已采用的镜头范围已变化", details={"code": "FLOW_SCOPE_STALE"})
    await require_production_capacity(session, run=run, plan=facts[0], additional=0)
    return attempt


async def record_production_receipt(
    session: AsyncSession, *, attempt: DirectorBusinessFlowStepAttempt, receipt: ExecutionReceipt,
    grant: FlowProductionGrant, read_execution: FlowExecutionReader,
) -> None:
    if attempt.authorization_ref is None:
        raise ConflictError("制作流程没有原授权")
    if (
        grant.id != attempt.authorization_ref or grant.project_id != attempt.project_id
        or grant.node_run_id != receipt.node_run_id or grant.status != "accepted"
        or grant.body.get("plan_fingerprint") != receipt.plan_fingerprint
        or attempt.node_run_id not in (None, receipt.node_run_id)
    ):
        raise ConflictError("生产受理回执与流程尝试不一致")
    if attempt.node_run_id is None:
        attempt.node_run_id = receipt.node_run_id
        evidence = receipt.model_dump(mode="json")
        observation = await read_execution(attempt.project_id, receipt.node_run_id)
        if observation is not None and observation.segment_ids:
            evidence["segments"] = {str(item): True for item in observation.segment_ids}
        attempt.receipt_ref = evidence
        attempt.revision += 1
        attempt.updated_at = datetime.now(UTC)
    await observe_production_flow(
        session, project_id=attempt.project_id, node_run_id=receipt.node_run_id,
        actor_id=grant.actor_id, read_execution=read_execution,
    )


async def _set_step(
    session: AsyncSession, step: DirectorBusinessFlowStep, actor_id: UUID, status: str,
    reason: str | None, refs: list[object] | None = None,
) -> None:
    if refs is not None:
        step.result_refs = refs
    step.status, step.wait_reason = status, reason
    step.revision += 1
    step.updated_at = datetime.now(UTC)
    await session.flush()
    await append_master_run_notice(
        session, project_id=step.project_id, actor_id=actor_id,
        notice=BusinessStepChanged(
            instance_id=step.instance_id,
            step_id=step.id, revision=step.revision, status=step.status,
        ),
    )


async def observe_production_flow(
    session: AsyncSession, *, project_id: UUID, node_run_id: UUID, actor_id: UUID,
    read_execution: FlowExecutionReader,
) -> None:
    attempts = list(await session.scalars(
        select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.project_id == project_id,
            or_(
                DirectorBusinessFlowStepAttempt.node_run_id == node_run_id,
                DirectorBusinessFlowStepAttempt.receipt_ref["segments"][str(node_run_id)]
                .as_boolean().is_(True),
            ),
        )
    ))
    if not attempts:
        return
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    for attempt in attempts:
        if attempt.node_run_id is None:
            continue
        node = await read_execution(project_id, attempt.node_run_id)
        if node is None:
            continue
        refs: list[object] = [{"kind": "node_run", "id": str(node.id)}]
        complete = (
            node.status in {"completed", "cached", "completed_after_cancel"}
            and node.artifact_id is not None
        )
        if complete:
            refs.append({"kind": "artifact", "id": str(node.artifact_id)})
        run = await _lock_run(
            session, project_id=project_id, actor_id=actor_id,
            run_id=attempt.supervisor_run_id,
        )
        await session.refresh(attempt, with_for_update=True)
        step = await session.get(DirectorBusinessFlowStep, attempt.step_id)
        if step is None:
            continue
        unknown = node.status == "unknown_submission" or any(
            status == "unknown_submission" for _, status in node.operations
        )
        failed = node.status in {"failed", "cancelled"}
        status = (
            "unknown_submission" if unknown else "succeeded" if complete
            else "failed" if failed else "waiting_execution"
        )
        evidence = dict(attempt.receipt_ref or {})
        evidence["execution_observation"] = {
            "status": node.status,
            "operations": [
                {"id": str(identity), "status": state} for identity, state in node.operations
            ],
            "artifact_id": str(node.artifact_id) if node.artifact_id is not None else None,
        }
        if attempt.action_key == "complete_film.generate_media":
            # Acceptance and technical adoption are separate steps. Record the
            # original execution even for a paused/superseded plan without
            # reopening the already accepted command or overwriting its receipt.
            if attempt.receipt_ref != evidence or attempt.unresolved_external != unknown:
                attempt.receipt_ref = evidence
                attempt.unresolved_external = unknown
                attempt.revision += 1
                attempt.updated_at = datetime.now(UTC)
            continue
        if (
            attempt.status != status or attempt.receipt_ref != evidence
            or attempt.result_refs != refs or attempt.unresolved_external != unknown
        ):
            attempt.status = status
            attempt.receipt_ref = evidence
            attempt.result_refs = refs
            attempt.error_code = node.error_code if failed else None
            attempt.unresolved_external = unknown
            attempt.revision += 1
            attempt.updated_at = datetime.now(UTC)
        latest = await session.scalar(
            select(DirectorBusinessFlowStepAttempt.id)
            .where(DirectorBusinessFlowStepAttempt.step_id == step.id)
            .order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc()).limit(1)
        )
        if (
            run.desired_state == "run" and run.current_plan_id == attempt.plan_id
            and latest == attempt.id
        ):
            step_status = "waiting_execution" if unknown else status
            reason = "unknown_submission" if unknown else (
                "production_pending" if step_status == "waiting_execution" else None
            )
            if step.status != step_status or step.wait_reason != reason or step.result_refs != refs:
                await _set_step(session, step, actor_id, step_status, reason, refs)
        if attempt.scope_type == "project":
            await reconcile_asset_flow_result(
                session, project_id=project_id, actor_id=actor_id, instance_id=attempt.instance_id,
            )


async def observe_resumed_production(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, run_id: UUID,
    read_execution: FlowExecutionReader,
) -> None:
    node_ids = await session.scalars(
        select(DirectorBusinessFlowStepAttempt.node_run_id)
        .where(
            DirectorBusinessFlowStepAttempt.project_id == project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == run_id,
            DirectorBusinessFlowStepAttempt.node_run_id.is_not(None),
        ).distinct()
    )
    for node_id in node_ids:
        if node_id is not None:
            await observe_production_flow(
                session, project_id=project_id, node_run_id=node_id, actor_id=actor_id,
                read_execution=read_execution,
            )
