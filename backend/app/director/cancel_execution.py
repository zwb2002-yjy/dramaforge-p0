"""Identify the original flow attempts affected by a MasterRun stop."""

from dataclasses import asdict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.production_facts import (
    ProductionRunPort,
    RunProductionAnchor,
    RunProductionScope,
    RunProductionStop,
)
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun
from app.shared.errors import ConflictError


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def run_production_stop(
    session: AsyncSession, run: DirectorMasterRun, *,
    production: ProductionRunPort | None, request: bool = False,
) -> dict[str, int]:
    attempts = await session.scalars(
        select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.project_id == run.project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
        )
    )
    anchors = []
    unbound_unknown = 0
    for attempt in attempts:
        facts = attempt.receipt_ref or {}
        if facts.get("retained") is True:
            continue
        node_id = attempt.node_run_id
        if node_id is None and attempt.action_key == "complete_film.queue_export":
            node_id = _uuid(facts.get("node_run_id"))
        if node_id is not None:
            anchors.append(RunProductionAnchor(
                node_run_id=node_id, plan_id=attempt.plan_id, command_key=attempt.command_key,
                linked_by_attempt=attempt.node_run_id is not None,
                unresolved_external=attempt.unresolved_external,
            ))
        elif attempt.unresolved_external:
            unbound_unknown += 1
    if not anchors:
        return asdict(RunProductionStop(unresolved_external_count=unbound_unknown))
    if production is None:
        raise ConflictError(
            "当前生产回执无法读取", details={"code": "PRODUCTION_FACTS_UNAVAILABLE"},
        )
    scope = RunProductionScope(
        project_id=run.project_id, actor_id=run.actor_id, master_run_id=run.id,
        anchors=tuple(anchors), unbound_unknown=unbound_unknown,
    )
    stop = await production.request_stop(scope) if request else await production.stop_status(scope)
    return asdict(stop)
