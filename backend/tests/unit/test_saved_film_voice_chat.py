"""Ordinary saved-story chat offers voice plans without authorizing generation."""

import json
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.assets.models import Scene, ScriptDocument, Shot
from app.assets.script_import import import_script
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.assistant_models import DirectorMessage, DirectorThread, DirectorToolCall
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.complete_film_plan import STORY_FLOW_KEY
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.saved_film_plan import SavedFilmPlanInput
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash
from app.execution.models import NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.production.model_tools import DirectorModelTools
from app.storage import minio_store
from sqlalchemy import func, select
from tests.fixtures.film_narration import seed_local_narrator, seed_narration_still
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_director_film_mixed_speech import STORY, TAKES, _save_cast
from tests.unit.test_director_formal_film_reuse import _formal

# The existing full-plan fixture has two voiced shots. The compact contract
# requires a distinct saved shot for the independent episode narration.
ORIGINAL = STORY + "\n### Shot 3 — wide\nVisual: 灯影映在桥下。\nDuration: 2\n"


@pytest.mark.parametrize("bad", ["absent", "duplicate", "narration_range", "silent_only"])
def test_saved_voice_requires_explicit_unique_clip_audio(bad):
    voice = {
        "kind": "narration", "segment_key": TAKES[1].key,
        "text_hash": sha256(TAKES[1].text.encode()).hexdigest(),
        "requested_binding_id": str(uuid4()), "voice_id": "v1",
    }
    clip = {
        "scene_number": 1, "shot_number": 1, "expected_version": 1,
        "visual": "reuse_video", "subtitle": "", "audio": voice,
    }
    choices = [clip]
    if bad == "duplicate":
        choices = [clip, clip]
    if bad == "absent":
        clip.pop("audio")
    if bad == "narration_range":
        clip["source_in_seconds"] = 1
    if bad == "silent_only":
        clip["audio"] = {"kind": "silent"}
    with pytest.raises(ValueError):
        SavedFilmPlanInput.model_validate({
            "title": "Saved", "audio_mode": "selected_voice",
            "episodes": [{"episode_number": 1, "clips": choices}],
        })


