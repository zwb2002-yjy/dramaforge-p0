"""Saved-story plans reuse original bytes and exact current shot facts."""

from hashlib import sha256
from uuid import uuid4

import pytest
from app.assets.models import ScriptDocument, Shot
from app.assets.script_import import import_script, serial_draft_parts
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    existing_story_receipt,
    saved_story_matches,
)
from app.director.master_runs import MasterRunService
from app.director.saved_film_plan import SavedFilmPlanInput, compile_saved_film
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.shared.errors import ConflictError, ValidationAppError
from sqlalchemy import func, select
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn

FIRST = "# Episode 1 — First\n## Scene 1 — Hall / night\n### Shot 1 — wide\nVisual: lantern"
SECOND = "# Episode 2 — Second\n## Scene 1 — Bridge / night\n### Shot 1 — wide\nVisual: paper"
ORIGINAL = FIRST + "\n" + SECOND + "\n"


def _film(*, parts=(FIRST, SECOND)) -> CompleteFilmPlanInput:
    source = {
        "kind": "public_material", "publication_id": str(uuid4()),
        "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4()),
    }
    return CompleteFilmPlanInput.model_validate({
        "title": "Saved work",
        "episodes": [
            {"episode_number": number, "title": "Episode", "story_markdown": part,
             "clips": [{"source": source, "duration_seconds": 2}]}
            for number, part in enumerate(parts, 1)
        ],
    })


def test_saved_story_matches_exact_episode_slices_not_reconstructed_document() -> None:
    document = ScriptDocument(
        raw_text=ORIGINAL, content_hash=sha256(ORIGINAL.encode()).hexdigest(),
    )
    film = _film()
    # The old entire-string hash can never match this imported document.
    assert sha256(film.combined_story.encode()).hexdigest() != document.content_hash
    assert "".join(serial_draft_parts(ORIGINAL)) == ORIGINAL
    assert saved_story_matches(document, film)
    assert not saved_story_matches(
        document, _film(parts=(FIRST.replace("lantern", "lamp"), SECOND)),
    )
    assert not saved_story_matches(
        document, _film(parts=(FIRST.replace("Visual: ", "Visual:  "), SECOND)),
    )
    assert not saved_story_matches(document, _film(parts=(SECOND, FIRST)))
    assert not saved_story_matches(document, _film(parts=(FIRST,)))
    document.content_hash = "0" * 64
    assert not saved_story_matches(document, film)


def _selection(*, visual="reuse_video", version=1) -> SavedFilmPlanInput:
    return SavedFilmPlanInput.model_validate({
        "title": "Saved work",
        "audio_mode": "subtitle_only",
        "episodes": [{
            "episode_number": 1,
            "clips": [{
                "scene_number": 1, "shot_number": 1, "expected_version": version,
                "visual": visual, "subtitle": "Lantern",
            }],
        }],
    })


def test_compact_tool_selects_exactly_one_plan_and_requires_explicit_subtitle_only() -> None:
    selection = _selection()
    assert DeliveryPlanProposalInput(saved_film=selection).saved_film == selection
    with pytest.raises(ValueError):
        DeliveryPlanProposalInput(saved_film=selection, complete_film=_film())
    with pytest.raises(ValueError):
        SavedFilmPlanInput.model_validate({
            **selection.model_dump(mode="json"), "audio_mode": "automatic",
        })


async def _seed(session):
    project, user, thread = await seed_master_run_project(session, work_type="animation_promo")
    imported = await import_script(
        session, project_id=project.id, actor_id=user.id, filename="saved.md",
        text=FIRST + "\n", actor=user, authored_by_owner=True,
    )
    shot = await session.get(Shot, imported.shot_ids[0])
    assert shot is not None
    origin = await seed_master_run_turn(session, project, user, thread)
    run = await MasterRunService(session, actor=user, project=project).create_for_origin_turn(
        turn_id=origin.id, goal="Make the saved work",
    )
    return project, user, origin, run, shot, imported


async def test_saved_story_receipt_keeps_original_hash_and_version(session) -> None:
    project, _, _, _, _, imported = await _seed(session)
    film = _film(parts=(FIRST,))
    receipt = await existing_story_receipt(session, project_id=project.id, film=film)
    assert receipt is not None
    observed = receipt["episodes"]["1"]
    assert observed["script_document_id"] == str(imported.script_document_id)
    assert observed["story_hash"] == sha256((FIRST + "\n").encode()).hexdigest()
    assert await existing_story_receipt(
        session, project_id=project.id, film=_film(parts=(FIRST.replace("lantern", "lamp"),)),
    ) is None


async def test_compact_plan_scope_and_budget_fail_before_production(session) -> None:
    project, owner, turn, run, shot, _ = await _seed(session)
    with pytest.raises(ConflictError, match="镜头版本"):
        await compile_saved_film(
            session, project=project, actor=owner, run=run, turn=turn,
            selection=_selection(visual="generate_video", version=shot.version + 1),
            max_provider_calls=1,
        )
    with pytest.raises(ValidationAppError, match="次数上限"):
        await compile_saved_film(
            session, project=project, actor=owner, run=run, turn=turn,
            selection=_selection(visual="generate_video", version=shot.version),
            max_provider_calls=0,
        )
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0
    assert await session.scalar(select(func.count()).select_from(Artifact)) == 0

async def test_compact_plan_expands_current_formal_shot_and_keeps_original_story(session) -> None:
    project, owner, turn, run, shot, imported = await _seed(session)
    artifact = Artifact(
        project_id=project.id, artifact_type="video", storage_state="available",
        object_key=f"saved-{uuid4().hex}", content_hash=sha256(b"saved").hexdigest(),
        mime_type="video/mp4", byte_size=5,
    )
    session.add(artifact)
    await session.flush()
    shot.formal_video_artifact_id = artifact.id
    await session.flush()
    film = await compile_saved_film(
        session, project=project, actor=owner, run=run, turn=turn,
        selection=_selection(version=shot.version), max_provider_calls=0,
    )
    [episode] = film.episodes
    [clip] = episode.clips
    assert episode.generations == [] and episode.story_markdown == FIRST
    assert clip.source.model_dump(mode="json", exclude_none=True) == {
        "kind": "shot_formal", "shot_id": str(shot.id), "artifact_id": str(artifact.id),
    }
    assert clip.subtitle == "Lantern"
    assert run.current_plan_id is None
    receipt = await existing_story_receipt(session, project_id=project.id, film=film)
    assert receipt is not None
    assert receipt["episodes"]["1"]["script_document_id"] == str(imported.script_document_id)
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0
    assert await session.scalar(select(func.count()).select_from(Artifact)) == 1
