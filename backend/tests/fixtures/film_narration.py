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


def institutional_narration_proposal(
    visual: dict[str, object], *, voice_binding: UUID,
) -> dict[str, object]:
    from tests.fixtures.institution_narration import CLIP_MS, SEGMENTS

    story = "\n".join([
        "# Episode 1 — 古城灯会",
        *(f"{item.source_kind}：{item.source_title}（合成资料）" for item in SEGMENTS),
        *(f"旁白[{item.key}]：{item.text}" for item in SEGMENTS),
        "## Scene 1 — 水巷 / night",
        "### Shot 1 — wide",
        "Visual: 已许可的灯会静图，没有出镜角色。",
        "Duration: 4",
    ])
    return {
        "complete_film": {"title": "古城灯会", "episodes": [{
            "episode_number": 1, "title": "古城灯会", "story_markdown": story,
            "clips": [{
                "source": visual, "subtitle": item.text, "duration_seconds": CLIP_MS / 1000,
                "audio_source": {"kind": "generated_media", "generation_key": item.key},
            } for item in SEGMENTS],
            "generations": [{
                "key": item.key, "selection_rule": "approved_plan_technical_selection_v1",
                "execution": {
                    "stage": "voice", "mode_id": "narration", "language": "zh-CN",
                    "prompt": item.text, "requested_binding_id": str(voice_binding),
                    "voice_id": "v1", "rate_percent": 0,
                },
            } for item in SEGMENTS],
        }]},
        "max_provider_calls": len(SEGMENTS),
    }


async def seed_narration_still(session, project, actor, store):
    from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
    from app.assets.models import AssetVersionReference
    from app.assets.source_use import SourceUseService
    from app.execution.models import Artifact
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (64, 36), (122, 66, 20)).save(buffer, format="PNG")
    stored = await store.put_bytes(
        object_key=f"projects/{project.id}/synthetic/lantern.png",
        mime_type="image/png", data=buffer.getvalue(),
    )
    artifact = Artifact(
        project_id=project.id, artifact_type="image", storage_state="available",
        mime_type="image/png", object_key=stored.object_key, content_hash=stored.content_hash,
        byte_size=stored.byte_size, width=64, height=36,
    )
    session.add(artifact)
    await session.flush()
    await SourceUseService(session, actor=actor, project=project).declare(
        artifact_id=artifact.id, allowed_uses=["creation", "export"],
        statement="合成试片仅许可本地制作与导出", request_key="narration-picture-use",
    )
    receipt = await AssetFromArtifactService(session).create_with_receipt(
        project_id=project.id, actor=actor, request_key="narration-picture-adopt",
        request=AssetFromArtifactRequest(
            kind="image", name="合成灯会静图", artifact_id=artifact.id,
        ),
    )
    reference = (await session.scalars(select(AssetVersionReference).where(
        AssetVersionReference.asset_version_id == receipt.asset_version_id,
    ))).one()
    return {"kind": "asset_version", "asset_id": str(receipt.asset_id),
            "asset_version_id": str(receipt.asset_version_id),
            "asset_version_reference_id": str(reference.id)}
