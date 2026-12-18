"""Pin the actual proposal schema blocker, not an arbitrary invalid input."""

from io import BytesIO
from uuid import uuid4
from wave import open as open_wave

import pytest
from app.director.agent_proposals import DeliveryPlanProposalInput
from pydantic import ValidationError
from tests.fixtures.film_narration import film_proposal, seed_local_narrator, synthetic_wav
from tests.fixtures.final_film_seed import _seed_project


def test_film_tool_requires_a_character_for_the_only_draft_voice_variant() -> None:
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
