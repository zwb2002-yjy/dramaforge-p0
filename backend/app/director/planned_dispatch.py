"""Verify the current Director plan and the owner decision before a domain write."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, Workspace
from app.contracts.planned_execution import PlannedExecution
from app.director.complete_film_inputs import require_complete_film_inputs
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.shared.errors import ConflictError


def planned_execution_expired() -> ConflictError:
    return ConflictError(
        "方案已暂停、已更换或输入版本已变化",
        details={"code": "PLANNED_EXECUTION_STALE"},
    )


async def require_planned_execution(
    session: AsyncSession,
    scope: PlannedExecution,
) -> DirectorMasterRunPlan:
    """Lock the project then the run and verify the accepted immutable plan."""
    from app.director.complete_film_plan import SCHEMA_VERSION as COMPLETE_FILM_SCHEMA
    from app.director.master_runs import PLAN_COMMAND, plan_hash
    from app.director.proposal_models import DirectorProposalItem

    version = await session.scalar(
        select(Project.version)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .where(
            Project.id == scope.project_id,
            Project.workspace_id == scope.workspace_id,
            Project.deleted_at.is_(None),
            Workspace.owner_user_id == scope.actor_id,
        )
        .with_for_update(of=Project)
    )
    if version is None or version != scope.project_version:
        raise planned_execution_expired()
    live = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == scope.master_run_id,
            DirectorMasterRun.project_id == scope.project_id,
            DirectorMasterRun.workspace_id == scope.workspace_id,
            DirectorMasterRun.actor_id == scope.actor_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        live is None
        or live.current_plan_id != scope.plan_id
        or live.control_epoch != scope.control_epoch
        or live.desired_state != "run"
        or live.status not in {"running", "waiting"}
        or (
            live.deadline_at is not None
            and live.deadline_at.replace(
                tzinfo=live.deadline_at.tzinfo or UTC,
            )
            <= datetime.now(UTC)
        )
    ):
        raise planned_execution_expired()
    # Project and MasterRun locks protect the active pointer. Plan rows are immutable.
    plan = await session.scalar(
        select(DirectorMasterRunPlan)
        .where(
            DirectorMasterRunPlan.id == scope.plan_id,
            DirectorMasterRunPlan.project_id == scope.project_id,
            DirectorMasterRunPlan.master_run_id == scope.master_run_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        plan is None
        or plan.revision != scope.plan_revision
        or plan.plan_hash != scope.plan_hash
        or plan_hash(plan.schema_version, plan.plan_data) != scope.plan_hash
    ):
        raise planned_execution_expired()
    if plan.schema_version == COMPLETE_FILM_SCHEMA:
        await require_complete_film_inputs(
            session, project_id=scope.project_id, project_version=version,
            expected=plan.plan_data["input_versions"],
        )
    decision = await session.scalar(
        select(DirectorProposalItem)
        .where(
            DirectorProposalItem.id == plan.decision_ref,
            DirectorProposalItem.project_id == scope.project_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        decision is None
        or decision.status != "accepted"
        or decision.command != PLAN_COMMAND
        or decision.payload.get("plan_id") != str(plan.id)
        or decision.payload.get("master_run_id") != str(plan.master_run_id)
        or decision.payload.get("plan_hash") != plan.plan_hash
    ):
        raise planned_execution_expired()
    return plan
