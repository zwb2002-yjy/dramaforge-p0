"""A two-speaker comic with pinned synthetic takes and a captioned still-image export."""

import json
import os
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import test_in_progress_film_revision_pg as film
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import Asset, AssetVersion, AssetVersionReference, ScriptDocument, Shot
from app.assets.source_use import SourceUseService
from app.config import clear_settings_cache, get_settings
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key
from app.director.workflows.character_participation import (
    DialogueRole,
    ShotCharacterParticipation,
    ShotParticipationPlan,
    participation_director_state,
)
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.shot_pipeline import SHOT_PIPELINE_TEMPLATE_KEY, shot_pipeline_definition
from app.production import timeline_renderer
from app.production.service import GraphService
from app.providers.model_profiles.orm import ProductionModelProfile
from app.runtime.scheduler import RedisStreamPublisher
from app.storage import minio_store
from app.workers import director, jobs
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from tests.fixtures.director_http_pg import (
    _accept,
    _agent_scope,
    _execute,
    _open_thread,
    _settle,
    _turn_failure,
)
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import formal_checkpoint as formal_checkpoint
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.private_edit_media import write_private_edit_media
from tests.fixtures.research_formal_story import _chat_text, _chat_tool

LEAVE = "阿岚独自离开"
STAY = "两人留下守桥"
VETO = f"记住，否决{LEAVE}，改选{STAY}。"
NAMES = ("小舟", "阿岚")
FIRST = "阿岚，你还走吗？"
ORIGINAL = "我留下，和你一起守桥。"
REVISED = "我不走了，咱们一起守桥。"
STORY = (
    f"# Episode 1 — 守桥\n{STAY}。\n## Scene 1 — 石桥 / night\n"
    f"### Shot 1 — medium\nVisual: 小舟追到桥头。\nDialogue: {FIRST}\nDuration: 2\n"
    f"### Shot 2 — medium\nVisual: 阿岚放下行囊。\nDialogue: {ORIGINAL}\nDuration: 2"
)
EPISODE = film_episode_key(1)


async def _artifact(db, project, store, path, key):
    kind, mime = {
        ".png": ("image", "image/png"),
        ".mp4": ("video", "video/mp4"),
        ".wav": ("audio", "audio/wav"),
    }[path.suffix]
    stored = await store.put_file(
        object_key=f"projects/{project.id}/comic/{key}{path.suffix}", path=path, mime_type=mime,
    )
    row = Artifact(
        project_id=project.id, artifact_type=kind, storage_state="available", mime_type=mime,
        object_key=stored.object_key, content_hash=stored.content_hash, byte_size=stored.byte_size,
        width=160 if kind != "audio" else None, height=90 if kind != "audio" else None,
    )
    db.add(row)
    await db.flush()
    return row


async def _character(db, actor, project, store, path, name):
    image = await _artifact(db, project, store, path, path.stem)
    await SourceUseService(db, actor=actor, project=project).declare(
        artifact_id=image.id, allowed_uses=["creation", "export"],
        statement="合成角色色卡用于单集试片", request_key=f"allow-{path.stem}",
    )
    adopted = await AssetFromArtifactService(db).create_with_receipt(
        project_id=project.id, actor=actor, request_key=f"cast-{path.stem}",
        request=AssetFromArtifactRequest(
            kind="character", name=name, artifact_id=image.id, reference_role="front_face",
        ),
    )
    [ref] = await db.scalars(select(AssetVersionReference).where(
        AssetVersionReference.asset_version_id == adopted.asset_version_id,
    ))
    assert ref.artifact_id == image.id
    return {
        "kind": "asset_version", "asset_id": str(adopted.asset_id),
        "asset_version_id": str(adopted.asset_version_id),
        "asset_version_reference_id": str(ref.id),
    }


