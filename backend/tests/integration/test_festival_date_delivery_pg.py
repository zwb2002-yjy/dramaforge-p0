"""A corrected festival date survives discussion, formal story and caption-only redelivery."""

import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import test_in_progress_film_revision_pg as film
from app.assets.models import ScriptDocument
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.research_models import ResearchResultRevision
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
from app.config import clear_settings_cache, get_settings
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key
from app.director.master_run_models import DirectorMasterRunPlan
from app.execution.models import NodeRun, ProviderOperation
from app.production import timeline_renderer
from app.providers.model_profiles.orm import ProductionModelProfile
from app.runtime.scheduler import RedisStreamPublisher
from app.storage import minio_store
from app.workers import director, jobs
from pg_support import pytestmark as pytestmark
from PIL import Image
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
from tests.fixtures.research_formal_story import _chat_text, _chat_tool, _licensed_still

CORRECTION = "记住，日期以修订公告的正月十五为准，不能把初稿的正月十四写进成片。"
FOCUS = "家庭赏灯"
ARTISTIC = "灯影拟景是艺术创作。"
FIRST_CAPTION = "一家人沿水巷赏灯。"
DATE_CAPTION = "正月十五，古城灯会等你来。"
REVISED_CAPTION = "正月十五，欢迎一家人来古城赏灯。"
STORY = (
    "# Episode 1 — 灯会\n日期依据修订公告及用户纠正，灯会在正月十五举行。\n"
    f"{ARTISTIC}\n## Scene 1 — 水巷 / night\n"
    f"### Shot 1 — wide\nVisual: 灯影映水，一家人赏灯。\nDialogue: {FIRST_CAPTION}\nDuration: 2\n"
    f"### Shot 2 — wide\nVisual: 灯会邀请片尾。\nDialogue: {DATE_CAPTION}\nDuration: 2"
)
EPISODE = film_episode_key(1)


async def _notice(agent, store, title, date):
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        files = ProjectFileService(db, actor=actor, project_id=project.id, store=store)
        text = f"{title}记载，灯会在{date}举行。"
        revision = await files.upload(
            filename=f"{title}.txt", data=text.encode(), mime_type="text/plain",
            request_key=f"upload-{title}",
        )
        await files.extract(revision.id)
        [fragment], _ = await files.list_fragments(revision.current_extraction_id, limit=1)
        await SourceUseService(db, actor=actor, project=project).declare(
            file_revision_id=revision.id,
            allowed_uses=["research", "creation", "export", "external_processing"],
            statement="合成灯会公告用于隔离讨论和成片验证。", request_key=f"allow-{title}",
        )
        result = await ResearchService(db, actor=actor, project_id=project.id).create_result(
            kind="summary", body={"text": text}, verification="unverified",
            citations=[CitationInput(file_revision_id=revision.id, source_fragment_id=fragment.id)],
            request_key=f"summary-{title}",
        )
        research = await db.get(ResearchResultRevision, result.revision_id)
        ref = {
            "result_id": str(result.result_id), "revision_id": str(research.id),
            "content_hash": research.content_hash,
        }
        await db.commit()
        return revision.id, ref


@pytest.fixture
async def festival_promo(http_agent, agent_destinations, formal_checkpoint, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://redis-quality:6379/14")
    clear_settings_cache()
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers,
        json={
            "workspace_id": str(http_agent.workspace_id), "name": f"灯会-{uuid4().hex[:8]}",
            "aspect_ratio": "16:9", "work_type": "animation_promo",
            "creative_goal": "以核实后的日期邀请家庭赏灯", "audience": "本地家庭",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    network = AsyncMock(side_effect=AssertionError("festival used an unmocked model transport"))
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
            workspace_id=agent.workspace_id, project_id=project.id, name="Festival Director",
            created_by=actor.id, updated_by=actor.id, bindings=profile.bindings,
        ))
        # The first source defines the output canvas. Use a readable 16:9 caption size.
        source = await _licensed_still(db, actor, project, store, size=(640, 360))
        await db.commit()
    notices = [await _notice(agent, store, title, date) for title, date in (
        ("初稿公告", "正月十四"), ("修订公告", "正月十五"),
    )]
    publisher = RedisStreamPublisher(get_settings().redis_url)
    try:
        yield agent, source, notices, publisher
    finally:
        await publisher.close()
        network.assert_not_called()


