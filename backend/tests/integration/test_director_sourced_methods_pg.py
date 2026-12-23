"""One authenticated sourced-film turn composes methods into a real pending plan."""

import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest
from app.assets.source_use import SourceUseService
from app.director.assistant_models import DirectorToolCall
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.master_run_models import DirectorMasterRun
from app.execution.models import NodeRun, ProviderOperation
from app.providers.model_profiles.orm import ProductionModelProfile
from app.storage import minio_store
from pg_support import pytestmark as pytestmark
from sqlalchemy import func, select
from tests.fixtures.director_http_pg import (
    _accept,
    _agent_scope,
    _open_thread,
    _settle,
    _turn_failure,
)
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import formal_checkpoint as formal_checkpoint
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.research_formal_story import _chat_text, _chat_tool
from tests.fixtures.sourced_film_methods import (
    FACT,
    PRIVATE,
    SUBTITLE,
    UNCERTAINTY,
    VISUAL,
    seed_sourced_film,
    sourced_film_step,
)


@pytest.mark.parametrize("case", ["preview", "discussion", "revoked"])
async def test_ordinary_http_sourced_film_review_keeps_model_and_production_scoped(
    http_agent, agent_destinations, formal_checkpoint, monkeypatch, case,
):
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers,
        json={
            "workspace_id": str(http_agent.workspace_id), "name": "Sourced methods film",
            "aspect_ratio": "16:9", "work_type": "animation_promo",
            "creative_goal": "Use the approved notice and still", "audience": "Local families",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    discussion = case == "discussion"
    async with agent.factory() as session:
        await _agent_scope(http_agent, session)
        profile = (await session.scalars(select(ProductionModelProfile).where(
            ProductionModelProfile.project_id == http_agent.project_id,
        ))).one()
        actor, project = await _agent_scope(agent, session)
        project.allow_external_cloud = True
        session.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Sourced methods text",
            created_by=actor.id, updated_by=actor.id, bindings=profile.bindings,
        ))
        fixture = await seed_sourced_film(session, actor, project, store)
        if case == "revoked":
            await SourceUseService(session, actor=actor, project=project).declare(
                file_revision_id=fixture["file_revision_id"], state="revoked", allowed_uses=[],
                statement="撤回隔离样例的研究资料。", request_key="withdraw-film-research",
            )
        await session.commit()

    async def reply(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        messages = [SimpleNamespace(
            role=row["role"], content=row.get("content") or "",
            tool_call_id=row.get("tool_call_id"),
        ) for row in body["messages"]]
        tools = {tool["function"]["name"] for tool in body["tools"]}
        answer = sourced_film_step(messages, tools, discussion=discussion)
        if answer.tool_calls:
            [call] = answer.tool_calls
            return _chat_tool(request, call.name, call.arguments)
        return _chat_text(request, answer.text)

    monkeypatch.setattr(agent.chat, "handle", reply)
    thread = await _open_thread(agent, project_scope=True)
    body = {
        "content": "只解读这份公告。" if discussion else "用公告和获准静图拟成片方案。",
        "request_key": f"http-sourced-methods-{case}", "research_ref": fixture["research"],
        "intent": "conversation" if discussion else "create_goal",
    }
    if case == "revoked":
        await _accept(agent, thread, body, expected_status=422)
        assert agent.chat.requests == []
        return
    acceptance = await _accept(agent, thread, body)
    turn = (await _settle(agent, thread, acceptance))["turn"]
    assert turn["status"] == "completed", await _turn_failure(agent, turn)
    assert all(PRIVATE not in str(request["messages"]) for request in agent.chat.requests)
    assert len(agent.chat.requests) == (2 if discussion else 4)
    if discussion:
        assert turn["plan_id"] is None and turn["proposal_ids"] == []
    else:
        assert turn["plan_id"] is not None and len(turn["proposal_ids"]) == 1
        plan = await agent.client.get(
            f"/api/v1/projects/{agent.project_id}/director/master-runs/"
            f"{turn['master_run_id']}/plans/{turn['plan_id']}",
        )
        assert plan.status_code == 200, plan.text
        data = plan.json()
        assert data["decision_status"] == "pending"
        assert data["complete_film"]["new_provider_calls"] == 0
        [preview] = data["complete_film"]["episodes"]
        assert all(value in preview["story_markdown"] for value in (FACT, UNCERTAINTY, VISUAL))
        [clip] = preview["clips"]
        assert clip["subtitle"] == SUBTITLE and clip["duration_seconds"] == 3.25
        assert all(clip["source"][key] == value for key, value in fixture["still"].items())
        assert preview["outputs"] == ["mp4", "srt"]
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        facts = await session.scalars(select(DirectorToolCall.tool_name).where(
            DirectorToolCall.project_id == agent.project_id,
            DirectorToolCall.turn_id == UUID(turn["turn_id"]),
        ).order_by(DirectorToolCall.step))
        expected = ["creative_skill_list"]
        if not discussion:
            expected.extend([
                "film_materials_list", "creative_skill_run", "project_delivery_plan_propose",
            ])
        assert list(facts) == expected
        for entity in (DirectorBusinessFlowInstance, NodeRun):
            assert await session.scalar(select(func.count()).select_from(entity).where(
                entity.project_id == agent.project_id,
            )) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))
                                    .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
                                    .where(NodeRun.project_id == agent.project_id)) == 0
        if not discussion:
            run = await session.get(DirectorMasterRun, UUID(turn["master_run_id"]))
            assert run is not None and run.current_plan_id is None
