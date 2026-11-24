"""Story and asset goals use the real plan, worker and domain decision APIs."""

import asyncio
import json
from functools import partial
from uuid import UUID

import httpx
import pytest
from app.access.models import Project, ProjectCreativeProfile, User, Workspace
from app.assets.models import ScriptDocument
from app.contracts.delivery_verification import DeliveryPlanRef
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.business_flow_worker import execute_business_flow
from app.director.flow_production import bind_asset_flow_authorization
from app.director.goal_limits import reserved_production_calls
from app.execution.models import NodeRun
from app.production.application.authorization import ProductionAuthorizations
from app.shared.db import set_rls_context
from app.shared.errors import ConflictError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_director_agent_http_pg import _accept, _execute
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark

DRAFT = """# Episode 1 — 桥边灯会
## Scene 1 — 古桥 / night
村民拾级点灯。
### Shot 1 — wide
Visual: 石桥上串连着灯笼。
Dialogue: 我们点亮古桥吧。
Duration: 3
"""


async def _activate(agent, arguments, expected_key, *, research_ref=None):
    async def plan_model(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        tools = {tool["function"]["name"] for tool in body["tools"]}
        assert "project_delivery_plan_propose" in tools
        if research_ref is not None:
            assert tools == {"project_delivery_plan_propose"}
            assert "桥边灯会研究依据" in str(body["messages"])
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": "creative-plan",
                            "type": "function",
                            "function": {
                                "name": "project_delivery_plan_propose",
                                "arguments": json.dumps(arguments, ensure_ascii=False),
                            },
                        }],
                    },
                }],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    agent.chat.handle = plan_model
    root = f"/api/v1/projects/{agent.project_id}"
    thread = await agent.client.post(
        agent.threads_path,
        headers=agent.headers,
        json={"scope_type": "project", "scope_entity_id": str(agent.project_id)},
    )
    request_body = {
        "intent": "create_goal", "content": "继续整理这次创作任务", "request_key": "creative-flow",
    }
    if research_ref is not None:
        request_body["research_ref"] = research_ref
    accepted = await _accept(agent, thread.json()["id"], request_body)
    result = await _execute(agent, accepted["turn_id"])
    assert result["status"] == "completed", result
    goals_path = root + "/director/master-runs"
    goal, = (await agent.client.get(goals_path)).json()["items"]
    goal_path = f"{goals_path}/{goal['id']}"
    plan, = (await agent.client.get(goal_path + "/plans")).json()
    assert plan["decision_status"] == "pending"
    assert plan["plan_data"]["flows"][0]["definition_key"] == expected_key
    assert (await agent.client.get(goal_path + "/business-flows")).json()["items"] == []
    applied = await agent.client.post(
        root + f"/director/proposals/{plan['proposal_id']}/apply",
        headers=agent.headers,
        json={"decisions": [{"item_id": plan["decision_ref"], "decision": "accepted"}]},
    )
    assert applied.json()["accepted"] == [plan["decision_ref"]], applied.text
    flow, = (await agent.client.get(goal_path + "/business-flows")).json()["items"]
    advanced = await execute_business_flow(agent.factory, instance_id=UUID(flow["id"]))
    return root, goal_path, flow, advanced


