from datetime import UTC, datetime
from uuid import UUID

from app.api.schemas.scenes import SceneWorkspaceRead
from app.api.v1.storyboard import read_animatic_dialogue_track
from app.assets.from_artifact_service import scene_dialogue_tracks
from app.execution.models import Artifact, GraphNode, NodeRun
from app.workbench.scene_service import SceneWorkspaceService
from sqlalchemy import select

from fixtures.final_film_seed import _seed_renderable_final_film


async def test_scene_only_returns_current_pinned_dialogue_input(session):
    project, user, _, shots, _ = await _seed_renderable_final_film(session, canonical_graph=True)
    shot = shots[0]
    combined = await session.get(Artifact, shot.formal_composite_artifact_id)
    producer = await session.get(NodeRun, combined.produced_by_run_id)
    media = dict(producer.input_snapshot["media_inputs"])
    sound = await session.get(Artifact, UUID(media["voice"]["artifact_id"]))
    node = await session.scalar(
        select(GraphNode).where(
            GraphNode.graph_version_id == producer.graph_version_id, GraphNode.node_key == "voice"
        )
    )
    run = NodeRun(
        project_id=project.id,
        graph_node_id=node.id,
        graph_version_id=node.graph_version_id,
        attempt_no=1,
        idempotency_key="synthetic-spoken",
        input_hash="1" * 64,
        status="completed",
        created_by=user.id,
        result_artifact_id=sound.id,
        input_snapshot={
            "shot_id": str(shot.id),
            "dialogue": shot.dialogue,
            "voice_execution": {"engine": "voice_model"},
        },
    )
    session.add(run)
    await session.flush()
    shot.director_state = {
        "audio_artifact_id": str(combined.id),
        "voice": {"artifact_id": "dirty-id"},
    }
    voice = {**media["voice"], "source_node_run_id": str(run.id)}
    producer.input_snapshot = {**producer.input_snapshot, "media_inputs": {**media, "voice": voice}}
    await session.flush()
    result = await SceneWorkspaceService(session).get_workspace(
        project_id=project.id, scene_id=shot.scene_id, actor=user
    )
    track = SceneWorkspaceRead.model_validate(result).dialogue_tracks[str(shot.id)]
    assert await read_animatic_dialogue_track(project.id, shot.id, user, session) == track
    assert track.status == "available" and track.artifact_id == sound.id
    assert track.content_hash == sound.content_hash and track.voice_run_id == run.id
    assert track.composite_artifact_id == combined.id and track.video_artifact_id != combined.id

    async def status():
        await session.flush()
        return (await scene_dialogue_tracks(session, project.id, [shot]))[str(shot.id)]

    producer.input_snapshot = {
        **producer.input_snapshot,
        "media_inputs": {**media, "voice": {**voice, "artifact_id": "not-a-uuid"}},
    }
    assert await status() == {"status": "unavailable"}
    producer.input_snapshot = {**producer.input_snapshot, "media_inputs": {**media, "voice": voice}}
    run.input_snapshot = {**run.input_snapshot, "voice_execution": {"engine": "pcm-silence"}}
    assert await status() == {"status": "no_dialogue"}
    run.input_snapshot = {**run.input_snapshot, "voice_execution": {"engine": "voice_model"}}
    sound.deleted_at = datetime.now(UTC)
    assert await status() == {"status": "unavailable"}
    sound.deleted_at = None
    sound.mime_type = "video/mp4"
    assert await status() == {"status": "unavailable"}
    sound.mime_type = "audio/wav"
    current_video = shot.formal_video_artifact_id
    shot.formal_video_artifact_id = combined.id
    assert await status() == {"status": "unavailable"}
    shot.formal_video_artifact_id = current_video
    shot.dialogue = "new text"
    assert await status() == {"status": "unavailable"}
    shot.formal_composite_artifact_id = None
    assert await status() == {"status": "not_pinned"}
