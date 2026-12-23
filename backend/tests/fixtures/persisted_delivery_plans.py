"""Restore frozen historical film records without registering a runnable definition."""

from typing import Literal
from uuid import uuid4

from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
)
from app.director.business_flows import content_hash
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import PLAN_COMMAND, PlanConfirmation, plan_hash
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from sqlalchemy.ext.asyncio import AsyncSession

_HistoricalDefinition = Literal["story_development_v1", "asset_preparation_v1"]
_CONTRACT_HASHES = {
    "story_development_v1": "75b242f625af8b7b1c26e8873d4254af775ea0cfa4800d6472c2e51c924bf41b",
    "asset_preparation_v1": "3dec18a33cba115b9a2a112078112f38fd47c79e2342dbf22a17909b88825b1a",
}
_STEPS = {
    "story_development_v1": (
        ("story_basis", "current_creative_basis", []),
        ("story_proposal", "created_typed_story_proposal", ["story_basis"]),
        ("apply_story", "applied_typed_story_items", ["story_proposal"]),
    ),
    "asset_preparation_v1": (
        ("asset_setting", "saved_asset_setting", []),
        ("asset_ready", "current_adopted_asset", ["asset_setting"]),
    ),
}


async def seed_persisted_plan(
    session: AsyncSession,
    run: DirectorMasterRun,
    turn: DirectorTurn,
    *,
    definition_key: _HistoricalDefinition,
) -> tuple[DirectorMasterRunPlan, DirectorProposal]:
    proposal = DirectorProposal(
        id=uuid4(),
        project_id=run.project_id,
        thread_id=run.source_thread_id,
        scope_type="project",
        scope_entity_id=run.project_id,
        created_by=run.actor_id,
    )
    session.add(proposal)
    await session.flush()
    schema = "master_plan_v1"
    data: dict[str, object] = {
        "goal": run.goal,
        "flows": [{
            "flow_key": definition_key,
            "definition_key": definition_key,
            "definition_version": "1",
            "scope_type": "project",
            "scope_entity_id": str(run.project_id),
            "input": {},
        }],
        "dependencies": [],
        "completion": [{"rule_id": "business_flow_completed_v1"}],
        "input_versions": dict(turn.input_versions),
        "limits": {"max_model_calls": 0, "max_tool_calls": 0, "max_provider_calls": 0},
        "decision_basis": {
            "expected_run_revision": run.revision,
            "expected_control_epoch": run.control_epoch,
            "current_plan_id": None,
            "current_plan_revision": None,
        },
    }
    plan_id, item_id = uuid4(), uuid4()
    digest = plan_hash(schema, data)
    item = DirectorProposalItem(
        id=item_id, proposal_id=proposal.id, project_id=run.project_id, command=PLAN_COMMAND,
        status="pending", payload=PlanConfirmation(
            master_run_id=run.id, plan_id=plan_id, plan_hash=digest,
            expected_run_revision=run.revision, expected_control_epoch=run.control_epoch,
        ).model_dump(mode="json"),
    )
    plan = DirectorMasterRunPlan(
        id=plan_id, project_id=run.project_id, master_run_id=run.id, revision=1,
        schema_version=schema, plan_hash=digest, plan_data=data, decision_ref=item_id,
        created_by_turn_id=turn.id, created_by_actor_id=run.actor_id,
    )
    session.add_all([item, plan])
    turn.plan_revision = plan.revision
    await session.flush()
    return plan, proposal


async def seed_persisted_flow(
    session: AsyncSession,
    plan: DirectorMasterRunPlan,
    definition_key: _HistoricalDefinition,
) -> tuple[DirectorBusinessFlowInstance, dict[str, DirectorBusinessFlowStep]]:
    identity = {
        "project_id": plan.project_id,
        "supervisor_run_id": plan.master_run_id,
        "plan_id": plan.id,
        "plan_revision": plan.revision,
        "scope_type": "project",
        "scope_entity_id": plan.project_id,
    }
    flow = DirectorBusinessFlowInstance(
        **identity, id=uuid4(), flow_key=definition_key, definition_key=definition_key,
        definition_version="1", contract_hash=_CONTRACT_HASHES[definition_key],
        input_hash=content_hash({}), input_data={}, status="pending",
    )
    session.add(flow)
    steps = {
        key: DirectorBusinessFlowStep(
            **identity, instance_id=flow.id, step_key=key,
            completion_spec={"rule_id": rule}, dependencies=dependencies,
        )
        for key, rule, dependencies in _STEPS[definition_key]
    }
    session.add_all(steps.values())
    await session.flush()
    return flow, steps