@pytest.mark.parametrize(
    "failure", [
        None, "fork", "speaker", "binding", "missing-binding", "budget", "hash",
        "budget-downgrade",
    ],
)
async def test_ordinary_saved_voice_plan_is_frozen_and_apply_remains_explicit(
    agent_world, monkeypatch, failure,
):
    original = agent_world
    world = replace(original, service=DirectorAgentService(
        original.factory, actor_id=original.service.actor_id,
        workspace_id=original.service.workspace_id, project_id=original.other_project_id,
        film_production_factory=FilmProduction, run_production_factory=ProductionRunFacts,
        model_tools=DirectorModelTools(original.factory),
    ))
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        stored_thread = await session.get(DirectorThread, thread.id)
        assert project and actor and stored_thread
        project.work_type, project.planned_episode_count = "single_comic", 1
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        imported = await import_script(
            session, project_id=project.id, actor_id=actor.id, filename="voice.md",
            text=ORIGINAL, actor=actor, authored_by_owner=True,
        )
        shots = list(await session.scalars(select(Shot).where(
            Shot.project_id == project.id,
        ).order_by(Shot.shot_number)))
        characters = []
        for index, name in enumerate(("小舟", "阿岚")):
            characters.append(await seed_narration_still(
                session, project, actor, store, name=name, key=f"character-{index}",
                kind="character", color=(80 + index * 40, 90, 120),
                grant_model_processing=True,
            ))
        await _save_cast(
            session, project, actor, stored_thread, shots, characters,
            assignments={1: [0], 2: [1]},
        )
        voice = (
            None if failure == "missing-binding" else await seed_local_narrator(
                session, project, actor,
            )
        )
        frames = []
        for shot, seed in zip(shots, "abc", strict=True):
            frame, _, _ = await _formal(
                session, actor, project, shot, keyframe=True, hash_seed=seed,
            )
            frames.append(frame)
        old_basis = None
        if failure == "fork":
            await select_access_scope(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
            )
            scene = await session.get(Scene, shots[0].scene_id)
            assert scene is not None
            adapter = EditingAdapter(session)
            old = await adapter.create_session(
                project_id=project.id, user_id=actor.id, name="Original still cut",
                episode_id=scene.episode_id,
            )
            old = await adapter.save_timeline(
                project_id=project.id, session_id=old.id, expected_session_version=old.version,
                timeline={"schema_version": 2, "clips": [{
                    "id": "old-clip", "order": 1, "duration_seconds": 2,
                    "subtitle": "Original cut.", "source": {
                        "kind": "shot_formal_keyframe", "shot_id": str(shots[0].id),
                        "artifact_id": str(frames[0].id),
                    },
                }]},
            )
            old_basis = {"edit_session_id": str(old.id), "timeline_version": old.version,
                         "timeline_hash": timeline_hash(old.timeline)}
        shot_ids = {shot.shot_number: shot.id for shot in shots}
        doc_id = imported.script_document_id
        await session.commit()

    class Model(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return AgentModelResponse(tool_calls=[
                    AgentToolCall(
                        name="episode_get", call_id="episode",
                        arguments={"episode_number": 1},
                    ),
                    AgentToolCall(name="voice_capabilities", call_id="voices", arguments={}),
                    *(AgentToolCall(
                        name="shot_get", call_id=f"shot-{number}",
                        arguments={"shot_id": str(identity)},
                    ) for number, identity in shot_ids.items()),
                ])
            receipts = {
                m.tool_call_id: json.loads(m.content) for m in kwargs["messages"]
                if m.role == "tool"
            }
            if "downgrade" in receipts:
                assert receipts["downgrade"]["error"]["code"] == "SavedVoiceScopeRequired"
                return AgentModelResponse(text="需要核对原配音要求。")
            if "propose" in receipts:
                assert not receipts["propose"]["ok"]
                if failure == "budget-downgrade":
                    return AgentModelResponse(tool_calls=[AgentToolCall(
                        name="project_delivery_plan_propose", call_id="downgrade", arguments={
                            "max_provider_calls": 0,
                            "saved_film": {
                                "title": "合成守桥", "audio_mode": "subtitle_only",
                                "episodes": [{
                                    "episode_number": 1, "clips": [{
                                        "scene_number": 1, "shot_number": number,
                                        "expected_version": receipts[f"shot-{number}"][
                                            "data"
                                        ]["version"],
                                        "visual": "reuse_keyframe", "duration_seconds": 2,
                                        "subtitle": "",
                                    } for number in (1, 3, 2)],
                                }],
                            },
                        },
                    )])
                return AgentModelResponse(text="需要核对原配音要求。")
            for receipt in receipts.values():
                assert receipt["ok"], receipt
            [segment] = receipts["episode"]["data"]["saved_narrations"]
            assert segment == {
                "segment_key": TAKES[1].key,
                "text_hash": sha256(TAKES[1].text.encode()).hexdigest(),
                "characters": len(TAKES[1].text),
            }
            if old_basis is not None:
                [edit] = receipts["episode"]["data"]["film_edits"]
                assert edit["basis"] == old_basis
            models = receipts["voices"]["data"]
            if failure == "missing-binding":
                assert models["status"] == "missing" and models["binding_id"] is None
            else:
                assert voice and models["status"] == "configured"
                assert models["binding_id"] == str(voice.binding_id)
                assert {"v1", "v2"} <= set(models["voices"])
            choices = []
            for take, number in zip(TAKES, (1, 3, 2), strict=True):
                shot = receipts[f"shot-{number}"]["data"]
                audio = {
                    "requested_binding_id": str(
                        uuid4() if failure in {"binding", "missing-binding"}
                        else models["binding_id"],
                    ),
                    "voice_id": take.voice,
                }
                if number == 3:
                    audio.update(
                        kind="narration", segment_key=segment["segment_key"],
                        text_hash="0" * 64 if failure == "hash" else segment["text_hash"],
                    )
                else:
                    audio.update(
                        kind="dialogue", speaker_asset_version_id=str(
                            uuid4() if failure == "speaker"
                            else shot["saved_dialogue_speaker"]["asset_version_id"],
                        ),
                    )
                choices.append({
                    "scene_number": 1, "shot_number": number, "expected_version": shot["version"],
                    "visual": "reuse_keyframe", "duration_seconds": 2,
                    "subtitle": "", "audio": audio,
                })
            return AgentModelResponse(tool_calls=[AgentToolCall(
                name="project_delivery_plan_propose", call_id="propose", arguments={
                    "max_provider_calls": 2 if failure in {"budget", "budget-downgrade"} else 3,
                    "saved_film": {
                        "title": "合成守桥", "audio_mode": "selected_voice",
                        "episodes": [{
                            "episode_number": 1, "clips": choices,
                            **({"fork_edit_from": old_basis} if old_basis else {}),
                        }],
                    },
                },
            )])

    async def counts():
        async with world.factory() as session:
            return tuple([
                int(await session.scalar(select(func.count()).select_from(entity)) or 0)
                for entity in (NodeRun, ProviderOperation, DirectorBusinessFlowInstance)
            ])

    baseline = await counts()
    model = Model()
    response = await submit(world, thread.id, AgentRequest(
        intent="director", request_key="saved-voice",
        content="保留现有画面，配上两个人的已定对白及第三个画面的原旁白，先确认方案。"
        + ("原剪辑不动，另建一版。" if old_basis is not None else ""),
    ), model=model)
    assert await counts() == baseline
    async with world.factory() as session:
        if failure not in {None, "fork"}:
            assert response.master_run_id is None and response.plan_id is None
            assert await session.scalar(select(func.count()).select_from(DirectorMasterRun)) == 0
            errors = {
                row.call_id: row.result["error"]["code"]
                for row in await session.scalars(select(DirectorToolCall).where(
                    DirectorToolCall.turn_id == response.turn_id,
                )) if row.result.get("ok") is False
            }
            expected = {
                "speaker": "SavedDialogueSpeakerRequired", "binding": "ProductionModelRequired",
                "missing-binding": "VOICE_BINDING_MISSING",
                "budget": "PROPOSAL_INPUT_INVALID", "hash": "ContextStale",
                "budget-downgrade": "PROPOSAL_INPUT_INVALID",
            }
            assert errors["propose"] == expected[failure], errors
            if failure == "budget-downgrade":
                assert errors["downgrade"] == "SavedVoiceScopeRequired"
            if failure == "missing-binding":
                assert len(model.calls) == 2
                message = await session.get(DirectorMessage, response.assistant_message_id)
                assert message is not None and "尚未配置语音模型" in message.content
            return
        assert response.status == "completed" and response.master_run_id and response.plan_id
        run = await session.get(DirectorMasterRun, response.master_run_id)
        plan = await session.get(DirectorMasterRunPlan, response.plan_id)
        document = await session.get(ScriptDocument, doc_id)
        assert run and plan and document
        assert run.current_plan_id is None
        assert plan.plan_data["new_provider_calls"] == 3
        story = plan.plan_data["carried_receipts"][STORY_FLOW_KEY]["apply_story"]["episodes"]["1"]
        assert story["script_document_id"] == str(doc_id)
        assert story["story_hash"] == document.content_hash == sha256(ORIGINAL.encode()).hexdigest()
        assert document.raw_text == ORIGINAL
        [episode] = plan.plan_data["complete_film"]["episodes"]
        if old_basis is not None:
            assert episode["fork_edit_from"] == old_basis
        assert [clip["subtitle"] for clip in episode["clips"]] == [take.text for take in TAKES]
        generation = [row["execution"] for row in episode["generations"]]
        assert [row["mode_id"] for row in generation] == ["speech", "narration", "speech"]
        assert "speaker_asset_version_id" not in generation[1]
        assert [row["voice_id"] for row in generation] == [take.voice for take in TAKES]
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project and actor
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        production = FilmProduction(session)
        preview = await MasterRunService(
            session, actor=actor, project=project, film_production=production,
        ).complete_film_preview(plan)
        assert preview and preview.max_provider_calls == 3
        item = await session.get(DirectorProposalItem, plan.decision_ref)
        assert item and item.status == "pending"
        approved = await ProposalService(
            session, actor=actor, film_production=production,
        ).partial_apply(
            project=project, proposal_id=item.proposal_id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item.id, decision="accepted"),
            ]),
        )
        assert not approved.failed and run.current_plan_id == plan.id
        operations = await session.scalar(select(func.count()).select_from(ProviderOperation))
        assert operations == baseline[1]
        if old_basis is not None:
            [old] = list(await session.scalars(select(EditSession).where(
                EditSession.project_id == project.id,
            )))
            assert str(old.id) == old_basis["edit_session_id"]
            assert old.version == old_basis["timeline_version"]
            assert timeline_hash(old.timeline) == old_basis["timeline_hash"]
