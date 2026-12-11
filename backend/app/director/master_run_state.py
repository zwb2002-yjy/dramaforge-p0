"""MasterRun state transitions and the shared write lock order."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.access.models import Project
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.shared.errors import ConflictError, NotFoundError

# Frozen edges from DIRECTOR_RUNTIME. Refuse unlisted pairs before a write.
ALLOWED_EDGES: dict[str, frozenset[str]] = {
    "planning": frozenset({"waiting", "paused", "stopping", "failed"}),
    "waiting": frozenset({"running", "paused", "stopping", "succeeded", "failed"}),
    "running": frozenset({"waiting", "paused", "stopping", "succeeded", "failed"}),
    "paused": frozenset({"planning", "waiting", "stopping", "failed"}),
    "stopping": frozenset({"cancelled"}),
    "succeeded": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


def state_conflict(code: str, message: str, **details: object) -> ConflictError:
    return ConflictError(message, details={"code": code, **details})


def require_run_edge(run: DirectorMasterRun, target: str) -> None:
    if target not in ALLOWED_EDGES.get(run.status, frozenset()):
        raise state_conflict(
            "MASTER_RUN_STATE_CONFLICT",
            "当前状态不允许该操作",
            status=run.status,
            operation_target=target,
        )


async def lock_master_run(
    session: AsyncSession, *, project_id: UUID, run_id: UUID,
) -> DirectorMasterRun:
    """Project is locked first so control, plan and turn binding serialize."""
    await session.scalar(
        select(Project)
        .where(Project.id == project_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    run = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == project_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise NotFoundError("master run not found")
    return run


async def get_project_plan(
    session: AsyncSession, *, project_id: UUID, plan_id: UUID,
) -> DirectorMasterRunPlan | None:
    return cast(
        DirectorMasterRunPlan | None,
        await session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == plan_id,
                DirectorMasterRunPlan.project_id == project_id,
            )
        ),
    )


async def get_master_run(
    session: AsyncSession, project_id: UUID, run_id: UUID,
) -> DirectorMasterRun:
    require_project_scope(session, project_id)
    run = await session.scalar(
        select(DirectorMasterRun).where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == project_id,
        )
    )
    if run is None:
        raise NotFoundError("master run not found")
    return run