@pytest.fixture
async def comic(http_agent, agent_destinations, formal_checkpoint, monkeypatch, tmp_path):
    if os.environ.get("TEST_DIRECTOR_REDIS_URL") not in {
        "redis://redis-quality:6379/0", "redis://redis-quality:6379/14",
    }:
        pytest.fail("single comic requires the isolated quality Redis", pytrace=False)
    monkeypatch.setenv("REDIS_URL", "redis://redis-quality:6379/14")
    clear_settings_cache()
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers,
        json={
            "workspace_id": str(http_agent.workspace_id), "name": f"守桥-{uuid4().hex[:8]}",
            "aspect_ratio": "16:9", "work_type": "single_comic", "planned_episode_count": 1,
            "creative_goal": "小舟追上准备离开的阿岚", "audience": "试片观众",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    # The inherited Agent fixture injects MockTransport for text and management.
    # Fail closed if a regression tries to contact any real HTTP model endpoint.
    network = AsyncMock(side_effect=AssertionError("comic attempted unmocked HTTP"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", network)
    store = minio_store.MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    settings = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: settings)
    files = await write_private_edit_media(tmp_path)
    async with agent.factory() as db:
        await _agent_scope(http_agent, db)
        [profile] = await db.scalars(select(ProductionModelProfile).where(
            ProductionModelProfile.project_id == http_agent.project_id,
        ))
        actor, project = await _agent_scope(agent, db)
        project.allow_external_cloud = True
        db.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Comic Director",
            created_by=actor.id, updated_by=actor.id, bindings=profile.bindings,
        ))
        cast = [
            await _character(db, actor, project, store, files[color], name)
            for name, color in zip(NAMES, ("red.png", "green.png"), strict=True)
        ]
        await db.commit()
    publisher = RedisStreamPublisher(get_settings().redis_url)
    try:
        yield agent, cast, store, files, publisher
    finally:
        await publisher.close()
        network.assert_not_called()


async def _turn(agent, thread, body):
    accepted = await _accept(agent, thread, body)
    result = (await _settle(agent, thread, accepted))["turn"]
    assert result["status"] == "completed", await _turn_failure(agent, result)
    return result


async def _messages(agent, thread):
    response = await agent.client.get(f"{agent.threads_path}/{thread}")
    assert response.status_code == 200, response.text
    return response.json()["messages"]


async def _choose_ending(agent, thread):
    question = "独行能留下悬念，一起守桥能回应小舟的挽留。你更喜欢哪个结局？"
    replies = [
        {"answer": question, "question": {"options": [LEAVE, STAY]}},
        {"answer": f"先考虑{LEAVE}。"},
        {
            "answer": f"改用{STAY}。",
            "memory_update": {"version": 1, "items": [{
                "kind": "rejection", "evidence": [{"source": "current_user", "quote": VETO}],
            }]},
        },
    ]

    async def discuss(request):
        agent.chat.requests.append(json.loads(request.content))
        reply = {"protocol": "dramaforge_reply_v1", **replies.pop(0)}
        return _chat_text(request, json.dumps(reply))

    agent.chat.handle = discuss
    asked = await _turn(agent, thread, {"content": "比较两种结局。", "request_key": "endings"})
    message = (await _messages(agent, thread))[-1]
    assert message["id"] == asked["assistant_message_id"] and message["content"] == question
    assert message["question"]["options"] == [LEAVE, STAY]
    old = {"content": LEAVE, "request_key": "first-choice", "question_message_id": message["id"]}
    first = await _turn(agent, thread, old)
    changed = await _turn(agent, thread, {
        "content": VETO, "request_key": "change-ending", "memory_scope": "project",
    })
    assert changed["memory_status"] == "updated"
    assert not replies
    for turn in (asked, first, changed):
        assert turn["model_calls"] == 1 and turn["tool_calls"] == 0
        assert not turn["proposal_ids"] and turn["master_run_id"] is None
    return old, first["turn_id"]


