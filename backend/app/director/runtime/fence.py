"""Current project and goal eligibility for new v2 workflow actions."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.contracts.director_runtime import RuntimeScope
from app.director.business_flow_models import (
    FLOW_TERMINAL_STATUSES,
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import BusinessFlowService
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.runtime.control import database_time
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES
from app.shared.errors import ConflictError, NotFoundError


def _expired(deadline: datetime | None, now: datetime) -> bool:
    return deadline is not None and (
        deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=UTC)
    ) <= now


async def _effective_attempt(
    session: AsyncSession, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    project: Project, actor: User, attempt_id: UUID, observing_production: bool,
) -> DirectorBusinessFlowStepAttempt | None:
    identity = (await session.execute(select(
        DirectorBusinessFlowStepAttempt.instance_id, DirectorBusinessFlowStepAttempt.step_id,
    ).where(
        DirectorBusinessFlowStepAttempt.id == attempt_id,
        DirectorBusinessFlowStepAttempt.project_id == project.id,
        DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
    ))).one_or_none()
    if identity is None:
        return None
    instance = await session.get(DirectorBusinessFlowInstance, identity.instance_id,
                                 with_for_update=True, populate_existing=True)
    step = await session.get(DirectorBusinessFlowStep, identity.step_id,
                             with_for_update=True, populate_existing=True)
    attempt = await session.get(DirectorBusinessFlowStepAttempt, attempt_id,
                                with_for_update=True, populate_existing=True)
    if (
        instance is None or step is None or attempt is None
        or instance.status == "paused"
        or attempt.control_epoch != run.control_epoch
    ):
        return None
    observes_receipt = (
        observing_production and attempt.action_kind == "production"
        and attempt.authorization_ref is not None and attempt.node_run_id is not None
    )
    if not observes_receipt and (
        instance.status in FLOW_TERMINAL_STATUSES
        or step.status in {"succeeded", "failed", "skipped", "cancelled", "superseded"}
        or attempt.status not in {"pending", "running", "waiting_user", "waiting_execution"}
    ):
        return None
    service = BusinessFlowService(session, actor=actor, project=project)
    effective = await service._effective_instances(run=run, plan=plan)
    return attempt if any(flow.id == instance.id for flow in effective) else None


async def lock_workflow_scope(
    session: AsyncSession, scope: RuntimeScope, *, turn_id: UUID, execution_id: UUID,
    observing_production: bool = False,
) -> DirectorTurn:
    project_owner = (await session.execute(select(Project, User)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(
            Project.id == scope.project_id, Project.deleted_at.is_(None),
            Workspace.id == scope.workspace_id, User.id == scope.actor_id, User.is_active,
        ).with_for_update(of=Project))).one_or_none()
    if project_owner is None:
        raise NotFoundError("Director runtime project not found")
    project, actor = project_owner
    run_and_plan = (await session.execute(
        select(
            DirectorMasterRun, DirectorMasterRunPlan, DirectorTurn.business_flow_step_attempt_id,
        )
        .join(DirectorTurn, DirectorTurn.master_run_id == DirectorMasterRun.id)
        .outerjoin(
            DirectorMasterRunPlan, DirectorMasterRunPlan.id == DirectorMasterRun.current_plan_id,
        )
        .where(DirectorTurn.id == turn_id, DirectorMasterRun.project_id == scope.project_id)
        .with_for_update(of=DirectorMasterRun)
    )).one_or_none()
    attempt = None
    if run_and_plan is not None:
        run, plan, attempt_id = run_and_plan
        if plan is not None and attempt_id is not None:
            attempt = await _effective_attempt(
                session, run=run, plan=plan, project=project, actor=actor, attempt_id=attempt_id,
                observing_production=observing_production,
            )
    turn = await session.scalar(select(DirectorTurn).where(
        DirectorTurn.id == turn_id, DirectorTurn.project_id == scope.project_id,
        DirectorTurn.actor_id == scope.actor_id, DirectorTurn.workspace_id == scope.workspace_id,
        DirectorTurn.runtime_execution_id == execution_id, DirectorTurn.turn_kind == "workflow",
    ).with_for_update().execution_options(populate_existing=True))
    if turn is None:
        raise NotFoundError("Director runtime turn not found")
    if turn.status in TERMINAL_TURN_STATUSES:
        raise ConflictError(
            "Director runtime turn has stopped", details={"code": "DIRECTOR_RUNTIME_STOPPED"},
        )
    now = await database_time(session)
    if _expired(turn.deadline, now):
        raise ConflictError(
            "Director turn deadline elapsed",
            details={"code": "DIRECTOR_TURN_LIMIT_REACHED"},
        )
    if turn.master_run_id is not None:
        if run_and_plan is None:
            raise NotFoundError("Director runtime goal not found")
        run, plan, _ = run_and_plan
        plan_revision = plan.revision if plan is not None else None
        plan_is_current = (
            turn.plan_revision == plan_revision if turn.business_flow_step_attempt_id is None
            else attempt is not None and turn.plan_revision == attempt.plan_revision
            and turn.business_flow_step_attempt_id == attempt.id
        )
        if (
            run.actor_id != scope.actor_id or run.desired_state != "run"
            or run.status not in {"planning", "waiting", "running"}
            or _expired(run.deadline_at, now)
            or not plan_is_current
            or turn.intent_snapshot.get("master_run_epoch") != run.control_epoch
        ):
            raise ConflictError(
                "Director runtime goal no longer authorizes progress",
                details={"code": "MASTER_RUN_CONTROL_FENCED"},
            )
    return turn
