"""Project repair step preview and execution endpoints."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter

from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep
from app.api.schemas.projects import RepairExecuteRead, RepairStepExecuteBody, RepairStepPlanBody
from app.production.repair_service import RepairService, RepairStepPlanRead

router = APIRouter()


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}/steps",
    response_model=RepairExecuteRead,
)
async def execute_repair_step(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    body: RepairStepExecuteBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> RepairExecuteRead:
    """Dispatch the next confirmed step; review steps are refused here."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = RepairService(session)
    request, step, run = await service.execute_step(
        project=project,
        user=user,
        shot_id=shot_id,
        repair_id=repair_id,
        expected_plan_fingerprint=body.expected_plan_fingerprint,
        expected_step_ordinal=body.expected_step_ordinal,
        expected_compiler_wire_fingerprint=body.expected_compiler_wire_fingerprint,
        accept_approximations=body.accept_approximations,
        idempotency_key=body.idempotency_key,
    )
    # Read before committing: the repair tables are RLS-scoped per transaction,
    # so a post-commit read starts a fresh scope and finds nothing.
    state = await service.read_repair(project=project, shot_id=shot_id, repair_id=request.id)
    await session.commit()
    return RepairExecuteRead(
        node_run_id=run.id,
        status=run.status,
        repair_option=request.option,
        repair_id=request.id,
        step_ordinal=step.ordinal,
        next_action=state.next_action,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}/step-plan",
    response_model=RepairStepPlanRead,
)
async def preview_repair_step(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    body: RepairStepPlanBody | None = None,
) -> RepairStepPlanRead:
    """Read-only media plan preview; no provider submission or queued run."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await RepairService(session).build_step_plan(
        project=project,
        user=user,
        shot_id=shot_id,
        repair_id=repair_id,
        accept_approximations=body.accept_approximations if body else False,
    )
