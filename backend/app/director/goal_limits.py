"""Cumulative ceilings for operations attached to a confirmed MasterRun."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.assistant_models import DirectorToolCall
from app.director.business_flow_models import (
    FLOW_ACTIVE_ATTEMPT_STATUSES,
    DirectorBusinessFlowStepAttempt,
)
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError


def configured_limit(plan: DirectorMasterRunPlan, key: str) -> int:
    limits = plan.plan_data.get("limits")
    value = limits.get(key) if isinstance(limits, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


async def reserved_production_calls(
    session: AsyncSession, *, project_id: UUID, run_id: UUID,
) -> int:
    snapshots = await session.scalars(
        select(DirectorBusinessFlowStepAttempt.input_snapshot).where(
            DirectorBusinessFlowStepAttempt.project_id == project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == run_id,
            DirectorBusinessFlowStepAttempt.action_kind.in_(("production", "repair")),
            not_(and_(
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.generate_media",
                DirectorBusinessFlowStepAttempt.receipt_ref["retained"].as_boolean().is_(True),
            )),
            not_(and_(
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.generate_media",
                DirectorBusinessFlowStepAttempt.status == "failed",
                DirectorBusinessFlowStepAttempt.receipt_ref["first_send_never_started"]
                .as_boolean().is_(True),
            )),
            or_(
                DirectorBusinessFlowStepAttempt.node_run_id.is_not(None),
                DirectorBusinessFlowStepAttempt.unresolved_external.is_(True),
                DirectorBusinessFlowStepAttempt.status.in_(FLOW_ACTIVE_ATTEMPT_STATUSES),
            ),
        )
    )
    total = 0
    for snapshot in snapshots:
        value = snapshot.get("max_provider_calls")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            total += value
        else:
            total += 1
    return total


async def require_production_capacity(
    session: AsyncSession, *, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    additional: int,
) -> None:
    """Call while holding Project and the current Run; a replay reserves zero."""
    limit = configured_limit(plan, "max_provider_calls")
    taken = await reserved_production_calls(session, project_id=run.project_id, run_id=run.id)
    if limit <= 0 or taken + additional > limit:
        raise ConflictError(
            "此目标的生产次数已用完或尚未确认制作上限。",
            details={"code": "FLOW_PRODUCTION_LIMIT", "maximum": limit, "occupied": taken},
        )


async def require_agent_goal_capacity(
    session: AsyncSession, turn: DirectorTurn, *, category: str,
) -> None:
    """Check under the caller's Project / Run fence, before a new call is admitted."""
    if turn.master_run_id is None:
        return
    run = await session.get(DirectorMasterRun, turn.master_run_id, populate_existing=True)
    if run is None or run.current_plan_id is None:
        return
    plan = await session.get(DirectorMasterRunPlan, run.current_plan_id)
    if plan is None:
        raise ConflictError("已确认的目标计划不存在")
    counter = DirectorInvocation if category == "model" else DirectorToolCall
    used = int(await session.scalar(
        select(func.count(counter.id))
        .join(DirectorTurn, DirectorTurn.id == counter.turn_id)
        .where(
            counter.project_id == turn.project_id,
            DirectorTurn.project_id == turn.project_id,
            DirectorTurn.master_run_id == run.id,
            func.coalesce(DirectorTurn.intent_snapshot["purpose"].as_string(), "") != "discussion",
            func.coalesce(DirectorTurn.intent_snapshot["intent"].as_string(), "").not_in((
                "revise_goal", "director",
            )),
        )
    ) or 0)
    if used >= configured_limit(plan, f"max_{category}_calls"):
        raise ConflictError(
            "当前目标已达到确认的调用上限。",
            details={"code": "MASTER_RUN_CALL_LIMIT", "category": category},
        )