def _check_veto(messages):
    contexts = [json.loads(row["content"]) for row in messages
                if row["role"] == "system" and row["content"].startswith("{")]
    memory = next(row["conversation_memory"] for row in contexts if "conversation_memory" in row)
    assert any(item["kind"] == "rejection" and item["quotes"] == [VETO] for item in memory["items"])


async def _start(agent, thread, cast, publisher):
    async def propose(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        _check_veto(body["messages"])
        draft = {"title": "守桥", "episodes": [{
            "episode_number": 1, "title": "守桥", "story_markdown": STORY,
            "clips": [
                {"source": source, "duration_seconds": 2, "subtitle": line}
                for source, line in zip(cast, (FIRST, ORIGINAL), strict=True)
            ],
        }]}
        return _chat_tool(request, "project_delivery_plan_propose", {
            "complete_film": draft, "max_provider_calls": 0,
        })

    agent.chat.handle = propose
    result = await _turn(agent, thread, {
        "content": "按刚才改选的结局，用已有角色色卡做单集漫剧。",
        "request_key": "make-comic", "intent": "create_goal",
    })
    assert result["model_calls"] == 1 and result["plan_id"], await _turn_failure(agent, result)
    world = film.RevisionWorld(
        agent, UUID(cast[0]["asset_id"]), thread, {}, UUID(result["master_run_id"]), STORY,
        film.MediaTransport(agent, b"", [], "completed"), publisher,
    )
    plan = world.original_plan = await film._plan(world, result["plan_id"])
    assert plan["decision_status"] == "pending" and plan["complete_film"]["max_provider_calls"] == 0
    before = await film._state(world)
    assert not before["episodes"] and not before["documents"]
    assert not await film._flows(world, plan["id"])
    applied = await film._apply(world, plan)
    assert applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]]
    flows = await film._flows(world, plan["id"])
    assert set(flows) == {STORY_FLOW_KEY, EPISODE}
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    steps = await film._steps(world, plan["id"])
    story = film._receipt(steps, STORY_FLOW_KEY, "apply_story")
    assert story and not film._receipt(steps, EPISODE, "deliver"), film._status_evidence(steps)
    assert set(story["episodes"]) == {"1"}
    return world


