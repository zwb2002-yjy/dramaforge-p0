"""Pin the actual proposal schema blocker, not an arbitrary invalid input."""

from io import BytesIO
from uuid import uuid4
from wave import open as open_wave

import pytest
from app.director.agent_proposals import DeliveryPlanProposalInput
from pydantic import ValidationError
from tests.fixtures.film_narration import film_proposal, seed_local_narrator, synthetic_wav
from tests.fixtures.final_film_seed import _seed_project


def test_film_tool_still_requires_an_exact_character_for_shot_dialogue() -> None:
    visual = {
        "kind": "asset_version",
        "asset_id": str(uuid4()),
        "asset_version_id": str(uuid4()),
        "asset_version_reference_id": str(uuid4()),
    }
    silent = DeliveryPlanProposalInput.model_validate(film_proposal(visual))
    assert silent.complete_film is not None
    [episode] = silent.complete_film.episodes
    assert episode.generations == [] and silent.max_provider_calls == 0

    with pytest.raises(ValidationError) as caught:
        DeliveryPlanProposalInput.model_validate(film_proposal(visual, voice_binding=uuid4()))

    generation_path = ("complete_film", "episodes", 0, "generations", 0)
    errors = caught.value.errors(include_input=False, include_context=False, include_url=False)
    issues = [
        (issue["loc"][-1], issue["type"])
        for issue in errors
        if issue["loc"][:len(generation_path)] == generation_path
        and issue["loc"][-2:-1] == ("CompleteFilmDraftVoiceExecution",)
    ]
    # The other discriminant branches need their own fields; this exact voice branch
    # has no issue with the prompt, mode, binding or speed. It demands a character.
    assert issues == [("speaker_asset_version_id", "missing")], errors


async def test_narration_fixture_has_local_voice_and_valid_pcm_without_opening_cloud(session):
    project, actor = await _seed_project(session)
    spec = await seed_local_narrator(session, project, actor)
    assert spec.destination_revision_id is not None
    assert not project.allow_external_cloud
    with open_wave(BytesIO(synthetic_wav()), "rb") as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 16000)
        assert audio.getnframes() == 16000 and any(audio.readframes(16000))


@pytest.mark.parametrize("invalid", ["shot", "speaker", "caption", "unbound-text"])
def test_independent_narration_never_infers_a_character_or_uncited_text(invalid):
    from app.contracts.production_film import CompleteFilmNarrationGeneration
    from tests.fixtures.film_narration import institutional_narration_proposal

    visual = {key: str(uuid4()) for key in ("asset_id", "asset_version_id",
                                          "asset_version_reference_id")}
    base = institutional_narration_proposal({"kind": "asset_version", **visual},
                                            voice_binding=uuid4())
    parsed = DeliveryPlanProposalInput.model_validate(base)
    assert parsed.complete_film is not None
    assert all(isinstance(item, CompleteFilmNarrationGeneration)
               for item in parsed.complete_film.episodes[0].generations)
    [episode] = base["complete_film"]["episodes"]
    if invalid == "shot":
        episode["generations"][0]["draft_shot"] = {"scene_number": 1, "shot_number": 1}
    elif invalid == "speaker":
        episode["generations"][0]["execution"]["speaker_asset_version_id"] = str(uuid4())
    elif invalid == "caption":
        episode["clips"][0]["subtitle"] = "不相符的字幕"
    else:
        episode["story_markdown"] = episode["story_markdown"].replace(
            "旁白[stone-bridge]", "旁白[other]",
        )
    with pytest.raises(ValidationError):
        DeliveryPlanProposalInput.model_validate(base)


