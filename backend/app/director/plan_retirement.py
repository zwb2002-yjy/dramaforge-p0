"""Identify film plans whose authority is historical only."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRunPlan
from app.shared.errors import ConflictError

RETIRED_FILM_DEFINITIONS = frozenset({
    "story_development_v1", "asset_preparation_v1", "episode_arrangement", "episode_delivery",
    "animation_promo_v1", "single_comic_v1", "serial_comic_v1",
})
_RETIRED_COMPLETION_RULES = frozenset({"project_delivery_ready_v1", "episode_export_ready_v1"})


def is_retired_film_plan(plan: "DirectorMasterRunPlan | None") -> bool:
    return plan is not None and is_retired_film_plan_data(plan.schema_version, plan.plan_data)


def is_retired_film_plan_data(schema_version: str, plan_data: dict[str, object]) -> bool:
    if schema_version != "master_plan_v1":
        return False
    flows = plan_data.get("flows")
    completion = plan_data.get("completion")
    return (
        isinstance(flows, list)
        and any(isinstance(flow, dict) and isinstance(flow.get("definition_key"), str)
                and flow["definition_key"] in RETIRED_FILM_DEFINITIONS for flow in flows)
    ) or (
        isinstance(completion, list)
        and any(isinstance(rule, dict) and isinstance(rule.get("rule_id"), str)
                and rule["rule_id"] in _RETIRED_COMPLETION_RULES for rule in completion)
    )


def retired_film_plan() -> ConflictError:
    return ConflictError(
        "此影视计划只供历史查询。请提交完整成片方案以确认新制作。",
        details={"code": "FILM_PLAN_RETIRED"},
    )


async def is_retired_film_story_proposal(
    session: AsyncSession, *, project_id: UUID, proposal_id: UUID,
) -> bool:
    """Whether Apply on this proposal must be refused as a retired film plan.

    Two historical shapes exist: a plan-created proposal whose flow attempts
    recorded it, and a plan whose ``PLAN_COMMAND`` item still points at it
    (the shape persisted plans restore). Both are refused so the refusal is a
    stated ``FILM_PLAN_RETIRED`` rather than a lookup miss.
    """
    original = await session.scalar(select(DirectorBusinessFlowStepAttempt.id).join(
        DirectorBusinessFlowInstance,
        DirectorBusinessFlowInstance.id == DirectorBusinessFlowStepAttempt.instance_id,
    ).join(
        DirectorMasterRunPlan, DirectorMasterRunPlan.id == DirectorBusinessFlowInstance.plan_id,
    ).where(
        DirectorMasterRunPlan.project_id == project_id,
        DirectorMasterRunPlan.schema_version == "master_plan_v1",
        DirectorBusinessFlowInstance.project_id == project_id,
        DirectorBusinessFlowInstance.definition_key == "story_development_v1",
        DirectorBusinessFlowStepAttempt.project_id == project_id,
        DirectorBusinessFlowStepAttempt.action_key == "create_story_proposal",
        DirectorBusinessFlowStepAttempt.receipt_ref["proposal_id"].as_string() == str(proposal_id),
    ).limit(1))
    if original is not None:
        return True
    from app.director.master_runs import PLAN_COMMAND
    from app.director.proposal_models import DirectorProposalItem

    plan = await session.scalar(
        select(DirectorMasterRunPlan)
        .join(
            DirectorProposalItem,
            DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
        )
        .where(
            DirectorMasterRunPlan.project_id == project_id,
            DirectorProposalItem.project_id == project_id,
            DirectorProposalItem.proposal_id == proposal_id,
            DirectorProposalItem.command == PLAN_COMMAND,
        )
        .limit(1)
    )
    return is_retired_film_plan(plan)


async def is_retired_film_attempt(
    session: AsyncSession, *, project_id: UUID, attempt_id: UUID,
) -> bool:
    plan = await session.scalar(select(DirectorMasterRunPlan).join(
        DirectorBusinessFlowStepAttempt,
        DirectorBusinessFlowStepAttempt.plan_id == DirectorMasterRunPlan.id,
    ).where(
        DirectorBusinessFlowStepAttempt.id == attempt_id,
        DirectorBusinessFlowStepAttempt.project_id == project_id,
        DirectorMasterRunPlan.project_id == project_id,
    ))
    return is_retired_film_plan(plan)
