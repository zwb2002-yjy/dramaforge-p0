"""An approved dialogue revision produces only its speaker's new take and delivers it."""

import array
import json
import subprocess
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

import httpx
import pytest
import test_in_progress_film_revision_pg as film
import test_single_comic_dialogue_pg as comic_flow
from app.access.models import Workspace
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import AssetVersionReference, Shot
from app.assets.source_use import SourceUseService
from app.director.complete_film_plan import STORY_FLOW_KEY, film_media_key
from app.director.proposal_models import DirectorProposalItem
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.providers import workspace_credentials
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import ProviderConnection, ProviderModelBinding
from app.providers.voice_config import voice_identity
from app.providers.voice_runtime import get_voice_adapter
from app.security import credentials
from app.shared.errors import AppError
from app.shared.voice import VoiceExecutionSpec
from app.workers import director, jobs
from arq import Retry
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from test_single_comic_dialogue_pg import comic as comic
from tests.fixtures.director_http_pg import _agent_scope, _open_thread
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import formal_checkpoint as formal_checkpoint
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.final_film_seed import _seed_voice_binding
from tests.fixtures.research_formal_story import _chat_tool

VOICE_KEY = "alan-dialogue"


async def _configure_voice(world, track):
    async with world.agent.factory() as db:
        actor, project = await _agent_scope(world.agent, db)
        await _seed_voice_binding(db, project, actor)
        profile = await db.scalar(select(ProductionModelProfile).where(
            ProductionModelProfile.project_id == project.id,
        ))
        binding = await db.get(ProviderModelBinding, profile.voice_model_binding_id)
        connection = await db.get(ProviderConnection, binding.connection_id)
        workspace = await db.get(Workspace, project.workspace_id)
        await DestinationService(db, actor=actor, workspace=workspace).declare(
            binding_ref=str(binding.id), expected_revision=0, processing_location="external",
            expected_configuration_hash=destination_configuration_hash(binding, connection),
            purposes=["voice_generation"],
        )
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=UUID(track["artifact_id"]), allowed_uses=["creation", "export"],
            statement="保留小舟的原合成配音", request_key="retain-first-speaker",
        )
        adopted = await AssetFromArtifactService(db).create_with_receipt(
            project_id=project.id, actor=actor, request_key="adopt-first-speaker",
            request=AssetFromArtifactRequest(
                kind="audio", name="小舟原配音", artifact_id=UUID(track["artifact_id"]),
            ),
        )
        reference = await db.scalar(select(AssetVersionReference).where(
            AssetVersionReference.asset_version_id == adopted.asset_version_id,
        ))
        await db.commit()
        return str(binding.id), {
            "kind": "asset_version", "asset_id": str(adopted.asset_id),
            "asset_version_id": str(adopted.asset_version_id),
            "asset_version_reference_id": str(reference.id),
        }


