"""Retired film plans are readable facts and cannot authorize another write."""

from uuid import UUID, uuid4

from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.director.business_flow_worker import execute_business_flow
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark
from tests.fixtures.persisted_delivery_plans import seed_persisted_flow, seed_persisted_plan


async def test_retired_film_scope_keeps_history_but_blocks_apply_resume_and_worker(http_agent):
    agent = http_agent
    project_path = f"/api/v1/projects/{agent.project_id}"
    thread = await agent.client.post(
        agent.threads_path, headers=agent.headers,
        json={"scope_type": "project", "scope_entity_id": str(agent.project_id)},
    )
    assert thread.status_code in (200, 201), thread.text
    with Session(agent.database.engine) as inspect:
        owner_id = inspect.get(Workspace, agent.workspace_id).owner_user_id

    async def set_scope(db):
        await select_access_scope(
            db, user_id=owner_id, workspace_id=agent.workspace_id, project_id=agent.project_id,
        )

    async with agent.factory() as db:
        await set_scope(db)
        project = await db.get(Project, agent.project_id)
        owner = await db.get(User, owner_id)
        turn = DirectorTurn(
            project_id=project.id, workspace_id=project.workspace_id, actor_id=owner.id,
            thread_id=UUID(thread.json()["id"]), turn_kind="agent",
            scope_type="project", scope_entity_id=project.id,
            request_key=f"legacy-film-{uuid4()}", status="completed", context_hash="a" * 64,
        )
        db.add(turn)
        await db.flush()
        service = MasterRunService(db, project=project, actor=owner)
        goal = await service.create_for_origin_turn(turn_id=turn.id, goal="历史影视计划")
        plan, proposal = await seed_persisted_plan(
            db, goal, turn, definition_key="story_development_v1",
        )
        goal_id, plan_id, proposal_id, item_id = goal.id, plan.id, proposal.id, plan.decision_ref
        await db.commit()

    path = f"{project_path}/director/master-runs/{goal_id}"
    decision = await agent.client.post(
        f"{project_path}/director/proposals/{proposal_id}/apply", headers=agent.headers,
        json={"decisions": [{"item_id": str(item_id), "decision": "accepted"}]},
    )
    assert decision.status_code == 200 and not decision.json()["accepted"], decision.text
    assert decision.json()["failed"][0]["code"] == "FILM_PLAN_RETIRED"
    assert (await agent.client.get(path)).json()["current_plan_id"] is None

    # Restore an already confirmed historical row without using current Plan Apply.
    async with agent.factory() as db:
        await set_scope(db)
        project = await db.get(Project, agent.project_id)
        owner = await db.get(User, owner_id)
        service = MasterRunService(db, actor=owner, project=project)
        goal = await service.get(goal_id)
        plan = await service.get_plan(goal_id, plan_id)
        item = await db.get(DirectorProposalItem, item_id)
        item.status = "accepted"
        goal.current_plan_id = plan.id
        goal.status = "paused"
        goal.desired_state = "pause"
        flow, _ = await seed_persisted_flow(db, plan, "story_development_v1")
        flow_id, revision = flow.id, goal.revision
        await db.commit()

    resume = await agent.client.post(
        f"{path}/resume", headers=agent.headers, json={"expected_revision": revision},
    )
    assert resume.status_code == 409 and "FILM_PLAN_RETIRED" in resume.text
    current = (await agent.client.get(path)).json()
    assert current["status"] == "paused" and current["revision"] == revision
    assert "resume" not in current["available_actions"]
    revise = await agent.client.post(
        f"{agent.threads_path}/{thread.json()['id']}/messages", headers=agent.headers,
        json={
            "content": "修改旧影视计划", "intent": "revise_goal",
            "request_key": str(uuid4()), "master_run_id": str(goal_id),
            "expected_run_revision": revision,
        },
    )
    assert revise.status_code == 409 and "FILM_PLAN_RETIRED" in revise.text
    history = (await agent.client.get(f"{path}/plans/{plan_id}")).json()
    assert history["decision_status"] == "accepted"
    assert history["plan_data"]["flows"][0]["definition_key"] == "story_development_v1"
    assert (await execute_business_flow(agent.factory, instance_id=flow_id))["status"] == "retired"
    assert (await agent.client.get(
        f"{project_path}/director/shot-production-goals/{agent.shot_id}",
    )).status_code == 404
    assert (await agent.client.get(
        f"{project_path}/director/asset-production-goals/{uuid4()}",
    )).status_code == 404
    with Session(agent.database.engine) as inspect:
        assert inspect.scalar(select(func.count(NodeRun.id)).where(
            NodeRun.project_id == agent.project_id,
        )) == 0
        assert inspect.scalar(select(func.count(ProviderOperation.id)).join(NodeRun).where(
            NodeRun.project_id == agent.project_id,
        )) == 0
