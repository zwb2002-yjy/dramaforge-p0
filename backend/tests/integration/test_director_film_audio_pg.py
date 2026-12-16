"""A Director plan keeps a selected licensed soundtrack through Save and Export."""

import array
import json
import subprocess
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import test_in_progress_film_revision_pg as film
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import AssetVersionReference
from app.assets.source_use import SourceUseService
from app.config import clear_settings_cache, get_settings
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmEpisodeInput,
    film_episode_key,
    freeze_timeline,
)
from app.editing.timeline_schema import ClipSource
from app.production import timeline_renderer
from app.production.film_port import FilmProduction
from app.providers.model_profiles.orm import ProductionModelProfile
from app.runtime.scheduler import RedisStreamPublisher
from app.storage import minio_store
from app.workers import director, jobs
from app.workers.complete_film import _source_observations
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
from tests.fixtures.research_formal_story import _chat_tool, _licensed_still

CAPTION = "沿河赏灯，听水声与灯会的故事。"
STORY = (
    "# Episode 1 — 水巷灯会\n## Scene 1 — 水巷 / night\n"
    f"### Shot 1 — wide\nVisual: 蓝色灯影映水。\nDialogue: {CAPTION}\nDuration: 2"
)
EPISODE = film_episode_key(1)


async def _audio(db, actor, project, store, path):
    film._ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1.5", path,
    )
    stored = await store.put_file(
        object_key=f"projects/{project.id}/audio-film/tone.wav", path=path, mime_type="audio/wav",
    )
    artifact = film.Artifact(
        project_id=project.id, artifact_type="audio", storage_state="available",
        mime_type="audio/wav", content_hash=stored.content_hash, byte_size=stored.byte_size,
        object_key=stored.object_key, duration_seconds=1.5,
    )
    db.add(artifact)
    await db.flush()
    await SourceUseService(db, actor=actor, project=project).declare(
        artifact_id=artifact.id, allowed_uses=["creation", "export", "external_processing"],
        statement="合成音轨用于隔离导演方案与本地导出", request_key="allow-audio",
    )
    adopted = await AssetFromArtifactService(db).create_with_receipt(
        project_id=project.id, actor=actor, request_key="adopt-audio",
        request=AssetFromArtifactRequest(kind="audio", name="已确认音轨", artifact_id=artifact.id),
    )
    [reference] = await db.scalars(select(AssetVersionReference).where(
        AssetVersionReference.asset_version_id == adopted.asset_version_id,
    ))
    return {
        "kind": "asset_version", "asset_id": str(adopted.asset_id),
        "asset_version_id": str(adopted.asset_version_id),
        "asset_version_reference_id": str(reference.id),
    }, artifact


@pytest.fixture
async def audio_film(http_agent, agent_destinations, formal_checkpoint, monkeypatch, tmp_path):
    monkeypatch.setenv("REDIS_URL", "redis://redis-quality:6379/14")
    clear_settings_cache()
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers,
        json={
            "workspace_id": str(http_agent.workspace_id), "name": f"Audio-{uuid4().hex[:8]}",
            "aspect_ratio": "16:9", "work_type": "animation_promo",
            "creative_goal": "使用已确认的音轨制作灯会试片", "audience": "测试观众",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    network = AsyncMock(side_effect=AssertionError("audio plan used an unmocked model transport"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    store = minio_store.MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    settings = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: settings)
    async with agent.factory() as db:
        await _agent_scope(http_agent, db)
        [profile] = await db.scalars(select(ProductionModelProfile).where(
            ProductionModelProfile.project_id == http_agent.project_id,
        ))
        actor, project = await _agent_scope(agent, db)
        project.allow_external_cloud = True
        db.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Audio Director",
            created_by=actor.id, updated_by=actor.id, bindings=profile.bindings,
        ))
        visual = await _licensed_still(db, actor, project, store)
        ref = await db.get(AssetVersionReference, UUID(visual["asset_version_reference_id"]))
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=ref.artifact_id, allowed_uses=["creation", "export", "external_processing"],
            statement="合成静图用于隔离导演方案与本地导出", request_key="allow-visual",
        )
        audio, artifact = await _audio(db, actor, project, store, tmp_path / "tone.wav")
        await db.commit()
    publisher = RedisStreamPublisher(get_settings().redis_url)
    try:
        yield agent, visual, audio, artifact, publisher
    finally:
        await publisher.close()
        network.assert_not_called()


