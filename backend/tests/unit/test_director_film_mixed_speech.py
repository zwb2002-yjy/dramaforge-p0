"""Two saved speakers and episode narration, through one real local film delivery."""

from __future__ import annotations

import json
import math
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from struct import iter_unpack, pack
from unittest.mock import AsyncMock
from uuid import UUID, uuid4
from wave import open as open_wave

import httpx
import pytest
from app.access.guard import select_access_scope
from app.access.projects import ProjectService
from app.api.v1.director import router as director_router
from app.api.v1.production import router as production_router
from app.assets.models import Asset, AssetVersionReference, Episode, Scene, ScriptDocument, Shot
from app.assets.script_import import import_script
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.agent_service import DirectorAgentService
from app.director.agent_sources import AgentSourceBasis
from app.director.agent_tools import ToolContext, ToolExecutor
from app.director.asset_sources import asset_reads, require_asset_reads
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPreview,
    film_episode_key,
    film_media_key,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_bridge import ProposalBridge
from app.director.proposal_creation import ProposalItemDraft, create_proposal
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_proposal import create_story_proposal
from app.director.workflows.character_participation import (
    DialogueRole,
    ShotCharacterParticipation,
    ShotParticipationPlan,
    participation_director_state,
)
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.product_path import execute_media_node_run
from app.production import timeline_renderer
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.providers.speech_runtime import build_voice_model_adapter
from app.shared.db import get_session
from app.shared.errors import ValidationAppError
from app.shared.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    issue_csrf_token,
    issue_session_token,
)
from app.storage import minio_store
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_planned_node_run
from fastapi import FastAPI
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.fixtures.film_narration import SPEECH_ORIGIN, seed_local_narrator, seed_narration_still
from tests.unit.test_director_agent_service import ScriptedModel


@dataclass(frozen=True)
class Take:
    key: str
    text: str
    tone: int
    voice: str
    shot_number: int | None


TAKES = (
    Take("zhou", "先别开闸，桥上的人还没过完。", 330, "v1", 1),
    Take("lantern-narration", "灯映在水里，等候的人都安静下来。", 550, "v1", None),
    Take("lan", "灯已经挂好，等他们过完再开闸。", 880, "v2", 2),
)
STORY = (
    f"# Episode 1 — 合成守桥\n旁白[{TAKES[1].key}]：{TAKES[1].text}\n"
    "## Scene 1 — 古桥 / night\n"
    f"### Shot 1 — wide\nVisual: 小舟指向石桥。\nDialogue: {TAKES[0].text}\nDuration: 2\n"
    f"### Shot 2 — wide\nVisual: 阿岚举起灯笼。\nDialogue: {TAKES[2].text}\nDuration: 2"
)
OTHER_STORY = (
    "# Episode 2 – Across the bridge\n"
    "## Scene 1 – River / day\n"
    "### Shot 1 – wide\nVisual: The river is still.\nDuration: 2"
)
RATE = 16_000


def _tone(take: Take, seconds: float) -> bytes:
    frames = round(RATE * seconds)
    samples = [round(8192 * math.sin(math.tau * take.tone * i / RATE)) for i in range(frames)]
    buffer = BytesIO()
    with open_wave(buffer, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pack(f"<{frames}h", *samples))
    return buffer.getvalue()