async def _propose_voice_revision(world, shot_id, speaker, binding, retained_audio):
    await film._command(world, "pause")
    goal = await film._goal(world)
    base = {
        "kind": "accepted", "plan_id": world.original_plan["id"],
        "plan_revision": world.original_plan["revision"],
        "plan_hash": world.original_plan["plan_hash"], "run_revision": goal["revision"],
    }
    observed = {}

    async def revise(request):
        body = json.loads(request.content)
        world.agent.chat.requests.append(body)
        last = body["messages"][-1]
        if last["role"] == "user":
            return film._tool_reply(request, "shot_get", {"shot_id": str(shot_id)}, "shot")
        receipt = json.loads(last["content"])
        assert receipt["ok"], receipt
        if last["tool_call_id"] == "shot":
            observed["shot"] = receipt["data"]
            return film._tool_reply(request, "project_film_plan_section_get", {
                "base": base, "section": "clips", "episode_number": 1,
            }, "clips")
        if last["tool_call_id"] == "clips":
            observed["clips"] = receipt["data"]["items"]
            return film._tool_reply(request, "project_film_plan_section_get", {
                "base": base, "section": "generations", "episode_number": 1,
            }, "generations")
        assert last["tool_call_id"] == "generations"
        shot = observed["shot"]
        changes = [{
            "kind": "update_formal_story", "episode_number": 1, "update": {
                "before": shot["formal_story_member"], "after": {
                    "kind": "shot", "dialogue": comic_flow.REVISED,
                    "visual_description": shot["visual_description"],
                    "image_prompt": shot["image_prompt"], "video_prompt": shot["video_prompt"],
                },
            },
        }]
        for index, item in enumerate(observed["clips"]):
            clip = json.loads(item["fragment"])
            changes.append({
                "kind": "replace_clip", "episode_number": 1, "clip_ordinal": index,
                "expected_hash": item["item_hash"], "clip": {
                    **clip, "subtitle": comic_flow.REVISED if index else comic_flow.FIRST,
                    "audio_source": {"kind": "generated_media", "generation_key": VOICE_KEY}
                    if index else retained_audio,
                },
            })
        changes.append({
            "kind": "insert_generation", "episode_number": 1,
            "expected_section_hash": receipt["data"]["section_hash"], "generation": {
                "key": VOICE_KEY, "draft_shot": {"scene_number": 1, "shot_number": 2},
                "selection_rule": "approved_plan_technical_selection_v1", "execution": {
                    "stage": "voice", "mode_id": "speech", "prompt": comic_flow.REVISED,
                    "requested_binding_id": binding, "voice_id": "v2", "rate_percent": 0,
                    "speaker_asset_version_id": speaker["asset_version_id"],
                },
            },
        })
        return _chat_tool(request, "project_delivery_plan_propose", {
            "revision": {"base": base, "changes": changes, "max_total_provider_calls": 1},
            "max_provider_calls": 1,
        })

    world.agent.chat.handle = revise
    request = {
        "intent": "revise_goal", "master_run_id": str(world.original_goal),
        "expected_run_revision": goal["revision"], "request_key": "revise-with-one-voice",
        "content": f"只改阿岚的对白为‘{comic_flow.REVISED}’，更新配音和字幕，保留其他画面和声音。",
    }
    turn = await comic_flow._turn(world.agent, world.thread, request)
    plan = await film._plan(world, turn["plan_id"])
    assert plan["decision_status"] == "pending"
    assert plan["complete_film"]["new_provider_calls"] == 1
    assert plan["complete_film"]["max_provider_calls"] == 1
    assert plan["film_revision"]["affected_generation_keys"] == {"1": [VOICE_KEY]}
    [episode] = plan["complete_film"]["episodes"]
    voice = episode["generation_facts"][VOICE_KEY]
    assert voice["effective_prompt"] == comic_flow.REVISED
    assert voice["voice_execution"]["voice"] == "v2"
    assert voice["voice_execution"]["binding_id"] == binding
    return plan, request, turn["turn_id"]


