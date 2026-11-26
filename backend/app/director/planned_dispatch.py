"""Check live Director authority at a domain write or dispatch boundary."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, Workspace
from app.assets.models import Shot
from app.contracts.planned_execution import PlannedExecution
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.execution.models import NodeRun
from app.production.planned_selection import PlannedTechnicalSelection
from app.shared.errors import ConflictError, ValidationAppError


def _expired() -> ConflictError:
    return ConflictError(
        "方案已暂停、已更换或输入版本已变化",
        details={"code": "PLANNED_EXECUTION_STALE"},
    )


async def require_planned_execution(session: AsyncSession, scope: PlannedExecution) -> None:
    """Lock the project then the run and verify the accepted immutable plan."""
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
    if version != scope.project_version:
        raise _expired()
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
        raise _expired()
    plan = await session.scalar(
        select(DirectorMasterRunPlan)
        .where(
            DirectorMasterRunPlan.id == scope.plan_id,
            DirectorMasterRunPlan.project_id == scope.project_id,
            DirectorMasterRunPlan.master_run_id == scope.master_run_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        plan is None
        or plan.revision != scope.plan_revision
        or plan.plan_hash != scope.plan_hash
        or plan_hash(plan.schema_version, plan.plan_data) != scope.plan_hash
    ):
        raise _expired()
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
        raise _expired()


async def require_planned_node_run(session: AsyncSession, run: NodeRun) -> None:
    """Match the one committed attempt receipt before starting a new dispatch."""
    snapshot = run.input_snapshot or {}
    try:
        scope = PlannedExecution.model_validate(snapshot.get("planned_execution"))
    except ValidationError as error:
        raise ValidationAppError(
            "任务缺少可验证的方案授权",
            details={"code": "PLANNED_EXECUTION_MISSING"},
        ) from error
    if scope.project_id != run.project_id or scope.actor_id != run.created_by:
        raise _expired()
    await require_planned_execution(session, scope)
    attempt = await session.scalar(
        select(DirectorBusinessFlowStepAttempt)
        .where(
            DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
            DirectorBusinessFlowStepAttempt.plan_id == scope.plan_id,
            DirectorBusinessFlowStepAttempt.plan_revision == scope.plan_revision,
            DirectorBusinessFlowStepAttempt.control_epoch == scope.control_epoch,
            DirectorBusinessFlowStepAttempt.command_key == scope.command_key,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if attempt is None or attempt.status not in {"succeeded", "waiting_execution", "running"}:
        raise _expired()
    if attempt.node_run_id != run.id and (attempt.receipt_ref or {}).get("node_run_id") != str(
        run.id
    ):
        raise _expired()

    if attempt.action_key == "complete_film.generate_media":
        planned = snapshot.get("workbench_plan")
        shot_id = snapshot.get("shot_id")
        if not isinstance(planned, dict) or not isinstance(shot_id, str):
            raise _expired()
        shot_version = await session.scalar(
            select(Shot.version)
            .where(
                Shot.project_id == scope.project_id,
                Shot.id == UUID(shot_id),
            )
            .with_for_update(read=True)
        )
        if shot_version is None or shot_version != planned.get("expected_shot_version"):
            raise _expired()
    elif raw_selections := snapshot.get("technical_selections"):
        if not isinstance(raw_selections, list):
            raise _expired()
        proofs = [(PlannedTechnicalSelection.model_validate(raw), raw) for raw in raw_selections]
        keys = {proof.execution.command_key for proof, _ in proofs}
        if len(keys) != len(proofs) or any(
            not scope.same_run(proof.execution) for proof, _ in proofs
        ):
            raise _expired()
        evidence = await session.scalars(
            select(DirectorBusinessFlowStepAttempt)
            .where(
                DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
                DirectorBusinessFlowStepAttempt.command_key.in_(keys),
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.adopt_media",
                DirectorBusinessFlowStepAttempt.status == "succeeded",
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        live = {row.command_key: row for row in evidence}
        for proof, raw in proofs:
            row = live.get(proof.execution.command_key)
            if (
                row is None
                or row.plan_id != proof.execution.plan_id
                or row.control_epoch != proof.execution.control_epoch
                or (row.receipt_ref or {}).get("technical_selection") != raw
            ):
                raise _expired()