async def _turn(agent, thread, body):
    accepted = await _accept(agent, thread, body)
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert turn["status"] == "completed", await _turn_failure(agent, turn)
    return turn


async def test_corrected_festival_date_reaches_formal_story_and_both_exports(
    festival_promo, tmp_path,
):
    agent, source, notices, publisher = festival_promo
    thread = await _open_thread(agent, project_scope=True)
    replies = [
        {"answer": "初稿公告记载正月十四，需要核对后续公告。"},
        {"answer": "两份公告分别写正月十四和正月十五，请确认应采用的日期。"},
        {
            "answer": "按修订公告采用正月十五。你希望突出什么？",
            "question": {"options": [FOCUS, "地方工艺"]},
            "memory_update": {"version": 1, "items": [{
                "kind": "constraint",
                "evidence": [{"source": "current_user", "quote": CORRECTION}],
            }]},
        },
        {"answer": "宣传重点为家庭赏灯，灯影拟景会标注为艺术创作。"},
    ]

    async def discuss(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        if len(replies) == 3:
            assert "正月十四" in str(body["messages"]) and "正月十五" in str(body["messages"])
        reply = {"protocol": "dramaforge_reply_v1", **replies.pop(0)}
        return _chat_text(request, json.dumps(reply))

    agent.chat.handle = discuss
    observed = []
    for index, (_, ref) in enumerate(notices, 1):
        observed.append(await _turn(agent, thread, {
            "content": f"请核对第{index}份灯会日期资料。", "request_key": f"notice-{index}",
            "research_ref": ref,
        }))
    corrected = await _turn(agent, thread, {
        "content": CORRECTION, "request_key": "correct-date", "memory_scope": "project",
    })
    assert corrected["memory_status"] == "updated"
    transcript = await agent.client.get(f"{agent.threads_path}/{thread}")
    assert transcript.status_code == 200, transcript.text
    question = transcript.json()["messages"][-1]
    assert question["question"]["options"] == [FOCUS, "地方工艺"]
    await _turn(agent, thread, {
        "content": FOCUS, "request_key": "choose-focus", "question_message_id": question["id"],
    })
    assert not replies

    async def propose(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        assert CORRECTION in str(body["messages"]) and FOCUS in str(body["messages"])
        draft = {"title": "灯会邀请", "episodes": [{
            "episode_number": 1, "title": "家庭赏灯", "story_markdown": STORY,
            "clips": [{"source": source, "duration_seconds": 2, "subtitle": caption}
                      for caption in (FIRST_CAPTION, DATE_CAPTION)],
        }]}
        return _chat_tool(request, "project_delivery_plan_propose", {
            "complete_film": draft, "max_provider_calls": 0,
        })

    agent.chat.handle = propose
    drafted = await _turn(agent, thread, {
        "content": "按确认日期和宣传重点，用许可静图制作宣传片，交付 MP4 与字幕。",
        "request_key": "make-festival", "intent": "create_goal",
    })
    assert drafted["plan_id"] and drafted["model_calls"] == 1
    world = film.RevisionWorld(
        agent, UUID(source["asset_id"]), thread, {}, UUID(drafted["master_run_id"]), STORY,
        film.MediaTransport(agent, b"", [], "completed"), publisher,
    )
    plan = world.original_plan = await film._plan(world, drafted["plan_id"])
    assert plan["decision_status"] == "pending"
    assert plan["complete_film"]["max_provider_calls"] == 0
    before = await film._state(world)
    assert not before["documents"] and not before["episodes"] and not before["renders"]
    assert not await film._flows(world, plan["id"])
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        stored = await db.get(DirectorMasterRunPlan, UUID(plan["id"]))
        assert {item["turn_id"] for item in stored.plan_data["source_basis"]["origins"]} == {
            turn["turn_id"] for turn in observed
        }
    applied = await film._apply(world, plan)
    assert (
        applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]]
    ), applied.text
    flows = await film._flows(world, plan["id"])
    assert set(flows) == {STORY_FLOW_KEY, EPISODE}

    async def delivered(steps):
        return film._receipt(steps, EPISODE, "deliver") is not None

    finished = await film._drain(world, plan["id"], set(flows), delivered)
    original = film._receipt(finished, EPISODE, "deliver")
    files = await film._export_files(world, original, tmp_path, "festival-original", DATE_CAPTION)
    assert (tmp_path / "festival-original.srt").read_text(encoding="utf-8").splitlines() == [
        "1", "00:00:00,000 --> 00:00:02,000", FIRST_CAPTION, "",
        "2", "00:00:02,000 --> 00:00:04,000", DATE_CAPTION,
    ]
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        [script] = await db.scalars(select(ScriptDocument).where(
            ScriptDocument.project_id == agent.project_id,
        ))
        assert "正月十五" in script.raw_text and "正月十四" not in script.raw_text
        assert ARTISTIC in script.raw_text
        assert script.content_hash == sha256(script.raw_text.encode()).hexdigest()
        source_files = set(await db.scalars(select(SourceUseSubject.file_revision_id).join(
            ArtifactSourceUse, ArtifactSourceUse.source_subject_id == SourceUseSubject.id,
        ).where(ArtifactSourceUse.artifact_id == UUID(original["artifact_id"]))))
        assert {file for file, _ in notices}.issubset(source_files)
    await _caption_redelivery(world, plan, original, files, tmp_path)
    assert not agent.chat.fixture_errors