async def _pin_tracks(world, cast, store, files):
    """Existing animatic inputs. The tones stand for distinct previously dubbed takes."""
    async with world.agent.factory() as db:
        owner, project = await _agent_scope(world.agent, db)
        shots = list(await db.scalars(select(Shot).where(
            Shot.project_id == project.id,
        ).order_by(Shot.shot_number)))
        assert [shot.dialogue for shot in shots] == [FIRST, ORIGINAL]
        assert shots[0].scene_id == shots[1].scene_id
        runs = set()
        tracks = []
        for i, shot in enumerate(shots):
            participation = ShotParticipationPlan(participations=[
                ShotCharacterParticipation(
                    asset_id=source["asset_id"], asset_version_id=source["asset_version_id"],
                    identity_reference_ids=[source["asset_version_reference_id"]],
                    dialogue_role=DialogueRole.SPEAKING if index == i else DialogueRole.LISTENING,
                ) for index, source in enumerate(cast)
            ])
            shot.director_state = {
                **shot.director_state, **participation_director_state(participation),
            }
            graph = await GraphService(db).create_graph(
                project_id=project.id, scope_type="shot", scope_entity_id=shot.id,
                template_key=SHOT_PIPELINE_TEMPLATE_KEY, created_by=owner.id,
                definition=shot_pipeline_definition(),
            )
            graph_nodes = await GraphService(db).materialize_definition(
                version_id=graph.current_version_id,
            )
            portrait = files[("red.png", "green.png")[i]]
            video = portrait.with_suffix(".mp4")
            audio = files["alternate.wav"] if i == 0 else portrait.with_suffix(".wav")
            combined = portrait.with_name(f"take-{i}.mp4")
            if i:
                film._ffmpeg(
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1.5", audio,
                )
            film._ffmpeg(
                "-loop", "1", "-i", portrait, "-t", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264",
                video,
            )
            film._ffmpeg("-i", video, "-i", audio, "-c:v", "copy", "-c:a", "aac", combined)
            inputs = {}
            for key, file in (("video", video), ("voice", audio), ("composite", combined)):
                artifact = await _artifact(db, project, store, file, f"{key}-{i}")
                snapshot = {"shot_id": str(shot.id), "node_key": key, "execution_branch": "formal"}
                if key == "voice":
                    snapshot.update(
                        dialogue=shot.dialogue, voice_execution={"engine": "voice_model"},
                    )
                if key == "composite":
                    snapshot.update(dialogue=shot.dialogue, media_inputs=inputs)
                run = NodeRun(
                    project_id=project.id, graph_version_id=graph.current_version_id,
                    graph_node_id=graph_nodes.nodes[key].id, created_by=owner.id,
                    attempt_no=1, status="completed", result_artifact_id=artifact.id,
                    idempotency_key=f"comic-{shot.id}-{key}", input_snapshot=snapshot,
                    input_hash=sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest(),
                )
                db.add(run)
                await db.flush()
                runs.add(run.id)
                artifact.produced_by_run_id = run.id
                if key == "composite":
                    shot.formal_composite_artifact_id = artifact.id
                else:
                    inputs[key] = {
                        "source_node_run_id": str(run.id), "artifact_id": str(artifact.id),
                        "content_hash": artifact.content_hash,
                    }
            shot.formal_video_artifact_id = UUID(inputs["video"]["artifact_id"])
            tracks.append({
                "status": "available",
                "artifact_id": inputs["voice"]["artifact_id"],
                "content_hash": inputs["voice"]["content_hash"],
                "voice_run_id": inputs["voice"]["source_node_run_id"],
                "video_artifact_id": inputs["video"]["artifact_id"],
                "composite_artifact_id": str(shot.formal_composite_artifact_id),
            })
        await db.commit()
        return [shot.id for shot in shots], runs, tracks


async def _tracks(world, ids):
    result = []
    for shot_id in ids:
        response = await world.agent.client.get(
            f"{world.project_path}/shots/{shot_id}/dialogue-track"
        )
        assert response.status_code == 200, response.text
        result.append(response.json())
    return result


async def _pinned_media(world, track):
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        rows = []
        for key in ("artifact_id", "video_artifact_id", "composite_artifact_id"):
            artifact = await db.get(Artifact, UUID(track[key]))
            assert artifact is not None and artifact.project_id == world.agent.project_id
            assert artifact.deleted_at is None and artifact.storage_state == "available"
            run = await db.get(NodeRun, artifact.produced_by_run_id)
            assert run is not None and run.status == "completed"
            assert run.result_artifact_id == artifact.id
            rows.append((
                artifact.id, artifact.content_hash, artifact.byte_size, run.id,
                run.input_hash, run.input_snapshot,
            ))
        return rows


async def _check_story(world, ids, cast, tracks, last, document_id):
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        document = await db.get(ScriptDocument, document_id)
        assert STAY in document.raw_text and LEAVE not in document.raw_text
        if last != ORIGINAL:
            assert ORIGINAL not in document.raw_text
        actual = []
        for shot_id, source, track in zip(ids, cast, tracks, strict=True):
            shot = await db.get(Shot, shot_id)
            assert str(shot.formal_video_artifact_id) == track["video_artifact_id"]
            assert str(shot.formal_composite_artifact_id) == track["composite_artifact_id"]
            roles = shot.director_state["production_participations"]
            assert {role["asset_id"]: role["asset_version_id"] for role in roles} == {
                member["asset_id"]: member["asset_version_id"] for member in cast
            }
            [speaker] = [role for role in roles if role["dialogue_role"] == "speaking"]
            assert speaker["asset_id"] == source["asset_id"]
            assert speaker["asset_version_id"] == source["asset_version_id"]
            assert speaker["identity_reference_ids"] == [source["asset_version_reference_id"]]
            role = await db.get(Asset, UUID(speaker["asset_id"]))
            version = await db.get(AssetVersion, UUID(speaker["asset_version_id"]))
            assert role.kind == "character" and role.current_version_id == version.id
            assert version.asset_id == role.id and version.status == "formal"
            assert shot.dialogue in document.raw_text
            actual.append((shot.shot_number, role.name, shot.dialogue))
        assert actual == [(1, "小舟", FIRST), (2, "阿岚", last)]