@pytest.mark.parametrize("speech_duration", [1.5, 2.0, 3])
async def test_revised_speaker_voice_is_confirmed_once_and_delivered(
    comic, monkeypatch, tmp_path, speech_duration,
):
    agent, cast, store, files, publisher = comic
    thread = await _open_thread(agent, project_scope=True)
    old_choice = await comic_flow._choose_ending(agent, thread)
    world = await comic_flow._start(agent, thread, cast, publisher)
    ids, existing, tracks = await comic_flow._pin_tracks(world, cast, store, files)
    original_bytes = [await comic_flow._pinned_media(world, track) for track in tracks]
    binding, retained = await _configure_voice(world, tracks[0])
    original_keyring = workspace_credentials.configured_byok_keyring
    original_credential_reader = credentials.read_credential_by_id
    requests = []
    revised_audio = tmp_path / "alan-revised.wav"
    film._ffmpeg(
        "-f", "lavfi", "-i",
        f"sine=frequency=1320:sample_rate=24000:duration={speech_duration}", revised_audio,
    )

    def speech(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=revised_audio.read_bytes(),
                              headers={"content-type": "audio/wav"})

    async def fixture_key(*args, **kwargs):
        return "fixture-key"

    async def isolated_adapter(spec, **kwargs):
        return await get_voice_adapter(spec, **kwargs, transport=httpx.MockTransport(speech))

    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", isolated_adapter)
    before = await film._state(world)
    plan, request, turn_id = await _propose_voice_revision(
        world, ids[1], cast[1], binding, retained,
    )
    assert requests == [] and await film._state(world) == before
    await comic_flow._check_work(agent, existing)
    applied = await film._apply(world, plan, continue_after_apply=True)
    assert applied.status_code == 200, applied.text
    assert applied.json()["accepted"] == [plan["decision_ref"]], applied.text
    flows = await film._flows(world, plan["id"])
    assert set(flows) == {STORY_FLOW_KEY, comic_flow.EPISODE, film_media_key(1, VOICE_KEY)}
    replayed = await film._apply(world, plan, continue_after_apply=True)
    assert replayed.status_code == 200 and replayed.json() == applied.json()
    assert await film._flows(world, plan["id"]) == flows
    assert requests == []
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    await comic_flow._reopen(world, old_choice, (request, turn_id))
    assert requests == []
    monkeypatch.setattr(
        "app.providers.workspace_credentials.configured_byok_keyring", lambda *args: {},
    )
    monkeypatch.setattr("app.security.credentials.read_credential_by_id", fixture_key)

    async def delivered(steps):
        if speech_duration > 2:
            return any(row["step_key"] == "save_edit" and row["receipt_code"] == (
                "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
            ) for row in film._status_evidence(steps))
        return film._receipt(steps, comic_flow.EPISODE, "deliver") is not None

    finished = await film._drain(world, plan["id"], set(flows), delivered)
    assert len(requests) == 1
    assert requests[0]["input"] == comic_flow.REVISED and requests[0]["voice"] == "v2"
    if speech_duration > 2:
        preview = await film._plan(world, plan["id"])
        [step] = [item for item in preview["complete_film"]["episodes"][0]["steps"]
                  if item["key"] == "save_edit"]
        assert step["status"] == "waiting_user" and step["retryable"] is False
        assert step["receipt"]["voice_duration_mismatch"] == {
            "voice_duration_seconds": speech_duration, "clip_duration_seconds": 2,
        }
        final = await film._state(world)
        assert final["episodes"][1]["edits"] == [] and final["renders"] == []
        assert [await comic_flow._pinned_media(world, track) for track in tracks] == original_bytes
        return
    receipt = film._receipt(finished, comic_flow.EPISODE, "deliver")
    voice_receipt = film._receipt(finished, film_media_key(1, VOICE_KEY), "adopt_media")
    assert voice_receipt["shot_id"] == str(ids[1])
    await film._export_files(world, receipt, tmp_path, "voiced-comic", comic_flow.REVISED)
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(tmp_path / "voiced-comic.mp4"),
         "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    )
    samples = array.array("h", decoded.stdout)
    for start, frequency in ((3200, 880), (35200, 1320)):
        segment = samples[start:start + 16000]
        crossings = sum(
            left < 0 <= right for left, right in zip(segment, segment[1:], strict=False)
        )
        assert abs(crossings - frequency) < 20
        assert max(abs(value) for value in segment) > 2000
    assert max(abs(value) for value in samples[28800:31200]) < 600
    if speech_duration < 2:
        assert max(abs(value) for value in samples[60800:63200]) < 600
    else:
        assert max(abs(value) for value in samples[60800:63200]) > 2000
    final = await film._state(world)
    [edit] = final["episodes"][1]["edits"]
    first, revised = edit[2]["clips"]
    assert first["audio_source"]["asset_version_id"] == retained["asset_version_id"]
    assert revised["audio_id"] == voice_receipt["artifact_id"]
    assert revised["subtitle"] == comic_flow.REVISED and first["subtitle"] == comic_flow.FIRST
    for source, clip in zip(cast, (first, revised), strict=True):
        assert all(clip["source"][key] == value for key, value in source.items())
    assert [await comic_flow._pinned_media(world, track) for track in tracks] == original_bytes
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        operations = list(await db.scalars(select(ProviderOperation).join(NodeRun).where(
            NodeRun.project_id == agent.project_id,
        )))
        assert sorted(operation.operation_kind for operation in operations) == [
            "final_film.compose", "voice.generate",
        ]
        generated = await db.get(Artifact, UUID(voice_receipt["artifact_id"]))
        assert generated.content_hash != tracks[1]["content_hash"]
    for flow in flows.values():
        await director.execute_business_flow({}, str(flow))
    assert len(requests) == 1
    assert (await film._goal(world))["status"] == "succeeded"
    monkeypatch.setattr(
        "app.providers.workspace_credentials.configured_byok_keyring", original_keyring,
    )
    monkeypatch.setattr(
        "app.security.credentials.read_credential_by_id", original_credential_reader,
    )
    await _redeliver_caption(world, plan, receipt, voice_receipt, tmp_path)
    assert len(requests) == 1


async def _redeliver_caption(world, plan, receipt, voice, tmp_path):
    goal = await film._goal(world)
    origin = {
        "master_run_id": str(world.original_goal), "plan_id": plan["id"],
        "plan_revision": plan["revision"], "plan_hash": plan["plan_hash"],
    }
    base = {"kind": "delivered", **{key: value for key, value in origin.items()
                                   if key != "master_run_id"}, "run_revision": goal["revision"]}
    caption = "两人留在桥头。"

    async def revise(request):
        last = json.loads(request.content)["messages"][-1]
        if last["role"] == "user":
            return film._tool_reply(request, "project_film_plan_section_get", {
                "base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 1,
            }, "delivered-voice")
        [item] = json.loads(last["content"])["data"]["items"]
        clip = json.loads(item["fragment"])
        assert clip["audio_source"] == {"kind": "delivered_media", "generation_key": VOICE_KEY}
        return _chat_tool(request, "project_delivery_plan_propose", {
            "revision": {"base": base, "max_total_provider_calls": 0, "changes": [{
                "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 1,
                "expected_hash": item["item_hash"], "clip": {**clip, "subtitle": caption},
            }]}, "max_provider_calls": 0,
        })

    world.agent.chat.handle = revise
    turn = await comic_flow._turn(world.agent, world.thread, {
        "intent": "create_goal", "delivered_film_base": origin,
        "request_key": "caption-after-voice-delivery",
        "content": "只改片尾字幕，保留画面和已有配音，不新增生成。",
    })
    successor = replace(world, original_goal=UUID(turn["master_run_id"]))
    pending = await film._plan(successor, turn["plan_id"])
    assert pending["complete_film"]["new_provider_calls"] == 0
    response = await film._apply(successor, pending)
    assert response.json()["accepted"] == [pending["decision_ref"]], response.text
    flows = await film._flows(successor, pending["id"])

    async def delivered(steps):
        return film._receipt(steps, comic_flow.EPISODE, "deliver") is not None

    finished = await film._drain(successor, pending["id"], set(flows), delivered)
    revised = film._receipt(finished, comic_flow.EPISODE, "deliver")
    await film._export_files(successor, revised, tmp_path, "voice-redelivery", caption)
    await film._export_files(world, receipt, tmp_path, "voice-original", comic_flow.REVISED)
    assert revised["export_id"] != receipt["export_id"]
    final = await film._state(successor)
    [edit] = final["episodes"][1]["edits"]
    assert edit[2]["clips"][1]["audio_id"] == voice["artifact_id"]