def _caption_bounds(tmp_path, label):
    # Both clips use the same dark blue still. Only the burned text is bright.
    film._ffmpeg(
        "-i", tmp_path / f"{label}.mp4", "-vf", "fps=1", tmp_path / f"{label}-%d.png",
    )
    frames = sorted(tmp_path.glob(f"{label}-*.png"))
    assert len(frames) == 4
    bounds = []
    for path in frames:
        with Image.open(path) as frame:
            box = frame.convert("L").point(lambda y: 255 if y > 160 else 0).getbbox()
            assert box and box[1] > frame.height // 2
            bounds.append(box)
    return bounds


async def _caption_redelivery(world, original_plan, original, files, tmp_path):
    goal = await film._goal(world)
    assert goal["status"] == "succeeded"
    before = await film._state(world)
    origin = {
        "master_run_id": str(world.original_goal), "plan_id": original_plan["id"],
        "plan_revision": original_plan["revision"], "plan_hash": original_plan["plan_hash"],
    }
    base = {
        "kind": "delivered", "plan_id": original_plan["id"],
        "plan_revision": original_plan["revision"], "plan_hash": original_plan["plan_hash"],
        "run_revision": goal["revision"],
    }
    body = {
        "intent": "create_goal", "delivered_film_base": origin,
        "request_key": "festival-end-caption",
        "content": f"只把片尾字幕改为「{REVISED_CAPTION}」，保留宣传重点与画面，不生成新素材。",
    }

    async def revise(request):
        messages = json.loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "user":
            assert last["content"] == body["content"]
            return film._tool_reply(request, "project_film_plan_section_get", {
                "base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 1,
            }, "read-festival-end-caption")
        assert last["tool_call_id"] == "read-festival-end-caption"
        receipt = json.loads(last["content"])
        assert receipt["ok"] and receipt["data"]["base"] == base
        [item] = receipt["data"]["items"]
        clip = json.loads(item["fragment"])
        assert clip["subtitle"] == DATE_CAPTION
        return _chat_tool(request, "project_delivery_plan_propose", {
            "revision": {"base": base, "max_total_provider_calls": 0, "changes": [{
                "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 1,
                "expected_hash": item["item_hash"], "clip": {**clip, "subtitle": REVISED_CAPTION},
            }]}, "max_provider_calls": 0,
        })

    world.agent.chat.handle = revise
    accepted = await _accept(world.agent, world.thread, body)
    assert accepted["master_run_id"] != origin["master_run_id"]
    successor = replace(world, original_goal=UUID(accepted["master_run_id"]))
    proposed = (await _settle(world.agent, world.thread, accepted))["turn"]
    assert proposed["status"] == "completed" and proposed["plan_id"], await _turn_failure(
        world.agent, proposed,
    )
    assert proposed["model_calls"] == 2
    pending = await film._plan(successor, proposed["plan_id"])
    assert pending["decision_status"] == "pending" and pending["delivered_film_base"] == origin
    assert pending["complete_film"]["max_provider_calls"] == 0
    [episode] = pending["complete_film"]["episodes"]
    assert episode["changes"]["story"] == "retain" and episode["changes"]["editing"] == "replace"
    [first, end] = original_plan["complete_film"]["episodes"][0]["clips"]
    assert episode["clips"] == [first, {**end, "subtitle": REVISED_CAPTION}]
    assert episode["source_facts"] == original_plan["complete_film"]["episodes"][0]["source_facts"]
    assert await film._state(world) == before
    applied = await film._apply(successor, pending)
    assert (
        applied.status_code == 200 and applied.json()["accepted"] == [pending["decision_ref"]]
    ), applied.text
    flows = await film._flows(successor, pending["id"])
    assert set(flows) == {STORY_FLOW_KEY, EPISODE}

    async def delivered(steps):
        return film._receipt(steps, EPISODE, "deliver") is not None

    finished = await film._drain(successor, pending["id"], set(flows), delivered)
    revised = film._receipt(finished, EPISODE, "deliver")
    assert (await film._goal(successor))["status"] == "succeeded"
    assert revised["episode_id"] == original["episode_id"]
    assert revised["edit_session_id"] == original["edit_session_id"]
    assert revised["timeline_version"] == original["timeline_version"] + 1
    for key in (
        "node_run_id", "export_id", "timeline_hash", "mp4_content_hash", "srt_content_hash",
    ):
        assert revised[key] != original[key]
    await film._export_files(successor, revised, tmp_path, "festival-revised", REVISED_CAPTION)
    assert (tmp_path / "festival-revised.srt").read_text(encoding="utf-8").splitlines() == [
        "1", "00:00:00,000 --> 00:00:02,000", FIRST_CAPTION, "",
        "2", "00:00:02,000 --> 00:00:04,000", REVISED_CAPTION,
    ]
    # A new container hash and a correct sidecar alone cannot prove the video changed.
    previous = _caption_bounds(tmp_path, "festival-original")
    current = _caption_bounds(tmp_path, "festival-revised")
    for index, (old, new) in enumerate(zip(previous, current, strict=True)):
        if index < 2:
            assert max(abs(a - b) for a, b in zip(old, new, strict=True)) <= 1
        else:
            assert new[0] < old[0] and new[2] > old[2]
    assert await film._export_files(
        world, original, tmp_path, "festival-original-retained", DATE_CAPTION,
    ) == files
    after = await film._state(world)
    assert after["documents"] == before["documents"] and after["media"] == before["media"]
    assert after["episodes"][1]["shots"] == before["episodes"][1]["shots"]
    assert len(after["renders"]) == len(before["renders"]) + 1
    assert world.media.media_calls == []
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        operations = list(await db.scalars(select(ProviderOperation).join(NodeRun).where(
            NodeRun.project_id == world.agent.project_id,
        )))
        assert len(operations) == 2
        assert all(operation.status == "succeeded" and operation.actual_provider == "local_ffmpeg"
                   and operation.operation_kind == "final_film.compose" for operation in operations)
    assert await film._goal(world) == goal