async def _revision(world, shot_id):
    await film._command(world, "pause")
    goal = await film._goal(world)
    assert goal["status"] == "paused" and goal["current_plan_id"] == world.original_plan["id"]
    base = {
        "kind": "accepted", "plan_id": world.original_plan["id"],
        "plan_revision": world.original_plan["revision"],
        "plan_hash": world.original_plan["plan_hash"],
        "run_revision": goal["revision"],
    }
    shot = {}

    async def revise(request):
        body = json.loads(request.content)
        world.agent.chat.requests.append(body)
        messages = body["messages"]
        last = messages[-1]
        if last["role"] == "user":
            _check_veto(messages)
            return film._tool_reply(request, "shot_get", {"shot_id": str(shot_id)}, "line")
        receipt = json.loads(last["content"])
        assert receipt["ok"], receipt
        if last["tool_call_id"] == "line":
            shot.update(receipt["data"])
            assert shot["id"] == str(shot_id) and shot["dialogue"] == ORIGINAL
            return film._tool_reply(request, "project_film_plan_section_get", {
                "base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 1,
            }, "caption")
        assert last["tool_call_id"] == "caption"
        [item] = receipt["data"]["items"]
        clip = json.loads(item["fragment"])
        assert item["ordinal"] == 1 and clip["subtitle"] == ORIGINAL
        changes = [
            {
                "kind": "update_formal_story", "episode_number": 1,
                "update": {
                    "before": shot["formal_story_member"],
                    "after": {
                        "kind": "shot", "dialogue": REVISED,
                        "visual_description": shot["visual_description"],
                        "image_prompt": shot["image_prompt"], "video_prompt": shot["video_prompt"],
                    },
                },
            },
            {
                "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 1,
                "expected_hash": item["item_hash"], "clip": {**clip, "subtitle": REVISED},
            },
        ]
        return _chat_tool(request, "project_delivery_plan_propose", {
            "revision": {"base": base, "changes": changes, "max_total_provider_calls": 0},
            "max_provider_calls": 0,
        })

    world.agent.chat.handle = revise
    request = {
        "intent": "revise_goal", "master_run_id": str(world.original_goal),
        "expected_run_revision": goal["revision"], "request_key": "change-one-line",
        "content": f"只把第二镜阿岚的对白改成‘{REVISED}’，同步字幕，保留画面。",
    }
    proposed = await _turn(world.agent, world.thread, request)
    assert proposed["model_calls"] == 3 and proposed["plan_id"], await _turn_failure(
        world.agent, proposed,
    )
    plan = await film._plan(world, proposed["plan_id"])
    assert plan["decision_status"] == "pending"
    diff = plan["film_revision"]
    assert diff["affected_generation_keys"] == {"1": []}
    assert diff["provider_calls"]["after_new"] == plan["complete_film"]["max_provider_calls"] == 0
    line, caption = diff["changes"]
    assert line["episode_number"] == caption["episode_number"] == 1
    assert line["kind"] == "update_formal_story" and line["story_entity_id"] == str(shot_id)
    assert caption["kind"] == "replace_clip" and caption["clip_ordinal"] == 1
    for side, text in (("before", ORIGINAL), ("after", REVISED)):
        assert json.loads(line[side]["summary"]) == {"dialogue": text}
        assert json.loads(caption[side]["summary"]) == {"字幕": text}
    [episode] = plan["complete_film"]["episodes"]
    [update] = episode["story_updates"]
    assert update["before"] == shot["formal_story_member"]
    assert update["after"] == {**update["before_text"], "dialogue": REVISED}
    [original] = world.original_plan["complete_film"]["episodes"]
    first, second = original["clips"]
    assert episode["clips"] == [first, {**second, "subtitle": REVISED}]
    assert episode["source_facts"] == original["source_facts"]
    return plan, request, proposed["turn_id"]