@pytest.mark.parametrize("decision", ["all", "partial", "reject"])
async def test_story_goal_records_real_typed_decisions(http_agent, decision):
    agent = http_agent
    root, goal, flow, progressed = await _activate(
        agent,
        {
            "scope_source": "story_development",
            "story": {"brief": "桥边灯会创作想法", "draft_text": DRAFT},
        },
        "story_development_v1",
    )
    assert progressed["status"] == "waiting" and progressed["wait_reason"] == "user_decision"
    story = root + "/story/proposals"
    proposals = (await agent.client.get(story)).json()
    proposal, = [item for item in proposals if item["status"] == "pending"]
    assert proposal["operations"]
    with Session(agent.database.engine) as db:
        assert db.scalar(
            select(func.count(ScriptDocument.id))
            .where(ScriptDocument.project_id == agent.project_id)
        ) == 0
    items = proposal["operations"]
    started = [{"item_id": item["id"], "decision": "accepted"} for item in items]
    if decision == "partial":
        partial = await agent.client.post(
            f"{story}/{proposal['id']}/apply",
            headers=agent.headers,
            json={"decisions": started[:1]},
        )
        assert partial.json()["accepted"] == [items[0]["id"]], partial.text
        assert (await agent.client.get(goal)).json()["status"] == "waiting"
        started = [
            {"item_id": item["id"], "decision": "rejected"} for item in items[1:]
        ]
    elif decision == "reject":
        started = [{"item_id": item["id"], "decision": "rejected"} for item in items]
    applied = await agent.client.post(
        f"{story}/{proposal['id']}/apply", headers=agent.headers, json={"decisions": started},
    )
    assert applied.status_code == 200 and not applied.json()["failed"], applied.text
    assert (await agent.client.get(goal)).json()["status"] == (
        "succeeded" if decision == "all" else "failed"
    )
    flow_path = root + f"/director/business-flows/{flow['id']}"
    steps = (await agent.client.get(flow_path + "/steps")).json()["items"]
    step, = [item for item in steps if item["step_key"] == "apply_story"]
    attempt, = (
        await agent.client.get(f"{flow_path}/steps/{step['id']}/attempts")
    ).json()["items"]
    assert attempt["error_code"] == {
        "all": None, "partial": "PROPOSAL_PARTIAL", "reject": "PROPOSAL_REJECTED",
    }[decision]
    with Session(agent.database.engine) as db:
        document = db.scalar(
            select(ScriptDocument).where(ScriptDocument.project_id == agent.project_id)
        )
        if decision == "reject":
            assert document is None
        else:
            assert document is not None and document.raw_text.strip() == DRAFT.strip()
    assert len(agent.chat.requests) == 1


async def test_asset_goal_waits_for_adoption_of_exact_saved_candidate(http_agent):
    agent = http_agent
    path = f"/api/v1/projects/{agent.project_id}/assets"
    created = await agent.client.post(
        path, headers=agent.headers, json={"kind": "prop", "name": "灯笼"},
    )
    assert created.status_code == 201, created.text
    asset = created.json()
    candidate = await agent.client.post(
        f"{path}/{asset['id']}/versions", headers=agent.headers,
        json={
            "expected_asset_version": asset["version"], "request_key": "lantern",
            "description": "手工灯笼的已确认红色纸面设定",
        },
    )
    assert candidate.status_code == 201, candidate.text
    version = candidate.json()
    root, goal, flow, progressed = await _activate(
        agent,
        {
            "scope_source": "asset_preparation",
            "asset": {"asset_id": asset["id"], "asset_version_id": version["asset_version_id"]},
        },
        "asset_preparation_v1",
    )
    assert progressed["status"] == "waiting" and progressed["wait_reason"] == "user_decision"
    flow_path = root + f"/director/business-flows/{flow['id']}"
    steps = (await agent.client.get(flow_path + "/steps")).json()["items"]
    ready, = [step for step in steps if step["step_key"] == "asset_ready"]
    assert ready["wait_reason"] == "asset_adoption_pending"
    assert ready["result_refs"][0]["id"] == version["asset_version_id"]
    adopted = await agent.client.post(
        f"{path}/{asset['id']}/versions/{version['asset_version_id']}/promote",
        headers=agent.headers,
        json={
            "expected_asset_version": version["created_asset_revision"],
            "request_key": "adopt-lantern",
        },
    )
    assert adopted.status_code == 201, adopted.text
    assert (await agent.client.get(goal)).json()["status"] == "succeeded"
    assert len(agent.chat.requests) == 1


async def test_story_goal_can_bind_the_selected_research_revision(http_agent):
    agent = http_agent
    project_path = f"/api/v1/projects/{agent.project_id}"
    saved = await agent.client.post(
        project_path + "/research-results", headers=agent.headers,
        json={
            "request_key": "selected-bridge-research",
            "kind": "summary",
            "body": {"text": "桥边灯会研究依据"},
        },
    )
    assert saved.status_code == 201, saved.text
    saved_ids = saved.json()
    revision = (await agent.client.get(
        project_path + f"/research-revisions/{saved_ids['revision_id']}",
    )).json()
    root, _goal, flow, progressed = await _activate(
        agent,
        {
            "scope_source": "story_development",
            "story": {"brief": "根据已有研究", "draft_text": DRAFT},
        },
        "story_development_v1",
        research_ref={
            "result_id": saved_ids["result_id"],
            "revision_id": saved_ids["revision_id"],
            "content_hash": revision["content_hash"],
        },
    )
    assert progressed["status"] == "waiting"
    steps = (await agent.client.get(
        root + f"/director/business-flows/{flow['id']}/steps",
    )).json()["items"]
    basis, = [step for step in steps if step["step_key"] == "story_basis"]
    assert basis["result_refs"][0]["id"] == saved_ids["revision_id"]


