"""Record the role-free Chinese narration gap through the ordinary Director entry."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from app.assets.models import Asset, Episode, ScriptDocument, Shot
from app.assets.source_use_models import SourceUseRevision
from app.director.assistant_models import DirectorToolCall
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposal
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


@pytest.mark.parametrize("processing_grant", [False, True])
async def test_blank_promo_independent_narration_through_director_and_export(
    http_agent, agent_destinations, formal_checkpoint, monkeypatch, tmp_path, processing_grant,
) -> None:
    from hashlib import sha256

    import test_in_progress_film_revision_pg as film
    from app.assets.models import AssetVersionReference
    from app.assets.source_use import SourceUseService
    from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
    from app.config import clear_settings_cache, get_settings
    from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key, film_media_key
    from app.production import timeline_renderer
    from app.runtime.scheduler import RedisStreamPublisher
    from app.storage import minio_store
    from app.workers import director, jobs
    from tests.fixtures.film_narration import institutional_narration_proposal, seed_narration_still
    from tests.fixtures.institution_narration import SEGMENTS, speech_wav, verify_artifacts

    monkeypatch.setenv("REDIS_URL", "redis://redis-quality:6379/14")
    clear_settings_cache()
    network = AsyncMock(side_effect=AssertionError("unmocked HTTP transport"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers, json={
            "workspace_id": str(http_agent.workspace_id),
            "name": "古城灯会合成旁白试片",
            "aspect_ratio": "16:9", "work_type": "animation_promo",
            "creative_goal": "用获准的静图和中文旁白制作本地试片", "audience": "隔离技术验收",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    store = minio_store.MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    real_render = get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: real_render)
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        assert not project.allow_external_cloud
        db.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Synthetic local film",
            created_by=actor.id, updated_by=actor.id,
            bindings={"planning.script": {"model_id": agent_destinations[1][1]["model_id"],
                                         "enabled": True}},
        ))
        await db.flush()
        speech_config = await seed_local_narrator(db, project, actor)
        visual = await seed_narration_still(db, project, actor, store)
        reference = await db.get(AssetVersionReference, UUID(visual["asset_version_reference_id"]))
        assert reference is not None
        source_artifact = reference.artifact_id
        if processing_grant:
            # Only the fabricated test PNG receives this explicit SourceUse.
            # The project remains local-only and no actual external operation is possible.
            await SourceUseService(db, actor=actor, project=project).declare(
                artifact_id=source_artifact,
                allowed_uses=["creation", "export", "external_processing"],
                statement="隔离合成图：明确允许模型处理；仅执行本地替身",
                request_key="synthetic-narration-model-processing",
            )
        source_snapshot = {
            source.id: (source.content_hash, set(source.allowed_uses))
            for source in await db.scalars(select(SourceUseRevision).where(
                SourceUseRevision.project_id == project.id,
            ))
        }
        if not processing_grant:
            assert {use for _, uses in source_snapshot.values() for use in uses} == {
                "creation", "export",
            }
        await db.commit()

    assert speech_config.binding_id is not None
    assert speech_config.destination_revision_id is not None
    spoken = []

    async def fake_speech(request):
        wire = json.loads(request.content)
        assert wire["voice"] == "v1"
        key, data = speech_wav(wire["input"])
        spoken.append(key)
        return httpx.Response(200, content=data, headers={"Content-Type": "audio/wav"})

    adapter = build_voice_model_adapter(
        speech_config, base_url=SPEECH_ORIGIN, api_key="synthetic",
        transport=httpx.MockTransport(fake_speech),
    )
    voice_calls = AsyncMock(return_value=adapter)
    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", voice_calls)

    upstream_calls = []

    async def script_upstream(request):
        last = json.loads(request.content)["messages"][-1]
        upstream_calls.append(last)
        assert len(upstream_calls) <= 3, "A proposal or stale scope must stop the model loop"
        if last["role"] == "user":
            return _chat_tool(request, "film_materials_list", {})
        receipt = json.loads(last["content"])
        if last["tool_call_id"] == "film_materials_list":
            assert receipt["ok"] is True
            [still] = receipt["data"]["items"]
            assert still["source"] == visual and still["media_kind"] == "image"
            return _chat_tool(request, "voice_capabilities", {})
        if last["tool_call_id"] == "voice_capabilities":
            assert receipt["ok"] is True and receipt["data"]["status"] == "configured"
            capability = receipt["data"]
            assert capability["binding_id"] == str(speech_config.binding_id)
            assert capability["default_voice"] == "v1"
            payload = institutional_narration_proposal(
                visual, voice_binding=UUID(capability["binding_id"]),
            )
            return _chat_tool(request, "project_delivery_plan_propose", payload)
        raise AssertionError("Unexpected additional request after the proposal tool")

    agent.chat.handle = script_upstream
    thread = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread, {
        "intent": "create_goal", "request_key": "actual-independent-promo-narration",
        "content": "用获准静图和两段中文旁白介绍合成古城灯会，不要角色。"
        + "\n".join(f"{item.source_kind}：{item.source_content}\n{item.text}" for item in SEGMENTS),
    })
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert turn["status"] == ("completed" if processing_grant else "stale"), (
        await _turn_failure(agent, turn)
    )
    assert turn["model_calls"] == len(upstream_calls) == 3
    voice_calls.assert_not_called()
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        for model in (Episode, Shot, ScriptDocument, NodeRun):
            assert await db.scalar(select(model.id).where(
                model.project_id == agent.project_id,
            ).limit(1)) is None
        assert list(await db.scalars(select(Asset.kind).where(
            Asset.project_id == agent.project_id,
        ))) == ["image"]
    if not processing_grant:
        assert turn["stop_reason"] == "context_stale"
        assert turn["master_run_id"] and turn["plan_id"] is None and spoken == []
        assert turn["proposal_ids"] == [] and turn["assistant_message_id"] is None
        halt = turn["halt_receipt"]
        assert halt["phase"] == "tools" and halt["reason"] == "context_stale"
        assert halt["retry_class"] == "none" and not halt["can_resume"]
        assert halt["next_step"] == "请先核对资料版本和本次用途许可，再重新发起。"
        async with agent.factory() as db:
            _, project = await _agent_scope(agent, db)
            [denial] = await db.scalars(select(DirectorToolCall).where(
                DirectorToolCall.project_id == project.id,
                DirectorToolCall.turn_id == UUID(turn["turn_id"]),
                DirectorToolCall.tool_name == "project_delivery_plan_propose",
            ))
            assert denial.status == "completed"
            assert denial.result["ok"] is False and denial.result["data"] is None
            assert denial.result["error"] == {
                "code": "ContextStale",
                "message": "A referenced object changed; refresh context.",
                "recoverable": False,
                "retry_class": "refresh_context",
                "details": {},
            }
            for model in (DirectorMasterRunPlan, DirectorProposal):
                assert await db.scalar(select(model.id).where(
                    model.project_id == project.id,
                ).limit(1)) is None, model.__name__
            assert await db.scalar(select(ProviderOperation.id).join(
                NodeRun, NodeRun.id == ProviderOperation.node_run_id,
            ).where(NodeRun.project_id == project.id).limit(1)) is None
            assert list(await db.scalars(select(Artifact.artifact_type).where(
                Artifact.project_id == project.id,
            ))) == ["image"]
            assert not project.allow_external_cloud
            assert {
                source.id: (source.content_hash, set(source.allowed_uses))
                for source in await db.scalars(select(SourceUseRevision).where(
                    SourceUseRevision.project_id == project.id,
                ))
            } == source_snapshot
        network.assert_not_called()
        return

    publisher = RedisStreamPublisher(get_settings().redis_url)
    try:
        world = film.RevisionWorld(
            agent, UUID(visual["asset_id"]), thread, {}, UUID(turn["master_run_id"]), "",
            film.MediaTransport(agent, b"", [], "completed"), publisher,
        )
        assert turn["plan_id"] and turn["model_calls"] == 3
        plan = await film._plan(world, turn["plan_id"])
        assert plan["decision_status"] == "pending"
        [episode] = plan["complete_film"]["episodes"]
        assert plan["complete_film"]["new_provider_calls"] == 2
        assert all(
            episode["generation_facts"][item.key]["egress"]["actual_processing_location"] == "local"
            and episode["generation_facts"][item.key]["narration_scope"]["text_hash"]
            == sha256(item.text.encode()).hexdigest() for item in SEGMENTS
        )
        applied = await film._apply(world, plan)
        assert applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]]
        flow_ids = await film._flows(world, plan["id"])
        replay = await film._apply(world, plan)
        assert replay.status_code == 200 and replay.json() == applied.json()
        assert await film._flows(world, plan["id"]) == flow_ids and spoken == []

        episode_key = film_episode_key(1)

        async def has_delivery(steps):
            return film._receipt(steps, episode_key, "deliver") is not None

        steps = await film._drain(world, plan["id"], set(flow_ids), has_delivery)
        adopted = film._receipt(steps, STORY_FLOW_KEY, "apply_story")["episodes"]["1"]
        delivered = film._receipt(steps, episode_key, "deliver")
        assert len(spoken) == 2 and set(spoken) == {item.key for item in SEGMENTS}
        for item in SEGMENTS:
            receipt = film._receipt(steps, film_media_key(1, item.key), "adopt_media")
            voice = receipt["voice_selection"]
            assert "shot_id" not in voice
            assert voice["narration_target"]["episode_id"] == adopted["episode_id"]
            assert voice["narration_target"]["script_document_id"] == adopted["script_document_id"]
            assert voice["narration_target"]["approval"]["text_hash"] == (
                adopted["narration_segments"][item.key]
            )
            async with agent.factory() as db:
                await _agent_scope(agent, db)
                # The licensed input is part of the durable derivative source closure.
                assert await db.scalar(select(ArtifactSourceUse.id).join(
                    SourceUseSubject, SourceUseSubject.id == ArtifactSourceUse.source_subject_id,
                ).where(
                    ArtifactSourceUse.artifact_id == UUID(voice["artifact_id"]),
                    SourceUseSubject.artifact_id == source_artifact,
                )) is not None
        await film._export_files(world, delivered, tmp_path, "narration", SEGMENTS[0].text)
        verify_artifacts(tmp_path / "narration.mp4", tmp_path / "narration.srt")
        for identity in flow_ids.values():
            await director.execute_business_flow({}, str(identity))
        assert len(spoken) == 2 and (await film._goal(world))["status"] == "succeeded"
        async with agent.factory() as db:
            _, project = await _agent_scope(agent, db)
            assert not project.allow_external_cloud
            assert list(await db.scalars(select(Asset.kind).where(
                Asset.project_id == agent.project_id,
            ))) == ["image"]
            assert list(await db.scalars(select(Shot.dialogue).where(
                Shot.project_id == agent.project_id,
            ))) == [""]
            assert list(await db.scalars(select(ProviderOperation.operation_kind).join(
                NodeRun,
            ).where(NodeRun.project_id == agent.project_id).order_by(
                ProviderOperation.operation_kind,
            ))) == ["final_film.compose", "voice.generate", "voice.generate"]
    finally:
        await publisher.close()
        network.assert_not_called()