async def _check_work(agent, runs, render_id=None):
    """Count project runs and their operations, including queued or failed extra work."""
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        actual = set(await db.scalars(
            select(NodeRun.id).where(NodeRun.project_id == agent.project_id)
        ))
        operations = list(await db.scalars(select(ProviderOperation).join(NodeRun).where(
            NodeRun.project_id == agent.project_id,
        )))
        if render_id is None:
            assert actual == runs and not operations
            return
        assert actual == runs | {render_id}
        [operation] = operations
        assert operation.node_run_id == render_id and operation.status == "succeeded"
        assert operation.actual_provider == "local_ffmpeg"
        assert operation.operation_kind == "final_film.compose"


async def _reopen(world, old_choice, revision):
    agent = world.agent
    before = await _messages(agent, world.thread)
    model_calls = len(agent.chat.requests)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent.app), base_url=agent.client.base_url,
        cookies=agent.client.cookies, headers={"X-Workspace-Id": str(agent.workspace_id)},
    ) as client:
        reader = replace(agent, client=client)
        current = await client.get(reader.threads_path, params={
            "scope_type": "project", "scope_entity_id": str(agent.project_id),
        })
        assert current.status_code == 200 and current.json()["id"] == world.thread
        thread = current.json()["id"]
        messages = await _messages(reader, thread)
        assert messages == before
        user_messages = [m["content"] for m in messages if m["role"] == "user"]
        assert user_messages[1:3] == [LEAVE, VETO]
        assert user_messages[-1] == revision[0]["content"]
        # A late tap with a new key must fail. Transport retries with the original keys
        # must return the old receipts without publishing another assistant response.
        stale = await _accept(reader, thread, {
            **old_choice[0], "request_key": "late-choice",
        }, expected_status=409)
        assert stale["details"]["code"] == "DIRECTOR_QUESTION_STALE"
        assert stale["details"]["request_accepted"] is False
        for body, original_id in (old_choice, revision):
            replay = await _accept(reader, thread, body, expected_status=200)
            assert replay["turn_id"] == original_id
            await _execute(reader, original_id)
        assert await _messages(reader, thread) == before
        assert len(agent.chat.requests) == model_calls
        goals = await client.get(f"{world.project_path}/director/master-runs")
        assert goals.status_code == 200, goals.text
        [goal] = goals.json()["items"]
        assert goal["id"] == str(world.original_goal)
        plans = await client.get(f"{world.run_path}/plans")
        assert plans.status_code == 200, plans.text
        assert len(plans.json()) == 2