@pytest.mark.parametrize("failure", [None, "story_changed", "destination_changed", "too_long"])
async def test_real_episode_narration_production_and_render(
    session, monkeypatch, tmp_path, failure,
):
    import json
    from hashlib import sha256
    from unittest.mock import AsyncMock
    from uuid import UUID

    import httpx
    from app.access.guard import select_access_scope
    from app.access.models import Workspace
    from app.assets.models import Asset, Episode, ScriptDocument, Shot
    from app.director.agent_sources import AgentSourceBasis
    from app.director.business_flow_worker import _advance_complete_film
    from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key, film_media_key
    from app.director.master_runs import MasterRunService
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.execution.models import Artifact, NodeRun, ProviderOperation
    from app.execution.product_path import execute_media_node_run
    from app.production import timeline_renderer
    from app.production.application.run_facts import ProductionRunFacts
    from app.production.film_port import FilmProduction
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.models import ProviderConnection, ProviderModelBinding
    from app.providers.speech_runtime import build_voice_model_adapter
    from app.shared.errors import ConflictError
    from app.storage import minio_store
    from app.workers.complete_film import execute_complete_film_step
    from app.workers.planned_dispatch import require_planned_node_run
    from sqlalchemy import select
    from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
    from tests.fixtures.film_narration import (
        SPEECH_ORIGIN,
        institutional_narration_proposal,
        seed_narration_still,
    )
    from tests.fixtures.institution_narration import SEGMENTS, speech_wav, verify_artifacts

    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    real_render = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: real_render)
    plain_network = AsyncMock(side_effect=AssertionError("unmocked upstream"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", plain_network)
    project, actor, thread = await seed_master_run_project(session, work_type="animation_promo")
    await select_access_scope(session, user_id=actor.id, workspace_id=project.workspace_id,
                              project_id=project.id)
    config = await seed_local_narrator(session, project, actor)
    assert config.binding_id is not None
    picture = await seed_narration_still(session, project, actor, store)
    requested = DeliveryPlanProposalInput.model_validate(institutional_narration_proposal(
        picture, voice_binding=config.binding_id,
    ))
    film = requested.complete_film
    assert film is not None

    received = []

    async def speech(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["voice"] == "v1"
        key, wave = speech_wav(body["input"])
        if failure == "too_long" and key == SEGMENTS[0].key:
            from wave import open as open_wav

            with open_wav(BytesIO(wave), "rb") as original:
                params, payload = original.getparams(), original.readframes(original.getnframes())
            buffer = BytesIO()
            with open_wav(buffer, "wb") as output:
                output.setparams(params)
                output.writeframes(payload * 2)
            wave = buffer.getvalue()
        received.append(key)
        return httpx.Response(200, content=wave, headers={"Content-Type": "audio/wav"})

    adapter = build_voice_model_adapter(
        config, base_url=SPEECH_ORIGIN, api_key="fixture", transport=httpx.MockTransport(speech),
    )
    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter",
                        AsyncMock(return_value=adapter))
    production = FilmProduction(session)
    run_production = ProductionRunFacts(session)
    service = MasterRunService(session, actor=actor, project=project,
                               film_production=production, run_production=run_production)
    turn = await seed_master_run_turn(session, project, actor, thread)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="制作无角色的古城灯会试片")
    plan, proposal_id = await service.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(), max_provider_calls=2,
    )
    preview = await service.complete_film_preview(plan)
    assert preview is not None and preview.new_provider_calls == preview.max_provider_calls == 2
    for item in SEGMENTS:
        facts = preview.episodes[0].generation_facts[item.key]
        assert facts.narration_scope is not None and facts.narration_scope.segment_key == item.key
        assert (facts.narration_scope.text_hash, facts.effective_prompt) == (
            sha256(item.text.encode()).hexdigest(), item.text,
        )
        assert facts.egress.destination_revision_id == config.destination_revision_id
    assert await session.scalar(select(Episode.id)) is None
    assert await session.scalar(select(NodeRun.id)) is None
    assert received == []
    proposals = ProposalService(session, actor=actor, film_production=production,
                                run_production=run_production)
    decision = PartialApplyInput(decisions=[
        ProposalDecision(item_id=plan.decision_ref, decision="accepted"),
    ])
    applied = await proposals.partial_apply(project=project, proposal_id=proposal_id,
                                            apply_input=decision)
    assert applied.accepted == [plan.decision_ref], applied.failed
    assert await proposals.partial_apply(project=project, proposal_id=proposal_id,
                                         apply_input=decision) == applied
    assert received == [] and await session.scalar(select(ProviderOperation.id)) is None
    flows = service._flows()
    instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}

    async def advance(key):
        await _advance_complete_film(
            session, actor=actor, project=project, service=flows, instance=instances[key],
            execute_step=execute_complete_film_step, film_production=production,
        )
        return await flows.complete_film_receipts(instances[key].id)

    adoption = (await advance(STORY_FLOW_KEY))["apply_story"]["episodes"]["1"]
    assert set(adoption["narration_segments"]) == {item.key for item in SEGMENTS}
    assert list(await session.scalars(select(Asset.kind))) == ["image"]
    assert list(await session.scalars(select(Shot.dialogue))) == [""]
    for item in SEGMENTS:
        key = film_media_key(1, item.key)
        generated = (await advance(key))["generate_media"]
        node_id = UUID(generated["node_run_id"])
        assert "shot_id" not in generated and generated["narration_target"]["episode_id"] == (
            adoption["episode_id"]
        )
        assert (await advance(key))["generate_media"] == generated
        if failure == "story_changed":
            document = await session.get(ScriptDocument, UUID(adoption["script_document_id"]))
            assert document is not None
            document.raw_text = document.raw_text.replace(item.text, "变更但未重新确认。")
            document.content_hash = sha256(document.raw_text.encode()).hexdigest()
            document.version += 1
            await session.flush()
            queued = await session.get(NodeRun, node_id)
            assert queued is not None
            with pytest.raises(ConflictError):
                await require_planned_node_run(session, queued)
            assert await session.scalar(select(ProviderOperation.id)) is None and received == []
            return
        if failure == "destination_changed":
            binding = await session.get(ProviderModelBinding, config.binding_id)
            assert binding is not None
            connection = await session.get(ProviderConnection, binding.connection_id)
            workspace = await session.get(Workspace, project.workspace_id)
            assert connection is not None and workspace is not None
            changed = await DestinationService(session, actor=actor, workspace=workspace).declare(
                binding_ref=str(binding.id), expected_revision=1, processing_location="local",
                expected_configuration_hash=destination_configuration_hash(binding, connection),
                purposes=["voice_generation", "reference_delivery"],
            )
            assert changed.id != config.destination_revision_id
            await select_access_scope(session, user_id=actor.id, workspace_id=project.workspace_id,
                                      project_id=project.id)
            queued = await session.get(NodeRun, node_id)
            assert queued is not None
            with pytest.raises(ConflictError) as stale:
                await require_planned_node_run(session, queued)
            assert stale.value.details["code"] == "PLANNED_EXECUTION_STALE"
            assert await session.scalar(select(ProviderOperation.id)) is None and received == []
            return
        await execute_media_node_run(session, node_run_id=node_id, store=store,
                                     before_planned_dispatch=require_planned_node_run)
        picked = (await advance(key))["adopt_media"]["voice_selection"]
        assert "shot_id" not in picked
        assert picked["narration_target"] == generated["narration_target"]
    assert received == [item.key for item in SEGMENTS]

    episode_key = film_episode_key(1)
    if failure == "too_long":
        assert "save_edit" not in await advance(episode_key)
        blocked = await service.complete_film_preview(plan)
        assert blocked is not None
        [waiting] = [step for step in blocked.episodes[0].steps if step.key == "save_edit"]
        assert (waiting.wait_reason, waiting.retryable) == (
            "COMPLETE_FILM_VOICE_DURATION_MISMATCH", False,
        )
        assert waiting.receipt is not None and waiting.receipt["voice_duration_mismatch"] == {
            "voice_duration_seconds": 4.0, "clip_duration_seconds": 2.0,
        }
        assert await session.scalar(select(ProviderOperation.id).where(
            ProviderOperation.operation_kind == "final_film.compose",
        )) is None
        return
    assert "save_edit" in await advance(episode_key)
    render = (await advance(episode_key))["queue_export"]
    await execute_media_node_run(session, node_run_id=UUID(render["node_run_id"]), store=store,
                                 before_planned_dispatch=require_planned_node_run)
    delivered = (await advance(episode_key))["deliver"]
    mp4, srt = tmp_path / "narration.mp4", tmp_path / "narration.srt"
    for path, field in ((mp4, "artifact_id"), (srt, "subtitle_artifact_id")):
        output = await session.get(Artifact, UUID(delivered[field]))
        assert output is not None
        path.write_bytes(await store.get_bytes(object_key=output.object_key))
    verify_artifacts(mp4, srt)
    for key in instances:
        await advance(key)
    assert received == [item.key for item in SEGMENTS]
    assert sorted(await session.scalars(select(ProviderOperation.operation_kind))) == [
        "final_film.compose", "voice.generate", "voice.generate",
    ]
    plain_network.assert_not_called()
