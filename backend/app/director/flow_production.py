"""Observe the original accepted production task in a complete-film flow."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.production_facts import FlowExecutionReader
from app.director.business_flow_models import (
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRun
from app.shared.errors import NotFoundError

_GENERATE_ACTION = "complete_film.generate_media"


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


async def observe_production_flow(
    session: AsyncSession, *, project_id: UUID, node_run_id: UUID, actor_id: UUID,
    read_execution: FlowExecutionReader,
) -> None:
    attempts = list(await session.scalars(select(DirectorBusinessFlowStepAttempt).where(
        DirectorBusinessFlowStepAttempt.project_id == project_id,
        DirectorBusinessFlowStepAttempt.action_key == _GENERATE_ACTION,
        DirectorBusinessFlowStepAttempt.node_run_id == node_run_id,
    ).order_by(DirectorBusinessFlowStepAttempt.supervisor_run_id)))
    if not attempts:
        return
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    node = await read_execution(project_id, node_run_id)
    if node is None:
        return
    for attempt in attempts:
        run = await _lock_run(session, project_id=project_id, actor_id=actor_id,
                              run_id=attempt.supervisor_run_id)
        await session.refresh(attempt, with_for_update=True)
        if (
            node.status == "completed" and node.artifact_id is not None
            and attempt.status == "succeeded" and attempt.plan_id == run.current_plan_id
            and run.status in {"waiting", "running"} and run.desired_state == "run"
        ):
            await _make_adoption_ready(session, attempt=attempt)
        if (attempt.receipt_ref or {}).get("retained") is True:
            continue
        unknown = node.status == "unknown_submission" or any(
            status == "unknown_submission" for _, status in node.operations
        )
        evidence = dict(attempt.receipt_ref or {})
        evidence["execution_observation"] = {
            "status": node.status,
            "operations": [{"id": str(identity), "status": state}
                           for identity, state in node.operations],
            "artifact_id": str(node.artifact_id) if node.artifact_id is not None else None,
        }
        if attempt.receipt_ref != evidence or attempt.unresolved_external != unknown:
            attempt.receipt_ref = evidence
            attempt.unresolved_external = unknown
            attempt.revision += 1
            attempt.updated_at = datetime.now(UTC)


async def _make_adoption_ready(
    session: AsyncSession, *, attempt: DirectorBusinessFlowStepAttempt,
) -> None:
    """Reuse the durable flow scan and let adoption revalidate the original media."""
    step = await session.scalar(select(DirectorBusinessFlowStep).where(
        DirectorBusinessFlowStep.project_id == attempt.project_id,
        DirectorBusinessFlowStep.instance_id == attempt.instance_id,
        DirectorBusinessFlowStep.step_key == "adopt_media",
        DirectorBusinessFlowStep.status.in_(("waiting_user", "waiting_execution")),
        DirectorBusinessFlowStep.wait_reason.in_((
            "COMPLETE_FILM_AWAITING_TECHNICAL_REVIEW",
            "PROVIDER_MEDIA_DOWNLOAD_FAILED",
            "unknown_submission",
        )),
    ).with_for_update().execution_options(populate_existing=True))
    if step is not None:
        step.status = "ready"
        step.revision += 1
        step.updated_at = datetime.now(UTC)


async def observe_resumed_production(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, run_id: UUID,
    read_execution: FlowExecutionReader,
) -> None:
    node_ids = await session.scalars(select(DirectorBusinessFlowStepAttempt.node_run_id).where(
        DirectorBusinessFlowStepAttempt.project_id == project_id,
        DirectorBusinessFlowStepAttempt.supervisor_run_id == run_id,
        DirectorBusinessFlowStepAttempt.action_key == _GENERATE_ACTION,
        DirectorBusinessFlowStepAttempt.node_run_id.is_not(None),
        DirectorBusinessFlowStepAttempt.receipt_ref["retained"].as_boolean().is_not(True),
    ).distinct())
    for node_id in node_ids:
        if node_id is not None:
            await observe_production_flow(
                session, project_id=project_id, node_run_id=node_id, actor_id=actor_id,
                read_execution=read_execution,
            )