@pytest.mark.parametrize(
    "change", ["binding", "speaker", "pause", "unknown", "prior_unknown", "expired"],
)
async def test_voice_send_rechecks_scope_and_never_replays_unknown(comic, monkeypatch, change):
    agent, cast, store, files, publisher = comic
    thread = await _open_thread(agent, project_scope=True)
    await comic_flow._choose_ending(agent, thread)
    world = await comic_flow._start(agent, thread, cast, publisher)
    ids, existing, tracks = await comic_flow._pin_tracks(world, cast, store, files)
    binding, retained = await _configure_voice(world, tracks[0])
    plan, _, _ = await _propose_voice_revision(world, ids[1], cast[1], binding, retained)
    applied = await film._apply(world, plan, continue_after_apply=True)
    assert applied.json()["accepted"] == [plan["decision_ref"]], applied.text
    flows = await film._flows(world, plan["id"])
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    media_flow = film_media_key(1, VOICE_KEY)
    if change == "expired":
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            decision = await db.get(DirectorProposalItem, UUID(plan["decision_ref"]))
            decision.decided_at = datetime.now(UTC) - timedelta(hours=2)
            await db.commit()
        await director.execute_business_flow({}, str(flows[media_flow]))
        await comic_flow._check_work(agent, existing)
        return
    await director.execute_business_flow({}, str(flows[media_flow]))
    steps = await film._steps(world, plan["id"])
    queued = film._receipt(steps, media_flow, "generate_media")
    assert queued is not None, film._status_evidence(steps)
    node_run_id = UUID(queued["node_run_id"])
    if change == "pause":
        await film._command(world, "pause")
    else:
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            if change == "binding":
                selected = await db.get(ProviderModelBinding, UUID(binding))
                selected.enabled = False
            elif change == "speaker":
                shot = await db.get(Shot, ids[1])
                shot.director_state = {
                    **shot.director_state, "production_participations": [],
                }
            else:
                run = await db.get(NodeRun, node_run_id)
                spec = VoiceExecutionSpec.model_validate(run.input_snapshot["voice_execution"])
                provider, model, path = voice_identity(spec)
                fingerprint = sha256(json.dumps({
                    "text": comic_flow.REVISED, "input_hash": run.input_hash,
                    "voice": spec.model_dump(mode="json"),
                }, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
                db.add(ProviderOperation(
                    node_run_id=UUID(tracks[1]["voice_run_id"])
                    if change == "prior_unknown" else run.id,
                    attempt_no=run.attempt_no, operation_kind="voice.generate",
                    purpose="primary", actual_provider=provider, actual_model=model,
                    execution_path_version=path, request_fingerprint=fingerprint,
                    status="unknown_submission", request_summary={}, response_summary={},
                ))
            await db.commit()
    calls = []

    async def unexpected_adapter(*args, **kwargs):
        calls.append(True)
        raise AssertionError("blocked voice reached the provider adapter")

    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", unexpected_adapter)
    for _ in range(2):
        with suppress(AppError, Retry):
            await jobs.execute_node_run({}, str(node_run_id))
    assert calls == []
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        actual = set(await db.scalars(select(NodeRun.id).where(
            NodeRun.project_id == agent.project_id,
        )))
        operations = list(await db.scalars(select(ProviderOperation).join(NodeRun).where(
            NodeRun.project_id == agent.project_id,
        )))
        assert actual == existing | {node_run_id}
        if change in {"unknown", "prior_unknown"}:
            [operation] = operations
            assert operation.status == "unknown_submission"
        else:
            assert operations == []