async def test_last_asset_production_call_is_reserved_once_and_unknown_keeps_it(http_agent):
    agent = http_agent
    with Session(agent.database.engine) as inspect:
        inspect.add(ProjectCreativeProfile(project_id=agent.project_id, start_type="FREE"))
        inspect.commit()
    path = f"/api/v1/projects/{agent.project_id}/assets"
    created = await agent.client.post(
        path, headers=agent.headers, json={"kind": "prop", "name": "灯笼设定"},
    )
    assert created.status_code == 201, created.text
    asset = created.json()
    root, goal_path, _flow, progressed = await _activate(
        agent,
        {
            "scope_source": "asset_preparation",
            "max_provider_calls": 1,
            "asset": {"asset_id": asset["id"], "needs_new_media": True},
        },
        "asset_preparation_v1",
    )
    assert progressed["status"] == "waiting"
    goal = (await agent.client.get(goal_path)).json()
    choices = (await agent.client.get(
        root + f"/director/asset-production-goals/{asset['id']}",
    )).json()
    assert len(choices) == 1 and choices[0]["plan"]["master_run_id"] == goal["id"]
    delivery_plan = DeliveryPlanRef.model_validate(choices[0]["plan"])
    with Session(agent.database.engine) as inspect:
        owner = inspect.get(Workspace, agent.workspace_id).owner_user_id

    async def reserve(stage: str, key: str) -> UUID | str:
        async with agent.factory() as db:
            await set_rls_context(
                db, user_id=owner, workspace_id=agent.workspace_id, project_id=agent.project_id,
            )
            project = await db.get(Project, agent.project_id)
            actor = await db.get(User, owner)
            execution = {
                "expected_asset_version": asset["version"],
                "plan_fingerprint": "e" * 64,
            }
            try:
                attempt = await bind_asset_flow_authorization(
                    db, project=project, actor=actor, delivery_plan=delivery_plan,
                    asset_id=UUID(asset["id"]), stage=stage,
                    execution=execution,
                    command_key=key,
                    write_grant=partial(
                        ProductionAuthorizations(db).approve_asset_user_action,
                        actor=actor, project_id=agent.project_id, asset_id=UUID(asset["id"]),
                        command_key=key, body=execution,
                    ),
                )
            except ConflictError as error:
                if "code" not in error.details:
                    raise
                return error.details["code"]
            await db.commit()
            return attempt.id

    stage_keys = [("asset_image", "fixture:one"), ("asset_video", "fixture:two")]
    results = await asyncio.gather(*(reserve(*args) for args in stage_keys))
    accepted, = [index for index, value in enumerate(results) if isinstance(value, UUID)]
    assert results[1 - accepted] == "FLOW_PRODUCTION_LIMIT"
    assert await reserve(*stage_keys[accepted]) == results[accepted]
    with Session(agent.database.engine) as inspect:
        attempt = inspect.get(DirectorBusinessFlowStepAttempt, results[accepted])
        attempt.status, attempt.unresolved_external = "unknown_submission", True
        inspect.commit()
        assert inspect.scalar(
            select(func.count(NodeRun.id)).where(NodeRun.project_id == agent.project_id)
        ) == 0
    assert await reserve(*stage_keys[1 - accepted]) == "FLOW_PRODUCTION_LIMIT"
    async with agent.factory() as db:
        await set_rls_context(
            db, user_id=owner, workspace_id=agent.workspace_id, project_id=agent.project_id,
        )
        assert await reserved_production_calls(
            db, project_id=agent.project_id, run_id=delivery_plan.master_run_id,
        ) == 1
