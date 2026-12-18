"""Record the role-free Chinese narration gap through the ordinary Director entry."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
from app.assets.models import Asset, Episode, ScriptDocument, Shot
from app.assets.source_use_models import SourceUseRevision
from app.director.assistant_models import DirectorToolCall
from app.director.master_run_models import DirectorMasterRunPlan
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.film_port import FilmProduction
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.speech_runtime import build_voice_model_adapter
from app.storage.minio_store import InMemoryObjectStore
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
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
from tests.fixtures.film_narration import (
    NARRATION,
    SPEECH_ORIGIN,
    film_proposal,
    seed_local_narrator,
    synthetic_wav,
)
from tests.fixtures.research_formal_story import _chat_text, _chat_tool, _licensed_still


async def test_blank_promo_narration_stops_at_tool_validation_before_any_production(
    http_agent, agent_destinations, formal_checkpoint, monkeypatch,
) -> None:
    # Every upstream is synthetic; unmocked network or media preview fails the test.
    network = AsyncMock(side_effect=AssertionError("unmocked HTTP transport"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    preview = AsyncMock(side_effect=AssertionError("invalid plan reached media preview"))
    monkeypatch.setattr(FilmProduction, "preview_generation", preview)

    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers, json={
            "workspace_id": str(http_agent.workspace_id),
            "name": "独立旁白试片",
            "aspect_ratio": "16:9",
            "work_type": "animation_promo",
            "creative_goal": "用一张已许可静图和中文旁白介绍水巷灯会",
            "audience": "隔离验收",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    store = InMemoryObjectStore()
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        assert not project.allow_external_cloud
        local_text_model = agent_destinations[1][1]["model_id"]
        db.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Local narration test",
            created_by=actor.id, updated_by=actor.id, bindings={
                "planning.script": {"model_id": local_text_model, "enabled": True},
            },
        ))
        await db.flush()
        spec = await seed_local_narrator(db, project, actor)
        assert spec.binding_id is not None
        # This helper grants only creation/export to the real fixture PNG. No external grant.
        visual = await _licensed_still(db, actor, project, store)
        sources = list(await db.scalars(select(SourceUseRevision).where(
            SourceUseRevision.project_id == project.id,
        )))
        allowed = {use for source in sources for use in source.allowed_uses}
        assert allowed == {"creation", "export"}
        source_snapshot = {source.id: source.content_hash for source in sources}
        await db.commit()

    speech = AsyncMock(return_value=httpx.Response(
        200, content=synthetic_wav(), headers={"Content-Type": "audio/wav"},
    ))
    voice = build_voice_model_adapter(
        spec, base_url=SPEECH_ORIGIN, api_key="synthetic",
        transport=httpx.MockTransport(speech),
    )
    adapter = AsyncMock(return_value=voice)
    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", adapter)

    seen = []

    async def upstream(request):
        seen.append(json.loads(request.content)["messages"][-1])
        if len(seen) == 1:
            return _chat_tool(request, "film_materials_list", {})
        last = seen[-1]
        assert last["role"] == "tool"
        receipt = json.loads(last["content"])
        if len(seen) == 2:
            assert last["tool_call_id"] == "film_materials_list" and receipt["ok"], receipt
            assert [(item["media_kind"], item["source"]) for item in receipt["data"]["items"]] == [
                ("image", visual),
            ]
            return _chat_tool(request, "project_delivery_plan_propose", film_proposal(
                visual, voice_binding=spec.binding_id,
            ))
        assert len(seen) == 3 and last["tool_call_id"] == "project_delivery_plan_propose"
        assert receipt["ok"] is False and receipt["error"]["code"] == "PROPOSAL_INPUT_INVALID"
        return _chat_text(request, "当前无法生成不绑定角色的旁白，未提交制作。")

    agent.chat.handle = upstream
    thread = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread, {
        "intent": "create_goal", "request_key": "blank-promo-narration",
        "content": f"用这张静图做宣传片，生成中文旁白和字幕：{NARRATION} 不要出镜角色。",
    })
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert turn["status"] == "completed", await _turn_failure(agent, turn)
    assert turn["master_run_id"] and turn["plan_id"] is None and len(seen) == 3

    async with agent.factory() as db:
        _, project = await _agent_scope(agent, db)
        [rejection] = await db.scalars(select(DirectorToolCall).where(
            DirectorToolCall.project_id == project.id,
            DirectorToolCall.turn_id == UUID(turn["turn_id"]),
            DirectorToolCall.tool_name == "project_delivery_plan_propose",
        ))
        assert rejection.result["ok"] is False
        assert rejection.result["data"] is None
        assert rejection.result["error"]["code"] == "PROPOSAL_INPUT_INVALID"
        assert {"field": "complete_film", "reason": "missing"} in (
            rejection.result["error"]["details"]["input_issues"]
        )
        for table in (Episode, Shot, ScriptDocument, DirectorMasterRunPlan, NodeRun):
            assert await db.scalar(select(table.id).where(
                table.project_id == project.id,
            ).limit(1)) is None, table.__name__
        assert await db.scalar(select(ProviderOperation.id).join(
            NodeRun, NodeRun.id == ProviderOperation.node_run_id,
        ).where(NodeRun.project_id == project.id).limit(1)) is None
        assert list(await db.scalars(select(Asset.kind).where(
            Asset.project_id == project.id,
        ))) == ["image"]
        assert list(await db.scalars(select(Artifact.artifact_type).where(
            Artifact.project_id == project.id,
        ))) == ["image"]
        sources = await db.scalars(select(SourceUseRevision).where(
            SourceUseRevision.project_id == project.id,
        ))
        assert not project.allow_external_cloud
        assert {source.id: source.content_hash for source in sources} == source_snapshot

    for mock in (network, preview, adapter, speech):
        mock.assert_not_called()