def _draft(binding: UUID, pictures: tuple[dict[str, str], ...], cast: dict[int, dict[str, object]]):
    clips, generations = [], []
    for take, picture in zip(TAKES, pictures, strict=True):
        clips.append({
            "source": picture, "duration_seconds": 2, "subtitle": take.text,
            "audio_source": {"kind": "generated_media", "generation_key": take.key},
        })
        execution = {
            "stage": "voice", "mode_id": "narration" if take.shot_number is None else "speech",
            "prompt": take.text, "requested_binding_id": str(binding), "voice_id": take.voice,
            "rate_percent": 0,
        }
        slot = {"key": take.key, "selection_rule": "approved_plan_technical_selection_v1",
                "execution": execution}
        if take.shot_number is None:
            execution["language"] = "zh-CN"
        else:
            slot["draft_shot"] = {"scene_number": 1, "shot_number": take.shot_number}
            execution["speaker_asset_version_id"] = cast[take.shot_number]["asset_version_id"]
        generations.append(slot)
    return {
        "max_provider_calls": 3,
        "complete_film": {"title": "合成守桥", "episodes": [{
            "episode_number": 1, "title": "合成守桥", "story_markdown": STORY,
            "clips": clips, "generations": generations,
        }]},
    }


async def _save_cast(session, project, actor, thread, shots, characters, assignments):
    # Model a project with an existing human casting decision. Use the real
    # versioned command handler, not a direct shot write or fake Agent origin;
    # creating a casting proposal in the ordinary conversation is not tested.
    drafts = []
    versions = {shot.id: shot.version for shot in shots}
    for shot in shots:
        speaking = assignments.get(shot.shot_number)
        if speaking is None:
            continue
        cast_plan = ShotParticipationPlan(participations=[
            ShotCharacterParticipation(
                asset_id=UUID(item["asset_id"]), asset_version_id=UUID(item["asset_version_id"]),
                identity_reference_ids=[UUID(item["asset_version_reference_id"])],
                dialogue_role=DialogueRole.SPEAKING if i in speaking else DialogueRole.LISTENING,
            )
            for i, item in enumerate(characters)
        ])
        drafts.append(ProposalItemDraft(
            command="shot.update_director_state", expected_target_version=shot.version,
            payload={
                "shot_id": str(shot.id), "director_state": {
                    **shot.director_state, **participation_director_state(cast_plan),
                },
            },
        ))
    proposal, decisions = await create_proposal(
        session, thread=thread, scope_type="project", scope_entity_id=project.id,
        created_by=actor.id, items=drafts,
    )
    applied = await ProposalService(session, actor=actor).partial_apply(
        project=project, proposal_id=proposal.id,
        apply_input=PartialApplyInput(decisions=[
            ProposalDecision(item_id=item.id, decision="accepted") for item in decisions
        ]),
    )
    assert not applied.failed and set(applied.accepted) == {item.id for item in decisions}
    await session.commit()
    for shot in shots:
        if shot.shot_number in assignments:
            await session.refresh(shot)
            assert shot.version == versions[shot.id] + 1


async def _confirm_in_director(
    session: AsyncSession, *, project_id: UUID, workspace_id: UUID, actor_id: UUID,
    proposal_id: UUID, decision_id: UUID, run_id: UUID, plan_id: UUID,
    preview: CompleteFilmPreview,
) -> None:
    # Both HTTP routes use the signed owner session, workspace and CSRF boundary.
    app = FastAPI()
    app.include_router(director_router, prefix="/api/v1")
    app.include_router(production_router, prefix="/api/v1")

    async def fixture_session():
        yield session

    app.dependency_overrides[get_session] = fixture_session
    secret = get_settings().session_secret
    csrf = issue_csrf_token(secret=secret)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://director.fixture",
        headers={"X-Workspace-Id": str(workspace_id), CSRF_HEADER: csrf},
        cookies={
            SESSION_COOKIE: issue_session_token(user_id=actor_id, secret=secret), CSRF_COOKIE: csrf,
        },
    ) as client:
        root = f"/api/v1/projects/{project_id}/director"
        result = await client.get(f"{root}/master-runs/{run_id}/plans/{plan_id}")
        assert result.status_code == 200, result.text
        assert result.json()["decision_status"] == "pending"
        public = result.json()["complete_film"]
        assert public["new_provider_calls"] == public["max_provider_calls"] == 3
        assert public["episodes"][0]["generation_facts"] == (
            preview.model_dump(mode="json")["episodes"][0]["generation_facts"]
        )
        url = f"{root}/proposals/{proposal_id}/apply"
        body = PartialApplyInput(decisions=[
            ProposalDecision(item_id=decision_id, decision="accepted"),
        ]).model_dump(mode="json")
        accepted = await client.post(url, json=body)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["accepted"] == [str(decision_id)], accepted.text
        assert not accepted.json()["failed"], accepted.text
        replayed = await client.post(url, json=body)
        assert replayed.status_code == 200 and replayed.json() == accepted.json()