async def test_single_comic_reopens_with_veto_and_only_second_speaker_changed(comic, tmp_path):
    agent, cast, store, files, publisher = comic
    thread = await _open_thread(agent, project_scope=True)
    old_choice = await _choose_ending(agent, thread)
    await _check_work(agent, set())
    world = await _start(agent, thread, cast, publisher)
    await _check_work(agent, set())
    ids, existing, tracks = await _pin_tracks(world, cast, store, files)
    assert await _tracks(world, ids) == tracks
    assert len({track["content_hash"] for track in tracks}) == 2
    pinned_before = [await _pinned_media(world, track) for track in tracks]
    before = await film._state(world)
    [document] = before["documents"]
    await _check_story(world, ids, cast, tracks, ORIGINAL, document[0])
    assert set(before["episodes"]) == {1}
    assert not before["episodes"][1]["edits"] and not before["episodes"][1]["exports"]

    plan, request, turn_id = await _revision(world, ids[1])
    pending = await film._goal(world)
    assert pending["status"] == "paused" and pending["current_plan_id"] == world.original_plan["id"]
    assert not await film._flows(world, plan["id"])
    assert await film._state(world) == before
    assert await _tracks(world, ids) == tracks
    await _check_work(agent, existing)
    applied = await film._apply(world, plan, continue_after_apply=True)
    assert applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]]
    flows = await film._flows(world, plan["id"])
    assert set(flows) == {STORY_FLOW_KEY, EPISODE}
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    steps = await film._steps(world, plan["id"])
    story = film._receipt(steps, STORY_FLOW_KEY, "apply_story")
    assert story, film._status_evidence(steps)
    [change] = story["story_update_receipts"]
    assert change["after"]["shot_id"] == str(ids[1])
    assert change["after"]["version"] == change["before"]["version"] + 1
    updated = await film._state(world)
    original, revised = updated["documents"]
    assert original == document and revised[0] == UUID(story["document"]["script_document_id"])
    await _check_story(world, ids, cast, tracks, REVISED, revised[0])
    was, now = before["episodes"][1], updated["episodes"][1]
    assert was["episode"] == now["episode"] and was["scenes"] == now["scenes"]
    assert not now["edits"] and not now["exports"]
    old_shots = {row[0]: row for row in was["shots"]}
    current = {row[0]: row for row in now["shots"]}
    assert set(current) == set(old_shots) == set(ids)
    assert current[ids[0]] == old_shots[ids[0]]
    old = old_shots[ids[1]]
    assert current[ids[1]] == (old[0], old[1] + 1, *old[2:4], REVISED, *old[5:])
    retained, stale = await _tracks(world, ids)
    assert retained == tracks[0]
    assert stale == dict.fromkeys(tracks[1]) | {"status": "unavailable"}
    assert [await _pinned_media(world, track) for track in tracks] == pinned_before

    await _reopen(world, old_choice, (request, turn_id))
    assert (await film._goal(world))["current_plan_id"] == plan["id"]
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    assert await film._state(world) == updated
    replayed_steps = await film._steps(world, plan["id"])
    assert film._receipt(replayed_steps, STORY_FLOW_KEY, "apply_story") == story
    await _check_work(agent, existing)

    async def delivered(steps):
        return film._receipt(steps, EPISODE, "deliver") is not None

    finished = await film._drain(world, plan["id"], set(flows), delivered)
    receipt = film._receipt(finished, EPISODE, "deliver")
    assert receipt["episode_id"] == str(now["episode"][0])
    assert film._receipt(finished, EPISODE, "save_edit")
    assert film._receipt(finished, EPISODE, "queue_export")
    goal = await film._goal(world)
    assert goal["status"] == "succeeded" and goal["current_plan_id"] == plan["id"]
    await film._export_files(world, receipt, tmp_path, "comic", REVISED)
    assert (tmp_path / "comic.srt").read_text(encoding="utf-8").splitlines() == [
        "1", "00:00:00,000 --> 00:00:02,000", FIRST, "",
        "2", "00:00:02,000 --> 00:00:04,000", REVISED,
    ]
    final = await film._state(world)
    assert set(final["episodes"]) == {1} and final["documents"] == updated["documents"]
    episode = final["episodes"][1]
    assert episode["shots"] == now["shots"] and len(episode["exports"]) == 1
    [edit] = episode["edits"]
    for clip, source, line in zip(edit[2]["clips"], cast, (FIRST, REVISED), strict=True):
        assert {key: clip["source"][key] for key in source} == source
        assert clip["subtitle_enabled"] and clip["subtitle"] == line
        assert not clip.get("audio_id") and not clip.get("audio_source")
    assert await _tracks(world, ids) == [retained, stale]
    assert [await _pinned_media(world, track) for track in tracks] == pinned_before
    await _check_work(agent, existing, UUID(receipt["node_run_id"]))
    assert not agent.chat.fixture_errors
