"""Synthetic inputs shared by the empty-project narration baseline."""

from io import BytesIO
from struct import pack
from uuid import UUID
from wave import open as open_wave

from app.access.models import Project, User, Workspace
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import ProviderConnection, ProviderModelBinding
from app.providers.voice_config import freeze_project_voice
from app.shared.voice import VoiceExecutionSpec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.final_film_seed import _seed_voice_binding

SPEECH_ORIGIN = "http://127.0.0.1:9"
NARRATION = "沿着旧水巷，听灯火与流水的故事。"
TITLE = "水巷灯会"
STORY = (
    f"# Episode 1 — {TITLE}\n"
    "## Scene 1 — 水巷 / night\n"
    "### Shot 1 — wide\n"
    "Visual: 固定静图，灯影映在水里。\n"
    "Duration: 2"
)


def film_proposal(
    visual: dict[str, object], *, voice_binding: UUID | None = None,
) -> dict[str, object]:
    clip: dict[str, object] = {
        "source": visual, "duration_seconds": 2, "subtitle": NARRATION,
    }
    generations = []
    if voice_binding is not None:
        key = "independent-narration"
        clip["audio_source"] = {"kind": "generated_media", "generation_key": key}
        generations.append({
            "key": key,
            # This is the real planned still in the story, not a placeholder persisted Shot.
            "draft_shot": {"scene_number": 1, "shot_number": 1},
            "selection_rule": "approved_plan_technical_selection_v1",
            "execution": {
                "stage": "voice", "mode_id": "speech", "prompt": NARRATION,
                "requested_binding_id": str(voice_binding), "voice_id": "v1", "rate_percent": 0,
                # A narrator cannot supply a character AssetVersion.
            },
        })
    return {
        "complete_film": {"title": TITLE, "episodes": [{
            "episode_number": 1, "title": TITLE, "story_markdown": STORY,
            "clips": [clip], "generations": generations,
        }]},
        "max_provider_calls": len(generations),
    }


async def seed_local_narrator(
    session: AsyncSession, project: Project, actor: User,
) -> VoiceExecutionSpec:
    """Build the existing voice binding with a proved local destination; no policy changes."""
    await _seed_voice_binding(session, project, actor, base_url=SPEECH_ORIGIN)
    profile = (await session.scalars(select(ProductionModelProfile).where(
        ProductionModelProfile.project_id == project.id,
    ))).one()
    binding = await session.get(ProviderModelBinding, profile.voice_model_binding_id)
    assert binding is not None
    connection = await session.get(ProviderConnection, binding.connection_id)
    workspace = await session.get(Workspace, project.workspace_id)
    assert connection is not None and workspace is not None
    await DestinationService(session, actor=actor, workspace=workspace).declare(
        binding_ref=str(binding.id), expected_revision=0, processing_location="local",
        expected_configuration_hash=destination_configuration_hash(binding, connection),
        purposes=["voice_generation"],
    )
    spec = await freeze_project_voice(session, project_id=project.id, director_state={})
    assert spec.binding_id == binding.id and spec.voice == "v1"
    return spec


def synthetic_wav() -> bytes:
    """A deterministic non-silent, one-second PCM response, not real speech."""
    buffer = BytesIO()
    with open_wave(buffer, "wb") as output:
        output.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        output.writeframes(pack("<32h", *([4096] * 16 + [-4096] * 16)) * 500)
    return buffer.getvalue()