async def _preview_timing_repair(
    session, *, project, actor, thread, run, plan, retained, expect_draft,
    withdraw_after_read, monkeypatch,
) -> None:
    """A normal revision consumes the composed draft from its real current failure."""
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    service = DirectorAgentService(
        factory, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        film_production_factory=FilmProduction, run_production_factory=ProductionRunFacts,
    )
    failures = []

    def call(name, arguments):
        return AgentModelResponse(tool_calls=[AgentToolCall(
            name=name, call_id=name, arguments=arguments,
        )])

    class TimingRepair(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            messages = kwargs["messages"]
            try:
                return self.reply(messages)
            except (AssertionError, KeyError, ValueError) as exc:
                failures.append(str(exc))
                raise

        def reply(self, messages):
            results = {
                row.tool_call_id: json.loads(row.content)
                for row in messages if row.role == "tool"
            }
            if "goal_execution_get" not in results:
                return call("goal_execution_get", {"master_run_id": str(run.id), "limit": 1})
            result = results["goal_execution_get"]
            assert result["ok"], result
            data = result["data"]
            [attempt] = data["items"]
            assert attempt["current_plan"] and attempt["plan_id"] == str(plan.id)
            blocker = attempt["current_blocker"]
            assert blocker["code"] == "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
            assert blocker["next_step"] == "preview_clip_timing_with_existing_shot_voice"
            target = blocker["clip_timing_target"]
            assert target == {
                "clip_ordinal": 0, "generation_key": TAKES[0].key, "audio_kind": "shot_voice",
            }
            if not expect_draft:
                assert "voice_timing_draft" not in attempt
                return AgentModelResponse(text="原片段依据失效，不能给出延长方案。")
            draft = attempt["voice_timing_draft"]
            assert draft["requires_user_confirmation"] and draft["method_product"]["skill_ids"] == [
                "review-film-evidence-v1", "plan-cut-delivery-v1",
            ]
            assert draft["method_product"]["tools"] == []
            fields = {item["field"]: item["value"] for item in draft["method_product"]["outputs"]}
            assert "已有对白 3 秒" in fields["review_observations"]
            assert "保留原字幕" in fields["subtitle_plan"]
            args = draft["proposal_arguments"]
            assert args["max_provider_calls"] == 0
            assert args["revision"]["base"]["plan_id"] == data["current_plan_id"]
            [change] = args["revision"]["changes"]
            assert (change["episode_number"], change["clip_ordinal"]) == (1, 0)
            assert change["clip"]["audio_source"]["generation_key"] == target["generation_key"]
            return call(draft["proposal_tool"], args)

    await session.refresh(run)
    old_id, old_hash, run_id, expected_revision = plan.id, plan.plan_hash, run.id, run.revision
    prior_nodes = set(await session.scalars(select(NodeRun.id)))
    prior_operations = set(await session.scalars(select(ProviderOperation.id)))
    await session.commit()
    model = TimingRepair()
    accepted, created = await service.accept(thread.id, AgentRequest(
        content="Fix only the clip held by the voice timing mismatch. Keep the approved audio.",
        request_key="repair-original-clip-timing", intent="revise_goal",
        master_run_id=run_id, expected_run_revision=expected_revision,
    ), model=model)
    assert created
    with monkeypatch.context() as change_sources:
        if withdraw_after_read is not None:
            execute_tool = ProposalBridge.tool_step

            async def withdraw(self, context, lease, tool, step):
                receipt = await execute_tool(self, context, lease, tool, step)
                if tool.name == "goal_execution_get":
                    assert receipt["ok"] and receipt["data"]["items"][0]["voice_timing_draft"]
                    async with factory.begin() as db:
                        await select_access_scope(
                            db, user_id=actor.id, workspace_id=project.workspace_id,
                            project_id=project.id,
                        )
                        stored_actor = await db.get(type(actor), actor.id)
                        stored_project = await db.get(type(project), project.id)
                        assert stored_actor is not None and stored_project is not None
                        authority = SourceUseService(db, actor=stored_actor, project=stored_project)
                        await authority.declare(
                            artifact_id=withdraw_after_read, state="revoked", allowed_uses=[],
                            statement="Withdraw the still before the draft reaches the model.",
                            request_key="withdraw-timing-still-after-read",
                        )
                return receipt

            change_sources.setattr(ProposalBridge, "tool_step", withdraw)
        result = await service.execute_queued(
            accepted.turn_id, model=model, checkpointer=MemorySaver(),
        )
    if withdraw_after_read is None:
        assert result.status == "completed", (result.stop_reason, failures)
        assert len(model.calls) == 2
    else:
        assert (result.status, result.stop_reason) == ("stale", "context_stale"), failures
        assert len(model.calls) == 1

    async with factory() as db:
        assert set(await db.scalars(select(NodeRun.id))) == prior_nodes
        assert set(await db.scalars(select(ProviderOperation.id))) == prior_operations
        if not expect_draft:
            assert result.plan_id is None and result.proposal_ids == []
            original = await db.get(DirectorMasterRunPlan, old_id)
            assert original is not None and original.plan_hash == old_hash
            return
        assert result.plan_id is not None
        current = await db.get(DirectorMasterRun, run_id)
        revised = await db.get(DirectorMasterRunPlan, result.plan_id)
        original = await db.get(DirectorMasterRunPlan, old_id)
        assert current is not None and current.status == "paused"
        assert current.current_plan_id == old_id
        assert original is not None and original.plan_hash == old_hash
        assert revised is not None and revised.plan_data["new_provider_calls"] == 0
        decision = await db.get(DirectorProposalItem, revised.decision_ref)
        assert decision is not None and decision.status == "pending"
        await select_access_scope(
            db, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        review = await MasterRunService(
            db, actor=actor, project=project, film_production=FilmProduction(db),
            run_production=ProductionRunFacts(db),
        ).complete_film_preview(revised)
        assert review is not None and review.new_provider_calls == 0
        assert [episode.episode_number for episode in review.episodes] == [1, 2]
        assert [part.duration_seconds for part in review.episodes[0].clips] == [3, 2, 2]
        before, *unaffected = original.plan_data["complete_film"]["episodes"]
        after, *retained_episodes = revised.plan_data["complete_film"]["episodes"]
        assert len(unaffected) == 1 and retained_episodes == unaffected
        assert after["clips"][0] == {**before["clips"][0], "duration_seconds": 3}
        assert after["clips"][1:] == before["clips"][1:]
        assert after["generations"] == before["generations"]
        carried = revised.plan_data["carried_receipts"]
        assert carried[film_episode_key(2)]["save_edit"] == retained
        for take in TAKES:
            assert "adopt_media" in carried[film_media_key(1, take.key)]


def _verify_mixed_export(mp4: Path, srt: Path) -> None:
    expected = "\n\n".join(
        f"{index + 1}\n00:00:{2 * index:02},000 --> 00:00:{2 * index + 2:02},000\n{take.text}"
        for index, take in enumerate(TAKES)
    )
    assert srt.read_text(encoding="utf-8").strip() == expected
    response = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
         "-i", str(mp4), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE),
         "-f", "s16le", "pipe:1"],
        check=True, capture_output=True, timeout=25,
    )
    samples = [value for (value,) in iter_unpack("<h", response.stdout)]
    assert abs(len(samples) / RATE - 6) < .08
    for i, take in enumerate(TAKES):
        start = round((i * 2 + .25) * RATE)
        segment = samples[start:start + RATE]
        assert max(abs(value) for value in segment) > 2500
        crossings = sum(a < 0 <= b for a, b in zip(segment, segment[1:], strict=False))
        assert abs(crossings - take.tone) < 15, (take.key, crossings)
    # Short speech is padded, not stretched or continued into the next person.
    assert max(abs(value) for value in samples[round(1.70 * RATE):round(1.91 * RATE)]) < 550


