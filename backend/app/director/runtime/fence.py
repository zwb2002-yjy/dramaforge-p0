"""Current project and goal eligibility for new v2 workflow actions."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.contracts.director_runtime import RuntimeScope
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.runtime.control import database_time
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES
from app.shared.errors import ConflictError, NotFoundError


def _expired(deadline: datetime | None, now: datetime) -> bool:
    return deadline is not None and (
        deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=UTC)
    ) <= now


async def lock_workflow_scope(
    session: AsyncSession, scope: RuntimeScope, *, turn_id: UUID, execution_id: UUID,
) -> DirectorTurn:
    project_id = await session.scalar(select(Project.id)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(
            Project.id == scope.project_id, Project.deleted_at.is_(None),
            Workspace.id == scope.workspace_id, User.id == scope.actor_id, User.is_active,
        ).with_for_update(of=Project))
    if project_id is None:
        raise NotFoundError("Director runtime project not found")
    run_and_plan = (await session.execute(
        select(DirectorMasterRun, DirectorMasterRunPlan.revision)
        .join(DirectorTurn, DirectorTurn.master_run_id == DirectorMasterRun.id)
        .outerjoin(
            DirectorMasterRunPlan, DirectorMasterRunPlan.id == DirectorMasterRun.current_plan_id,
        )
        .where(DirectorTurn.id == turn_id, DirectorMasterRun.project_id == scope.project_id)
        .with_for_update(of=DirectorMasterRun)
    )).one_or_none()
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
        run, plan_revision = run_and_plan
        if (
            run.desired_state != "run" or run.status not in {"planning", "waiting", "running"}
            or _expired(run.deadline_at, now)
            or turn.plan_revision != plan_revision
            or turn.intent_snapshot.get("master_run_epoch") != run.control_epoch
        ):
            raise ConflictError(
                "Director runtime goal no longer authorizes progress",
                details={"code": "MASTER_RUN_CONTROL_FENCED"},
            )
    return turn