@pytest.mark.parametrize("revoked_use", [None, "creation", "export"])
async def test_selected_audio_is_frozen_and_delivered_or_rejected_after_revocation(
    audio_film, revoked_use, tmp_path,
):
    agent, visual, audio, artifact, publisher = audio_film
    requests = []

    async def upstream(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return _chat_tool(request, "film_materials_list", {})
        receipt = json.loads(requests[-1]["messages"][-1]["content"])
        assert receipt["ok"] is True, receipt
        sources = {item["media_kind"]: item["source"] for item in receipt["data"]["items"]}
        assert sources == {"image": visual, "audio": audio}
        return _chat_tool(request, "project_delivery_plan_propose", {
            "complete_film": {"title": "带音轨的灯会试片", "episodes": [{
                "episode_number": 1, "title": "灯会", "story_markdown": STORY,
                "clips": [{"source": visual, "audio_source": audio, "duration_seconds": 2,
                           "subtitle": CAPTION}],
            }]}, "max_provider_calls": 0,
        })

    agent.chat.handle = upstream
    thread = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread, {
        "intent": "create_goal", "request_key": "audio-film",
        "content": "使用已确认音轨和静图制作带字幕成片，生成次数为零。",
    })
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert turn["status"] == "completed", await _turn_failure(agent, turn)
    assert turn["model_calls"] == 2 and turn["plan_id"]
    world = film.RevisionWorld(
        agent, UUID(visual["asset_id"]), thread, {}, UUID(turn["master_run_id"]), STORY,
        film.MediaTransport(agent, b"", [], "completed"), publisher,
    )
    plan = world.original_plan = await film._plan(world, turn["plan_id"])
    [episode] = plan["complete_film"]["episodes"]
    [sound] = [fact for fact in episode["source_facts"] if fact.get("role") == "audio"]
    assert sound["artifact_id"] == str(artifact.id)
    assert sound["artifact_hash"] == artifact.content_hash and sound["media_kind"] == "audio"
    assert episode["clips"][0]["audio_source"] == ClipSource.model_validate(audio).model_dump(
        mode="json",
    )
    assert plan["complete_film"]["max_provider_calls"] == 0

    # The same exact audio can be frozen before a future visual generation slot exists.
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        generated = CompleteFilmEpisodeInput.model_validate({
            "episode_number": 1, "title": "灯会", "story_markdown": STORY,
            "clips": [{"source": {"kind": "generated_media", "generation_key": "frame"},
                       "audio_source": audio, "duration_seconds": 2, "subtitle": CAPTION}],
            "generations": [{
                "key": "frame", "draft_shot": {"scene_number": 1, "shot_number": 1},
                "selection_rule": "approved_plan_technical_selection_v1",
                "execution": {"stage": "image_keyframe", "mode_id": "text_to_image",
                              "prompt": "蓝色灯影映水。", "requested_binding_id": str(uuid4()),
                              "output": {"aspect_ratio": "16:9"}},
            }],
        })
        frozen = await freeze_timeline(
            db, project_id=project.id, actor=actor, film=generated, production=FilmProduction(db),
        )
        [observed] = _source_observations(frozen, allow_generated_slot=True)
        assert observed[2:4] == (str(artifact.id), artifact.content_hash)
        await db.rollback()

    if revoked_use:
        async with agent.factory() as db:
            actor, project = await _agent_scope(agent, db)
            await SourceUseService(db, actor=actor, project=project).declare(
                artifact_id=artifact.id,
                allowed_uses=[use for use in ["creation", "export", "external_processing"]
                              if use != revoked_use],
                statement="撤回已选音轨的一项许可", request_key="revoke-audio",
            )
            await db.commit()
        response = await film._apply(world, plan)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["accepted"] == [] and result["rejected"] == []
        [failed] = result["failed"]
        assert failed["item_id"] == plan["decision_ref"]
        # The inventory receipt or Editing's source verifier can observe the
        # withdrawal first. Both must reject it before any plan writes occur.
        assert failed["code"] in {"CONTEXT_STALE", "SOURCE_USE_BLOCKED"}
        assert not await film._flows(world, plan["id"])
        state = await film._state(world)
        assert not state["documents"] and not state["renders"]
        return

    applied = await film._apply(world, plan)
    assert applied.status_code == 200, applied.text

    async def delivered(steps):
        return film._receipt(steps, EPISODE, "deliver") is not None

    steps = await film._drain(world, plan["id"], {STORY_FLOW_KEY, EPISODE}, delivered)
    receipt = film._receipt(steps, EPISODE, "deliver")
    await film._export_files(world, receipt, tmp_path, "audio-film", CAPTION)
    assert (await film._goal(world))["status"] == "succeeded"
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(tmp_path / "audio-film.mp4"),
         "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    )
    samples = array.array("h", decoded.stdout)
    assert len(samples) >= 30000 and max(abs(sample) for sample in samples[:16000]) > 2000
    assert max(abs(sample) for sample in samples[28000:31000]) < 600
    assert world.media.media_calls == [] and not agent.chat.fixture_errors