@pytest.mark.parametrize(
    ("overlong", "withdraw_picture"),
    [(False, None), (True, None), (True, "before"), (True, "after")],
    ids=["deliver", "fit-existing-dialogue", "withdraw-before-read", "withdraw-after-read"],
)
async def test_ordinary_film_keeps_two_dialogue_speakers_and_independent_narration(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    overlong: bool, withdraw_picture: str | None,
) -> None:
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    local_render = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: local_render)
    public_network = AsyncMock(side_effect=AssertionError("unmocked upstream"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", public_network)

    project, actor, thread = await seed_master_run_project(
        session, work_type="serial_comic" if overlong else "single_comic",
    )
    if overlong:
        # Synthetic text only. The established voice destination still resolves locally.
        project.allow_external_cloud = True
        project.planned_episode_count = 2
    await select_access_scope(session, user_id=actor.id, workspace_id=project.workspace_id,
                              project_id=project.id)
    if overlong:
        # An existing exact serial plan must use a single approved formal storyline.
        combined = f"{STORY}\n\n{OTHER_STORY}"
        draft = await create_story_proposal(
            session, project_id=project.id, actor=actor, brief="", filename="pilot.md",
            draft_text=combined, idempotency_key="approved-two-episode-fixture",
        )
        accepted = await ProposalService(session, actor=actor).partial_apply(
            project=project, proposal_id=draft.proposal.id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item.id, decision="accepted") for item in draft.items
            ]),
        )
        assert not accepted.failed
        episode_id = await session.scalar(select(Episode.id).where(
            Episode.project_id == project.id, Episode.episode_number == 1,
        ))
        script_document_id = await session.scalar(select(ScriptDocument.id).where(
            ScriptDocument.project_id == project.id,
            ScriptDocument.content_hash == sha256(combined.encode()).hexdigest(),
        ))
        assert episode_id is not None and script_document_id is not None
    else:
        imported = await import_script(
            session, project_id=project.id, actor_id=actor.id, filename="synthetic-comic.md",
            text=STORY, actor=actor, authored_by_owner=True,
        )
        episode_id, script_document_id = imported.episode_id, imported.script_document_id
    shots = (await session.scalars(select(Shot).join(Scene, Scene.id == Shot.scene_id).where(
        Scene.episode_id == episode_id, Shot.project_id == project.id,
    ).order_by(Shot.shot_number))).all()
    assert [shot.dialogue for shot in shots] == [TAKES[0].text, TAKES[2].text]
    characters = [
        await seed_narration_still(
            session, project, actor, store, key=key, name=name, color=color, kind="character",
        )
        for key, name, color in (
            ("zhou", "小舟", (189, 52, 50)), ("lan", "阿岚", (60, 140, 110)),
        )
    ]
    scene = await seed_narration_still(session, project, actor, store, key="bridge")
    config = await seed_local_narrator(session, project, actor)
    assert config.binding_id is not None
    # Destination declaration is workspace-scoped; select this project again.
    await select_access_scope(session, user_id=actor.id, workspace_id=project.workspace_id,
                              project_id=project.id)
    tool = ToolExecutor(async_sessionmaker(session.bind), run_production_factory=ProductionRunFacts)
    context = ToolContext(
        actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        turn_id=uuid4(), thread_id=thread.id, scope_type="project", scope_entity_id=project.id,
    )
    if not overlong:
        await _save_cast(session, project, actor, thread, shots, characters, {1: {0, 1}})
        ambiguous = await tool.execute(
            name="shot_get", arguments={"shot_id": str(shots[0].id)}, call_id="ambiguous-speaker",
            context=context,
        )
        assert ambiguous.ok and ambiguous.data and "saved_dialogue_speaker" not in ambiguous.data

    await _save_cast(session, project, actor, thread, shots, characters, {1: {0}, 2: {1}})
    speakers, speaker_sources = {}, {}
    for shot, member in zip(shots, characters, strict=True):
        observed = await tool.execute(
            name="shot_get", arguments={"shot_id": str(shot.id)},
            call_id=f"read-{shot.shot_number}", context=context,
        )
        assert observed.ok and observed.data and observed.data["dialogue"] == shot.dialogue
        speaker = observed.data["saved_dialogue_speaker"]
        assert speaker["asset_id"] == member["asset_id"]
        assert speaker["asset_version_id"] == member["asset_version_id"]
        assert speaker["version_number"] == 1
        speakers[shot.shot_number] = speaker
        receipt = observed.model_dump(mode="json")
        exact_asset = UUID(member["asset_id"])
        [read] = asset_reads("shot_get", receipt, turn_id=context.turn_id)
        assert read.asset_id == exact_asset and read.origin_turn_id == context.turn_id
        speaker_sources[shot.shot_number] = (read,)
        await require_asset_reads(session, project.id, (read,))

    if not overlong:
        # Negative fixtures model private/revoked or obsolete saved identities,
        # never a permission grant. Another visible participant cannot stand in.
        saved_role = shots[0]
        original_state = deepcopy(saved_role.director_state)
        local_asset = await session.get(Asset, UUID(characters[0]["asset_id"]))
        assert local_asset is not None
        local_asset.allow_ai = False
        await session.commit()
        # The old, valid receipt must also fail at the shared model-source recheck.
        with pytest.raises(ValidationAppError) as revoked:
            await require_asset_reads(session, project.id, speaker_sources[1])
        assert revoked.value.details["code"] == "SOURCE_USE_AI_DISABLED"
        hidden = await tool.execute(
            name="shot_get", arguments={"shot_id": str(saved_role.id)},
            call_id="hidden-speaker", context=context,
        )
        assert hidden.ok and hidden.data and "saved_dialogue_speaker" not in hidden.data
        assert not asset_reads("shot_get", hidden.model_dump(mode="json"), turn_id=context.turn_id)
        human = await FilmProduction(session).describe_dialogue_speakers(
            project_id=project.id, version_ids={UUID(characters[0]["asset_version_id"])},
        )
        assert human[UUID(characters[0]["asset_version_id"])].display_name == "小舟"
        local_asset.allow_ai = True
        await session.commit()

        other_project = await ProjectService(session).create_project(
            work_type="single_comic", workspace_id=project.workspace_id, name="其他合成项目",
            aspect_ratio="9:16", actor=actor,
        )
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id,
            project_id=other_project.id,
        )
        foreign = await seed_narration_still(
            session, other_project, actor, store, key="other-project-cast",
            name="外部项目角色", kind="character",
        )
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        for reason, asset_id, version_id in (
            ("missing", str(uuid4()), str(uuid4())),
            ("other-project", foreign["asset_id"], foreign["asset_version_id"]),
        ):
            corrupt = deepcopy(original_state)
            corrupt["production_participations"][0].update(
                asset_id=asset_id, asset_version_id=version_id,
            )
            saved_role.director_state = corrupt
            await session.commit()
            missing = await tool.execute(
                name="shot_get", arguments={"shot_id": str(saved_role.id)},
                call_id=f"{reason}-speaker", context=context,
            )
            assert missing.ok and missing.data and "saved_dialogue_speaker" not in missing.data
        saved_role.director_state = original_state
        await session.commit()

    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1" and request.url.path == "/v1/audio/speech"
        payload = json.loads(request.content)
        take = next(item for item in TAKES if item.text == payload["input"])
        assert payload["voice"] == take.voice
        seconds = (3 if overlong else 1.5) if take.shot_number == 1 else 2
        requests.append(take.key)
        return httpx.Response(200, content=_tone(take, seconds),
                              headers={"Content-Type": "audio/wav"})

    async def isolated_adapter(spec, **_):
        return build_voice_model_adapter(
            spec, base_url=SPEECH_ORIGIN, api_key="synthetic",
            transport=httpx.MockTransport(respond),
        )

    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", isolated_adapter)
    pictures = (characters[0], scene, characters[1])
    proposed = _draft(config.binding_id, pictures, speakers)
    if overlong:
        proposed["complete_film"]["episodes"].append({
            "episode_number": 2, "title": "Across the bridge", "story_markdown": OTHER_STORY,
            "clips": [{"source": scene, "duration_seconds": 2, "subtitle": "A still river."}],
        })
    production = FilmProduction(session)
    run_production = ProductionRunFacts(session)
    service = MasterRunService(session, actor=actor, project=project,
                               film_production=production, run_production=run_production)
    turn = await seed_master_run_turn(session, project, actor, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="三段有声合成漫剧")

    wrong = deepcopy(proposed)
    wrong["complete_film"]["episodes"][0]["generations"][0]["execution"][
        "speaker_asset_version_id"
    ] = speakers[2]["asset_version_id"]
    wrong_film = DeliveryPlanProposalInput.model_validate(wrong).complete_film
    assert wrong_film is not None
    with pytest.raises(ValidationAppError) as invalid:
        await service.propose_complete_film(
            turn, film=wrong_film, source_basis=AgentSourceBasis(), max_provider_calls=3,
        )
    assert invalid.value.details["code"] == "COMPLETE_FILM_DIALOGUE_SPEAKER_UNAVAILABLE"
    assert not await service.list_plans(run.id) and not requests

    film = DeliveryPlanProposalInput.model_validate(proposed).complete_film
    assert film is not None
    plan, proposal_id = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(), max_provider_calls=3,
    )
    preview = await service.complete_film_preview(plan)
    assert preview is not None and preview.new_provider_calls == preview.max_provider_calls == 3
    for take in TAKES:
        facts = preview.episodes[0].generation_facts[take.key]
        assert facts.effective_prompt == take.text
        assert facts.voice_execution is not None and facts.voice_execution.voice == take.voice
        assert facts.egress.destination_revision_id == config.destination_revision_id
        if take.shot_number is None:
            assert facts.dialogue_speaker is None and facts.narration_scope is not None
        else:
            assert facts.dialogue_speaker is not None and facts.narration_scope is None
            assert facts.dialogue_speaker.model_dump(mode="json") == speakers[take.shot_number]
    assert await session.scalar(select(NodeRun.id)) is None and not requests

    # The fixture created the original typed plan directly; only the replacement comes
    # through an ordinary Director turn. Treat the original planning turn as settled.
    turn.status = "completed"
    turn.wait_reason = "completed"
    await session.commit()
    await _confirm_in_director(
        session, project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
        proposal_id=proposal_id, decision_id=plan.decision_ref, run_id=run.id, plan_id=plan.id,
        preview=preview,
    )
    assert not requests and await session.scalar(select(ProviderOperation.id)) is None

    flows = service._flows()
    instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}

    async def advance(key):
        await _advance_complete_film(
            session, actor=actor, project=project, service=flows, instance=instances[key],
            execute_step=execute_complete_film_step, film_production=production,
        )
        return await flows.complete_film_receipts(instances[key].id)

    adopted_story = (await advance(STORY_FLOW_KEY))["apply_story"]["episodes"]["1"]
    assert UUID(adopted_story["script_document_id"]) == script_document_id
    assert adopted_story["narration_segments"] == {
        TAKES[1].key: sha256(TAKES[1].text.encode()).hexdigest(),
    }
    # Complete production deliberately out of edit order: story/receipts decide placement.
    for take in reversed(TAKES):
        flow = film_media_key(1, take.key)
        media = await advance(flow)
        assert "generate_media" in media, [
            (step.step_key, step.status, step.wait_reason)
            for step in await flows.steps(instances[flow].id)
        ]
        queued = media["generate_media"]
        node = await session.get(NodeRun, UUID(queued["node_run_id"]))
        assert node is not None
        await execute_media_node_run(session, node_run_id=node.id, store=store,
                                     before_planned_dispatch=require_planned_node_run)
        selection = (await advance(flow))["adopt_media"]["voice_selection"]
        if take.shot_number is None:
            assert "shot_id" not in selection and "shot_id" not in node.input_snapshot
            assert selection["narration_target"]["episode_id"] == str(episode_id)
            assert selection["narration_target"]["approval"]["clip_ordinal"] == 2
        else:
            assert selection["shot_id"] == str(shots[take.shot_number - 1].id)
            assert node.input_snapshot["film_generation"]["execution"][
                "speaker_asset_version_id"
            ] == speakers[take.shot_number]["asset_version_id"]
    assert requests == [take.key for take in reversed(TAKES)]

    episode = film_episode_key(1)
    edit = await advance(episode)
    if overlong:
        assert "save_edit" not in edit and "queue_export" not in edit
        state = await service.complete_film_preview(plan)
        assert state is not None
        [waiting] = [step for step in state.episodes[0].steps if step.key == "save_edit"]
        assert waiting.wait_reason == "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
        assert waiting.receipt is not None
        assert waiting.receipt["voice_duration_mismatch"] == {
            "voice_duration_seconds": 3.0, "clip_duration_seconds": 2.0,
        }
        assert await session.scalar(select(ProviderOperation.id).where(
            ProviderOperation.operation_kind == "final_film.compose",
        )) is None
    else:
        assert "save_edit" in edit
        render = (await advance(episode))["queue_export"]
        await execute_media_node_run(session, node_run_id=UUID(render["node_run_id"]), store=store,
                                     before_planned_dispatch=require_planned_node_run)
        delivered = (await advance(episode))["deliver"]
        mp4, srt = tmp_path / "mixed.mp4", tmp_path / "mixed.srt"
        for path, field in ((mp4, "artifact_id"), (srt, "subtitle_artifact_id")):
            artifact = await session.get(Artifact, UUID(delivered[field]))
            assert artifact is not None
            data = await store.get_bytes(object_key=artifact.object_key)
            assert sha256(data).hexdigest() == artifact.content_hash
            path.write_bytes(data)
        _verify_mixed_export(mp4, srt)

    for key in instances:
        await advance(key)
    if overlong:
        saved = await flows.complete_film_receipts(instances[film_episode_key(2)].id)
        withdraw_after_read = None
        if withdraw_picture is not None:
            picture = await session.get(AssetVersionReference, UUID(
                characters[0]["asset_version_reference_id"],
            ))
            assert picture is not None
            if withdraw_picture == "before":
                await SourceUseService(session, actor=actor, project=project).declare(
                    artifact_id=picture.artifact_id, state="revoked", allowed_uses=[],
                    statement="Do not extend a still whose original source is now withdrawn.",
                    request_key="withdraw-original-timing-still",
                )
                await session.commit()
            else:
                withdraw_after_read = picture.artifact_id
        await _preview_timing_repair(
            session, project=project, actor=actor, thread=thread, run=run, plan=plan,
            retained=saved["save_edit"], expect_draft=withdraw_picture is None,
            withdraw_after_read=withdraw_after_read, monkeypatch=monkeypatch,
        )
    assert requests == [take.key for take in reversed(TAKES)]
    public_network.assert_not_called()
