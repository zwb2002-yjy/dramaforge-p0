"""Restore pre-retirement plan fixtures for tests of their surviving readers."""


from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from sqlalchemy.ext.asyncio import AsyncSession


async def seed_persisted_plan(
    session: AsyncSession,
    service: MasterRunService,
    run: DirectorMasterRun,
    turn: DirectorTurn,
    *,
    completion: dict[str, object],
    flows: list[dict[str, object]],
    max_provider_calls: int = 0,
) -> tuple[DirectorMasterRunPlan, DirectorProposal]:
    proposal = DirectorProposal(
        project_id=run.project_id,
        thread_id=run.source_thread_id,
        scope_type="project",
        scope_entity_id=run.project_id,
        created_by=run.actor_id,
    )
    session.add(proposal)
    await session.flush()
    plan = await service.append_plan(
        run_id=run.id,
        proposal_id=proposal.id,
        created_by_turn_id=turn.id,
        plan_data={
            "goal": run.goal,
            "flows": flows,
            "dependencies": [],
            "completion": [completion],
            "input_versions": dict(turn.input_versions),
            "limits": {
                "max_model_calls": 0,
                "max_tool_calls": 0,
                "max_provider_calls": max_provider_calls,
            },
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": None,
                "current_plan_revision": None,
            },
        },
    )
    item = await session.get(DirectorProposalItem, plan.decision_ref)
    assert item is not None and item.proposal_id == proposal.id
    return plan, proposal
