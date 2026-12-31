"""Final Film Timeline, queue boundary, retry, and Worker tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User
from app.assets.models import Episode, Shot
from app.delivery.models import Export, ExportItem
from app.editing.models import EditSession
from app.events.models import EventLog
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.final_film import (
    _load_timeline_refs,
    execute_final_film_node_run,
    queue_final_film_render,
)
from app.production.timeline_renderer import TimelineRenderClip, render_timeline
from app.runtime.scheduler import NodeRunScheduler
from app.shared.base import Base
from app.shared.errors import NotFoundError, ValidationAppError
from app.storage.minio_store import get_object_store, reset_object_store_for_tests
from app.workers.render_context import resolve_manual_render_context
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fixtures.final_film_seed import _fake_enqueue, _seed_project, _seed_renderable_final_film


async def _delivery_notice_count(session: AsyncSession, project_id: UUID) -> int:
    return int(await session.scalar(select(func.count()).select_from(EventLog).where(
        EventLog.project_id == project_id, EventLog.event_type == "delivery_facts_changed",
    )) or 0)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    reset_object_store_for_tests()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as db_session:
        yield db_session
    await engine.dispose()
    reset_object_store_for_tests()


async def test_final_film_releases_transaction_at_every_io_boundary(session, monkeypatch):
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    queued = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="io-boundaries",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    run = await session.get(NodeRun, queued.node_run_id)
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    store = get_object_store()
    original_get, original_put = store.iter_bytes, store.put_file
    original_render = render_timeline
    boundaries = []

    async def read(**kwargs):
        assert not session.in_transaction(), "input download holds a transaction"
        boundaries.append("read")
        async for chunk in original_get(**kwargs):
            yield chunk

    async def write(**kwargs):
        assert not session.in_transaction(), "output upload holds a transaction"
        boundaries.append("write")
        return await original_put(**kwargs)

    async def render(*args, **kwargs):
        assert not session.in_transaction(), "ffmpeg holds a transaction"
        boundaries.append("render")
        return await original_render(*args, **kwargs)

    monkeypatch.setattr(store, "iter_bytes", read)
    monkeypatch.setattr(store, "put_file", write)
    monkeypatch.setattr("app.production.timeline_renderer.render_timeline", render)
    await execute_final_film_node_run(session, run=run, node=node, obj_store=store)
    assert {"read", "render", "write"} <= set(boundaries)


async def test_crashed_upload_is_journaled_and_cleanup_failure_is_retried(session, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.production.final_film_uploads import cleanup_final_film_uploads

    class ProcessKilled(BaseException):
        pass

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    queued = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="crashed-upload",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    run = await session.get(NodeRun, queued.node_run_id)
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    store = get_object_store()
    original_put = store.put_file

    async def kill_after_remote_write(**kwargs):
        await original_put(**kwargs)
        raise ProcessKilled()

    monkeypatch.setattr(store, "put_file", kill_after_remote_write)
    with pytest.raises(ProcessKilled):
        await execute_final_film_node_run(session, run=run, node=node, obj_store=store)
    operation = await session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
    )
    run_id = run.id
    keys = operation.request_summary["upload_objects"]
    assert keys and await store.get_bytes(object_key=keys[0])
    # A still-active upload is never collected.
    assert await cleanup_final_film_uploads(session, node_run_id=run_id, store=store) == 0
    await session.refresh(operation)
    operation.submitted_at = datetime.now(UTC) - timedelta(minutes=32)
    await session.commit()
    original_delete = store.delete_bytes

    async def fail_delete(**kwargs):
        assert not session.in_transaction()
        raise OSError("storage unavailable")

    monkeypatch.setattr(store, "delete_bytes", fail_delete)
    assert await cleanup_final_film_uploads(session, node_run_id=run_id, store=store) == 0
    assert operation.request_summary["upload_objects"] == keys
    await session.refresh(run)
    assert run.status == "failed"
    monkeypatch.setattr(store, "delete_bytes", original_delete)
    assert await cleanup_final_film_uploads(session, node_run_id=run_id, store=store) == len(keys)
    # A killed caller cannot attest that an in-flight remote PUT has stopped.
    assert operation.request_summary["upload_objects"] == keys
    with pytest.raises(KeyError):
        await store.get_bytes(object_key=keys[0])
    await store.put_bytes(object_key=keys[0], data=b"late bytes", mime_type="video/mp4")
    await cleanup_final_film_uploads(session, node_run_id=run_id, store=store)
    with pytest.raises(KeyError):
        await store.get_bytes(object_key=keys[0])
    assert operation.request_summary["upload_objects"] == keys


async def test_late_upload_after_cleanup_cannot_escape_reclamation(session, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.production.final_film_uploads import cleanup_final_film_uploads

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    project_id = project.id
    queued = await queue_final_film_render(
        session,
        project_id=project_id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="late-upload",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    run_id = queued.node_run_id
    run = await session.get(NodeRun, run_id)
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    store = get_object_store()
    original_put = store.put_file
    input_keys = set(store.keys())
    factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def late_put(**kwargs):
        async with factory() as cleanup_session:
            operation = await cleanup_session.scalar(
                select(ProviderOperation).where(ProviderOperation.node_run_id == run_id)
            )
            operation.submitted_at = datetime.now(UTC) - timedelta(minutes=32)
            await cleanup_session.commit()
            await cleanup_final_film_uploads(cleanup_session, node_run_id=run_id, store=store)
        return await original_put(**kwargs)

    monkeypatch.setattr(store, "put_file", late_put)
    with pytest.raises(ValidationAppError) as failure:
        await execute_final_film_node_run(session, run=run, node=node, obj_store=store)
    assert failure.value.details["code"] == "FINAL_FILM_ATTEMPT_EXPIRED"
    assert set(store.keys()) == input_keys, "late upload escaped the cleanup journal"
    assert await session.scalar(select(Export).where(Export.project_id == project_id)) is None
    operation = await session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == run_id)
    )
    assert operation.request_summary["uploads_finished"] is True
    assert operation.request_summary["upload_objects"] == []


@pytest.mark.asyncio
async def test_load_timeline_refs_requires_persisted_version(session: AsyncSession) -> None:
    project, user = await _seed_project(session)
    edit = EditSession(
        project_id=project.id,
        name="Timeline v2",
        status="draft",
        version=2,
        timeline={"clips": [], "metadata": {}},
        production_lineage={"lineage_readonly": True},
        created_by=user.id,
    )
    session.add(edit)
    await session.commit()
    with pytest.raises(ValidationAppError) as exc:
        await _load_timeline_refs(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=3,
        )
    assert exc.value.details.get("code") == "TIMELINE_VERSION_MISMATCH"


@pytest.mark.asyncio
async def test_delivery_requires_a_human_decision_for_every_clip(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not exporting is the correct behaviour when a clip was never approved.

    The review decision is removed after the fixture created it, which is what a
    new or re-generated clip looks like to the delivery boundary.
    """
    from app.delivery.models import HumanReviewDecision

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, shots, videos = await _seed_renderable_final_film(session)
    decision = (
        await session.execute(
            select(HumanReviewDecision).where(HumanReviewDecision.artifact_id == videos[0].id)
        )
    ).scalar_one()
    await session.delete(decision)
    await session.commit()

    with pytest.raises(ValidationAppError) as blocked:
        await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=1,
            actor_id=user.id,
            idempotency_key=None,
            name="Unapproved delivery",
            resolve_context=resolve_manual_render_context,
        )

    assert blocked.value.details.get("code") == "DELIVERY_REVIEW_REQUIRED"
    assert blocked.value.details.get("artifact_id") == str(videos[0].id)
    # Nothing was queued for a clip that was never approved.
    runs = (
        (await session.execute(select(NodeRun).where(NodeRun.project_id == project.id)))
        .scalars()
        .all()
    )
    assert not any(
        str((run.input_snapshot or {}).get("idempotency_key") or "").startswith("auto-")
        or (run.input_snapshot or {}).get("node_key") == "final_film"
        for run in runs
    )


@pytest.mark.asyncio
async def test_delivery_admission_is_bound_to_the_frozen_clip_artifact(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval for another artifact must not admit this clip."""
    from app.production.review_gate import evaluate_artifact_admission

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, _user, _edit, shots, videos = await _seed_renderable_final_film(session)

    approved = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shots[0].id,
        artifact_id=videos[0].id,
        stage="formal_video",
    )
    assert approved.allowed is True

    other = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash=uuid4().hex * 2,
        mime_type="video/mp4",
        byte_size=1,
    )
    session.add(other)
    await session.flush()
    unapproved = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shots[0].id,
        artifact_id=other.id,
        stage="formal_video",
    )
    assert unapproved.allowed is False
    assert unapproved.blocked_reason_codes == ["REVIEW_DECISION_MISSING"]


@pytest.mark.asyncio
async def test_queue_rejects_empty_timeline(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user = await _seed_project(session)
    edit = EditSession(
        project_id=project.id,
        name="Empty timeline",
        status="draft",
        version=1,
        timeline={"clips": [], "metadata": {}},
        production_lineage={"lineage_readonly": True},
        created_by=user.id,
    )
    session.add(edit)
    await session.commit()
    with pytest.raises(ValidationAppError) as exc:
        await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=1,
            actor_id=user.id,
            idempotency_key=None,
            name="Final",
            resolve_context=resolve_manual_render_context,
        )
    assert exc.value.details.get("code") == "EMPTY_TIMELINE"


@pytest.mark.asyncio
async def test_queue_freezes_timeline_and_does_not_execute_provider(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    clips = edit.timeline["clips"]
    edited_clip = {
        **clips[0],
        "source_in_seconds": 1,
        "duration_seconds": 2,
        "subtitle": "Edited subtitle",
        "transition": {"kind": "crossfade", "duration_seconds": 0.2},
    }
    edit.timeline = {**edit.timeline, "clips": [edited_clip, *clips[1:]]}
    edit.version = 2
    await session.commit()
    result = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=2,
        actor_id=user.id,
        idempotency_key="timeline-request-1",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    assert result.status == "queued"
    run = await session.get(NodeRun, result.node_run_id)
    assert run is not None and run.status == "queued" and run.attempt_no == 1
    assert (await session.execute(select(ProviderOperation))).scalars().all() == []
    clip = run.input_snapshot["timeline"]["clips"][0]
    assert clip["source_in_seconds"] == 1.0
    assert clip["duration_seconds"] == 2.0
    assert clip["subtitle"] == "Edited subtitle"
    assert clip["transition"]["kind"] == "crossfade"


@pytest.mark.asyncio
async def test_failed_final_film_retry_uses_next_attempt_and_same_external_key(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    first = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="retryable-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    first_run = await session.get(NodeRun, first.node_run_id)
    assert first_run is not None
    first_run.status = "failed"
    first_run.error_code = "FINAL_FILM_RENDER_FAILED"
    await session.commit()
    second = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="retryable-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    second_run = await session.get(NodeRun, second.node_run_id)
    assert second_run is not None
    assert second_run.id != first_run.id
    assert second_run.attempt_no == 2
    assert second_run.parent_run_id == first_run.id
    assert second_run.status == "queued"
    second_run.status = "failed"
    second_run.error_code = "LOCAL_RENDER_INTERRUPTED"
    edit.version += 1
    await session.commit()
    historical = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="retryable-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    assert historical.node_run_id == second_run.id and historical.status == "failed"


@pytest.mark.asyncio
async def test_explicit_typed_edit_freezes_legacy_sound_text_and_timing(
    session: AsyncSession,
) -> None:
    from app.editing.adapter import EditingAdapter
    from app.production.edit_render_plan import build_render_plan

    project, _user, edit, shots, videos = await _seed_renderable_final_film(session, shot_count=2)
    old = dict(edit.timeline)
    clips = [dict(c) for c in old["clips"]]
    audio_ids = []
    for shot in shots:
        composite = await session.get(Artifact, shot.formal_composite_artifact_id)
        run = await session.get(NodeRun, composite.produced_by_run_id)
        facts = dict(run.input_snapshot)
        run.input_snapshot = {**facts, "dialogue": shot.dialogue}
        audio_ids.append(facts["media_inputs"]["voice"]["artifact_id"])
    clips[0].pop("subtitle")
    clips[0].pop("source_in_seconds")
    clips[0].update(
        trim_start_seconds=0.5, trim_end_seconds=4.5, duration_seconds=4, audio_volume=0.62
    )
    clips[1].update(audio_id=audio_ids[0], transition="crossfade")
    music = {"music_artifact_id": audio_ids[1], "music_volume": 0.17}
    edit.timeline = {"clips": clips, "metadata": music}
    await session.commit()
    # A later edit to the canonical dialogue must not replace the approved original wording.
    shots[0].dialogue = "later canonical dialogue"
    await session.flush()
    adapter = EditingAdapter(session)
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=edit.id,
        expected_session_version=1,
        timeline={**edit.timeline, "schema_version": 2},
    )
    first, second = saved.timeline["clips"]
    assert first["subtitle"] == "Line 1" and first["audio_id"] == audio_ids[0]
    assert second["subtitle"] == "" and second["audio_id"] == audio_ids[0]
    assert saved.timeline["metadata"] == music
    plan = build_render_plan(
        edit_session_id=edit.id,
        timeline_version=2,
        timeline_hash="test",
        episode_id=edit.episode_id,
        document=saved.timeline,
    )
    assert (
        plan.instructions[0].source_in_seconds,
        plan.instructions[0].source_out_seconds,
        plan.instructions[0].audio_volume,
    ) == (0.5, 4.5, 0.62)
    assert plan.instructions[1].transition_duration_seconds == 0.25
    shots[0].formal_video_artifact_id = None
    await session.flush()
    updated = await adapter.save_timeline(
        project_id=project.id,
        session_id=edit.id,
        expected_session_version=2,
        timeline=saved.timeline,
    )
    assert updated.timeline["clips"][0]["selection_snapshot"] == first["selection_snapshot"]
    assert updated.timeline["clips"][0]["source"]["artifact_id"] == str(videos[0].id)


async def test_queued_retry_is_idempotent_and_key_reuse_is_rejected(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    first = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="completed-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    same = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="completed-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    assert same.node_run_id == first.node_run_id
    run = await session.get(NodeRun, first.node_run_id)
    assert run is not None
    run.status = "failed"
    await session.commit()
    retry = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="completed-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    assert retry.node_run_id != run.id
    assert retry.attempt_no == 2
    edit.timeline["metadata"] = {"changed": True}
    edit.version = 2
    await session.commit()
    # A retry of the original user decision still finds the original run
    # after a later Save; only a different decision using this key conflicts.
    historic = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="completed-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    assert historic.node_run_id == retry.node_run_id
    with pytest.raises(ValidationAppError) as exc:
        await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=2,
            actor_id=user.id,
            idempotency_key="completed-final",
            name="Final",
            resolve_context=resolve_manual_render_context,
        )
    assert exc.value.details["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.asyncio
async def test_worker_renders_frozen_timeline_and_persists_lineage(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, shots, _videos = await _seed_renderable_final_film(session, shot_count=2)
    from app.assets.models import Scene
    from app.editing.timeline_schema import timeline_hash

    scene = await session.get(Scene, shots[0].scene_id)
    assert scene is not None
    episode_id = scene.episode_id
    edit.episode_id = episode_id
    await session.commit()
    expected_hash = timeline_hash(edit.timeline)
    queued = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=1,
        actor_id=user.id,
        idempotency_key="worker-final",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    run = await session.get(NodeRun, queued.node_run_id)
    assert run is not None
    assert queued.episode_id == episode_id and queued.timeline_hash == expected_hash
    edit.episode_id = None
    edit.version += 1
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    assert node is not None
    result = await execute_final_film_node_run(
        session,
        run=run,
        node=node,
        obj_store=get_object_store(),
    )
    assert result.artifact_id is not None
    assert run.status == "completed"
    assert run.attempt_no == 1
    artifact = await session.get(Artifact, result.artifact_id)
    assert artifact is not None and artifact.produced_by_run_id == run.id
    export = (
        (await session.execute(select(Export).where(Export.project_id == project.id)))
        .scalars()
        .one()
    )
    assert export.episode_id == episode_id and export.timeline_hash == expected_hash
    assert export.timeline_version == 1 and export.edit_session_id == edit.id
    assert export.render_node_run_id == run.id
    assert export.result_artifact_id == artifact.id
    items = (
        (await session.execute(select(ExportItem).where(ExportItem.export_id == export.id)))
        .scalars()
        .all()
    )
    assert len(items) == len(shots)
    assert all(item.metadata_json["timeline_edit"] for item in items)
    operation = (
        (
            await session.execute(
                select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
            )
        )
        .scalars()
        .one()
    )
    assert operation.status == "succeeded"
    assert operation.execution_path_version == "local-final-film-worker-v2"


@pytest.mark.asyncio
async def test_timeline_renderer_reports_edit_semantics_in_test_mode(tmp_path) -> None:
    video, audio = tmp_path / "video.mp4", tmp_path / "audio.wav"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    result = await render_timeline(
        [
            TimelineRenderClip(
                clip_id="clip-1",
                video_artifact_id="video-1",
                video_path=video,
                audio_path=audio,
                subtitle_text="Edited subtitle",
                source_in_seconds=1.25,
                duration_seconds=2.5,
                transition_kind=None,
            )
        ],
        lineage="lineage",
        output_path=tmp_path / "final.mp4",
    )
    assert result.summary["timeline_renderer"] == "ffmpeg-v2"
    assert result.summary["clip_count"] == 1
    assert result.ffprobe["format"]["duration"] == "2.500"


@pytest.mark.asyncio
async def test_missing_edit_session_is_not_found(session: AsyncSession) -> None:
    project, user = await _seed_project(session)
    with pytest.raises(NotFoundError):
        await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=uuid4(),
            expected_timeline_version=1,
            actor_id=user.id,
            idempotency_key=None,
            name="Final",
            resolve_context=resolve_manual_render_context,
        )


async def test_history_uses_frozen_timeline_and_survives_unavailable_media(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.production.final_film import list_final_film_jobs

    async def fake_enqueue(_self: NodeRunScheduler, _run_id: object) -> str:
        return "history-fixture-job"

    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", fake_enqueue)

    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    job = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="history-only-fixture",
        name="History fixture",
        resolve_context=resolve_manual_render_context,
    )
    run = await session.get(NodeRun, job.node_run_id)
    assert run is not None
    artifact = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key="history-only.mp4",
        content_hash="a" * 64,
        mime_type="video/mp4",
        byte_size=32,
        duration_seconds=Decimal("5"),
        produced_by_run_id=run.id,
    )
    session.add(artifact)
    await session.flush()
    run.result_artifact_id = artifact.id
    run.status = "completed"
    await session.flush()
    exported = Export(
        project_id=project.id,
        format="dramaforge-final-film-v1",
        status="completed",
        requested_by=user.id,
        result_artifact_id=artifact.id,
        manifest={
            "node_run_id": str(run.id),
            "provider_operation_id": str(uuid4()),
            "edit_session_id": str(edit.id),
            "timeline_version": 1,
        },
    )
    session.add(exported)
    edit.version = 2
    edit.timeline = {"clips": [], "metadata": {}}
    await session.flush()
    history = await list_final_film_jobs(session, project_id=project.id, edit_session_id=edit.id)
    assert len(history) == 1
    assert history[0].timeline_version == 1
    assert history[0].result is not None
    assert history[0].result.timeline_version == 1
    assert history[0].result.timeline_clip_count == 1
    assert history[0].result.artifact_id == artifact.id
    assert not session.new and not session.dirty
    with pytest.raises(NotFoundError):
        await list_final_film_jobs(session, project_id=uuid4(), edit_session_id=edit.id)
    artifact.storage_state = "deleted"
    await session.flush()
    unavailable = await list_final_film_jobs(
        session, project_id=project.id, edit_session_id=edit.id
    )
    assert unavailable[0].result is None
    assert unavailable[0].error_code == "FINAL_FILM_ARTIFACT_UNAVAILABLE"


@pytest.mark.asyncio
async def test_history_batches_exports_items_and_artifacts(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.delivery.models import ExportItem
    from app.production.final_film import list_final_film_jobs
    from sqlalchemy import event

    async def fake_enqueue(_self: NodeRunScheduler, _run_id: object) -> str:
        return "batch-history-job"

    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    for index in range(3):
        job = await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=edit.version,
            actor_id=user.id,
            idempotency_key=f"batch-history-{index}",
            name=f"Batch history {index}",
            resolve_context=resolve_manual_render_context,
        )
        run = await session.get(NodeRun, job.node_run_id)
        assert run is not None
        artifact = Artifact(
            project_id=project.id,
            artifact_type="video",
            storage_state="available",
            object_key=f"batch-history-{index}.mp4",
            content_hash=f"{index + 1:064d}",
            mime_type="video/mp4",
            byte_size=32,
            duration_seconds=Decimal("5"),
            produced_by_run_id=run.id,
        )
        session.add(artifact)
        await session.flush()
        run.result_artifact_id = artifact.id
        run.status = "completed"
        manifest: dict[str, object] = {
            "node_run_id": str(run.id),
            "provider_operation_id": str(uuid4()),
            "edit_session_id": str(edit.id),
            "timeline_version": edit.version,
        }
        if index == 0:
            subtitle = Artifact(
                project_id=project.id,
                artifact_type="subtitle",
                storage_state="available",
                object_key="batch-history-0.srt",
                content_hash="f" * 64,
                mime_type="application/x-subrip",
                byte_size=8,
                produced_by_run_id=run.id,
            )
            session.add(subtitle)
            await session.flush()
            manifest["subtitle_artifact_id"] = str(subtitle.id)
            manifest["subtitle_content_hash"] = subtitle.content_hash
        export = Export(
            project_id=project.id,
            format="dramaforge-final-film-v1",
            status="completed",
            requested_by=user.id,
            result_artifact_id=artifact.id,
            render_node_run_id=run.id if index != 1 else None,
            manifest=manifest,
        )
        session.add(export)
        await session.flush()
        if index == 0:
            session.add(
                ExportItem(
                    export_id=export.id,
                    ordinal=0,
                    source_artifact_id=subtitle.id,
                    role="final_subtitle",
                )
            )
    await session.flush()

    statements: list[str] = []
    engine = session.bind.sync_engine

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        history = await list_final_film_jobs(
            session, project_id=project.id, edit_session_id=edit.id
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(history) == 3
    assert all(item.result is not None for item in history)
    assert sum(item.result.subtitle_artifact_id is not None for item in history if item.result) == 1
    selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 5


@pytest.mark.asyncio
async def test_subtitle_export_is_frozen_and_rerender_never_creates_media(session, monkeypatch):
    from app.production.final_film import get_final_film_status

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, shots, _videos = await _seed_renderable_final_film(session, shot_count=2)
    original = [dict(clip) for clip in edit.timeline["clips"]]
    original[0]["subtitle"] = "修改后的字幕\nSecond line"
    original[0]["duration_seconds"] = 2
    original[0]["source_in_seconds"] = 1
    original[1]["subtitle_enabled"] = False
    original[1]["subtitle"] = "DO NOT DISPLAY"
    original[1]["duration_seconds"] = 2
    original[1]["transition"] = {"kind": "crossfade", "duration_seconds": 0.5}
    edit.timeline = {"clips": original, "metadata": {}}
    await session.commit()
    before_media = list(
        (
            await session.execute(
                select(ProviderOperation).where(
                    ProviderOperation.operation_kind != "final_film.compose"
                )
            )
        ).scalars()
    )

    async def render(key):
        queued = await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=edit.version,
            actor_id=user.id,
            idempotency_key=key,
            name="Frozen subtitle",
            resolve_context=resolve_manual_render_context,
        )
        run = await session.get(NodeRun, queued.node_run_id)
        run.status = "running"
        await session.commit()
        node = await session.get(GraphNode, run.graph_node_id)
        await execute_final_film_node_run(session, run=run, node=node, obj_store=get_object_store())
        return await get_final_film_status(session, project_id=project.id, node_run_id=run.id)

    first = await render("subtitle:first")
    assert first.result.subtitle_artifact_id is not None
    assert first.result.subtitle_cue_count == 1
    assert first.result.duration_seconds == Decimal("3.500")
    assert len(first.result.composite_artifact_ids) == 2
    subtitle = await session.get(Artifact, first.result.subtitle_artifact_id)
    assert subtitle.produced_by_run_id == first.node_run_id
    assert subtitle.content_hash == first.result.subtitle_content_hash
    data = await get_object_store().get_bytes(object_key=subtitle.object_key)
    assert "修改后的字幕\nSecond line" in data.decode("utf-8")
    assert b"DO NOT DISPLAY" not in data
    items = list(
        (
            await session.execute(
                select(ExportItem).where(ExportItem.export_id == first.result.export_id)
            )
        ).scalars()
    )
    assert len([item for item in items if item.role == "final_subtitle"]) == 1
    original[0]["subtitle"] = ""
    edit.timeline = {"clips": original, "metadata": {}}
    edit.version += 1
    shots[0].dialogue = "MUST NOT REAPPEAR"
    await session.commit()
    second = await render("subtitle:second")
    assert second.result.subtitle_artifact_id is None and second.result.subtitle_cue_count == 0
    assert second.result.timeline_version == 2 and first.result.timeline_version == 1
    assert second.result.artifact_id != first.result.artifact_id
    operations = list(
        (
            await session.execute(
                select(ProviderOperation).where(
                    ProviderOperation.operation_kind != "final_film.compose"
                )
            )
        ).scalars()
    )
    assert [item.id for item in operations] == [item.id for item in before_media]
    assert all(
        shot.formal_video_artifact_id == video.id
        for shot, video in zip(shots, _videos, strict=True)
    )


@pytest.mark.asyncio
async def test_reexporting_an_unchanged_timeline_keeps_its_result(session, monkeypatch):
    """Re-exporting identical bytes must still return a readable Final Film.

    Rendering the same frozen timeline twice produces identical media on purpose,
    so the second export reuses the first run's Artifacts.  The read model then
    saw a subtitle Artifact owned by the earlier run and reported the film as
    unavailable, which dropped the newest export out of the history and left the
    editing page showing the older one.
    """
    from app.production.final_film import get_final_film_status

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session, shot_count=2)
    episode = await session.scalar(select(Episode).where(Episode.project_id == project.id))
    assert episode is not None
    edit.episode_id = episode.id
    clips = [dict(clip) for clip in edit.timeline["clips"]]
    for index, clip in enumerate(clips):
        clip["subtitle"] = f"字幕 {index + 1}"
    edit.timeline = {"clips": clips, "metadata": {}}
    await session.commit()

    async def render(key: str):
        queued = await queue_final_film_render(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=edit.version,
            actor_id=user.id,
            idempotency_key=key,
            name="Re-export",
            resolve_context=resolve_manual_render_context,
        )
        run = await session.get(NodeRun, queued.node_run_id)
        run.status = "running"
        await session.commit()
        node = await session.get(GraphNode, run.graph_node_id)
        await execute_final_film_node_run(session, run=run, node=node, obj_store=get_object_store())
        return await get_final_film_status(session, project_id=project.id, node_run_id=run.id)

    first = await render("reexport:first")
    assert first.result.subtitle_artifact_id is not None
    assert first.result.subtitle_cue_count > 0
    assert await _delivery_notice_count(session, project.id) == 1

    second = await render("reexport:second")
    assert second.result is not None, "a re-export must stay readable"
    assert second.result.artifact_id == first.result.artifact_id
    assert second.result.subtitle_artifact_id == first.result.subtitle_artifact_id
    assert second.result.subtitle_cue_count == first.result.subtitle_cue_count
    receipt = await session.scalar(
        select(Export).where(Export.render_node_run_id == second.node_run_id)
    )
    assert receipt is not None
    assert await _delivery_notice_count(session, project.id) == 2

    replay = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="reexport:second",
        name="Re-export",
        resolve_context=resolve_manual_render_context,
    )
    assert replay.node_run_id == second.node_run_id
    assert await _delivery_notice_count(session, project.id) == 2


@pytest.mark.asyncio
async def test_subtitle_store_failure_does_not_publish_half_an_export(session, monkeypatch):
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _shots, _videos = await _seed_renderable_final_film(session)
    clips = [dict(clip) for clip in edit.timeline["clips"]]
    clips[0]["subtitle"] = "A real subtitle"
    edit.timeline = {"clips": clips, "metadata": {}}
    await session.commit()
    queued = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key="fail-srt",
        name="Final",
        resolve_context=resolve_manual_render_context,
    )
    run = await session.get(NodeRun, queued.node_run_id)
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    store = get_object_store()
    original = store.put_bytes

    async def fail_srt(**kwargs):
        if kwargs["object_key"].endswith(".srt"):
            raise OSError("isolated subtitle write failure")
        return await original(**kwargs)

    monkeypatch.setattr(store, "put_bytes", fail_srt)
    with pytest.raises(OSError, match="subtitle write failure"):
        await execute_final_film_node_run(session, run=run, node=node, obj_store=store)
    assert run.status == "failed"
    assert await _delivery_notice_count(session, run.project_id) == 0
    assert (
        list(
            (
                await session.execute(select(Artifact).where(Artifact.produced_by_run_id == run.id))
            ).scalars()
        )
        == []
    )
    assert (
        list(
            (
                await session.execute(select(Export).where(Export.project_id == run.project_id))
            ).scalars()
        )
        == []
    )


async def test_prepare_voice_change_refreshes_tail_not_video_and_changes_export_identity(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.providers.voice_config import freeze_project_voice

    project, user, edit, shots, videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    shot = shots[0]
    await _canonicalize_tail_fixture(session, project, user)
    await session.flush()
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)
    first = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    first_runs = list(
        (await session.execute(select(NodeRun).where(NodeRun.id.in_(first.node_run_ids)))).scalars()
    )
    assert first_runs
    assert not any(run.input_snapshot.get("node_key") == "video" for run in first_runs)
    composite = next(run for run in first_runs if run.input_snapshot["node_key"] == "composite")
    assert composite.input_snapshot["formal_video_artifact_id"] == str(videos[0].id)
    voice = next(run for run in first_runs if run.input_snapshot["node_key"] == "voice")
    expected_voice = (
        await freeze_project_voice(
            session,
            project_id=project.id,
            director_state={},
            silent=not shot.dialogue.strip(),
        )
    ).model_dump(mode="json")
    assert voice.input_snapshot["voice_execution"] == expected_voice
    repeated = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    assert not repeated.node_run_ids
    assert repeated.preparation_fingerprint == first.preparation_fingerprint
    shot.director_state = {"voice": {"voice_id": "v2", "rate_percent": -10}}
    await session.flush()
    # A changed voice selection cannot supersede an unfinished, possibly submitted run.
    from app.shared.errors import ConflictError

    with pytest.raises(ConflictError):
        await _confirm_and_prepare(
            session,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=edit.version,
            actor_id=user.id,
        )
    voice.status = "cancelled"  # Explicit cancellation before the first submission.
    await session.flush()
    changed = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    changed_runs = list(
        (
            await session.execute(select(NodeRun).where(NodeRun.id.in_(changed.node_run_ids)))
        ).scalars()
    )
    assert changed.preparation_fingerprint != first.preparation_fingerprint
    assert changed.node_run_ids
    assert not any(run.input_snapshot.get("node_key") == "video" for run in changed_runs)
    new_voice = next(run for run in changed_runs if run.input_snapshot["node_key"] == "voice")
    assert new_voice.input_snapshot["voice_execution"]["voice"] == "v2"
    assert shot.formal_video_artifact_id == videos[0].id


async def test_muted_clip_preparation_freezes_local_silence_not_remote_tts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:

    project, user, edit, _shots, _videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    await _canonicalize_tail_fixture(session, project, user)
    edit.timeline = {**edit.timeline, "clips": [{**edit.timeline["clips"][0], "muted": True}]}
    await session.flush()
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)
    prepared = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    runs = list(
        (
            await session.execute(select(NodeRun).where(NodeRun.id.in_(prepared.node_run_ids)))
        ).scalars()
    )
    voice = next(run for run in runs if run.input_snapshot["node_key"] == "voice")
    assert voice.input_snapshot["voice_execution"]["engine"] == "pcm-silence"
    assert voice.input_snapshot["plan"]["prompt"] == ""


async def _canonicalize_tail_fixture(session: AsyncSession, project: Project, user: User) -> None:
    from app.production.models import GraphVersion

    node = (
        (
            await session.execute(
                select(GraphNode)
                .join(NodeRun, NodeRun.graph_node_id == GraphNode.id)
                .where(NodeRun.project_id == project.id)
            )
        )
        .scalars()
        .first()
    )
    assert node is not None
    version = await session.get(GraphVersion, node.graph_version_id)
    assert version is not None
    video_node = (
        await session.execute(
            select(GraphNode).where(
                GraphNode.graph_version_id == version.id, GraphNode.node_key == "video"
            )
        )
    ).scalar_one()
    shot = (await session.execute(select(Shot).where(Shot.project_id == project.id))).scalar_one()
    session.add(
        NodeRun(
            project_id=project.id,
            graph_version_id=version.id,
            graph_node_id=video_node.id,
            attempt_no=2,
            idempotency_key=f"formal-video-source-{uuid4()}",
            input_hash="e" * 64,
            status="completed",
            result_artifact_id=shot.formal_video_artifact_id,
            created_by=user.id,
            input_snapshot={
                "shot_id": str(shot.id),
                "node_key": "video",
                "execution_branch": "formal",
            },
        )
    )
    await session.flush()


@pytest.mark.parametrize("valid_wav", [True, False])
async def test_voice_worker_records_frozen_identity_and_rejects_invalid_audio(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, valid_wav: bool
) -> None:
    from app.execution.voice_path import execute_voice_node_run
    from app.providers.voice_config import freeze_project_voice
    from app.providers.voice_runtime import SilentVoiceAdapter

    project, user, edit, shots, _videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    await _canonicalize_tail_fixture(session, project, user)
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)
    prepared = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    runs = list(
        (
            await session.execute(select(NodeRun).where(NodeRun.id.in_(prepared.node_run_ids)))
        ).scalars()
    )
    run = next(item for item in runs if item.input_snapshot["node_key"] == "voice")
    node = await session.get(GraphNode, run.graph_node_id)
    assert node is not None
    adapter = SilentVoiceAdapter()
    original_create = adapter.create

    async def create(request):
        assert request["prompt"] == shots[0].dialogue
        response = await original_create(request)
        if not valid_wav:
            adapter.blobs[response["remote_task_id"]] = b"RIFF-this-is-not-a-wave-file"
        return response

    adapter.create = create
    received = []

    async def fake_adapter(spec, **_kwargs):
        received.append(spec)
        return adapter

    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", fake_adapter)
    run.status = "running"
    if valid_wav:
        result = await execute_voice_node_run(
            session,
            run=run,
            node=node,
            snapshot=run.input_snapshot,
            store=get_object_store(),
            prompt=shots[0].dialogue,
        )
        artifact = await session.get(Artifact, result.artifact_id)
        assert artifact is not None
        assert artifact.mime_type == "audio/wav"
        assert artifact.duration_seconds == Decimal("0.25")
    else:
        with pytest.raises(ValidationAppError, match="VOICE_OUTPUT_INVALID"):
            await execute_voice_node_run(
                session,
                run=run,
                node=node,
                snapshot=run.input_snapshot,
                store=get_object_store(),
                prompt=shots[0].dialogue,
            )
        assert run.status == "failed"
        assert run.result_artifact_id is None
    assert received == [
        await freeze_project_voice(session, project_id=project.id, director_state={})
    ]
    operation = (
        await session.execute(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
        )
    ).scalar_one()
    assert operation.actual_provider == "agnes"
    assert operation.actual_model == "unit-voice"
    assert operation.execution_path_version == "voice-model:aaaaaaaaaaaa"
    assert operation.status == ("succeeded" if valid_wav else "failed")
    if valid_wav:
        assert operation.response_summary["local"] is False


async def test_prepare_replaces_unpinned_composite_without_repeating_voice_or_video(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:

    project, user, edit, shots, videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    await _canonicalize_tail_fixture(session, project, user)
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)
    first = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    runs = list(
        (await session.execute(select(NodeRun).where(NodeRun.id.in_(first.node_run_ids)))).scalars()
    )
    stale = next(run for run in runs if run.input_snapshot["node_key"] == "composite")
    stale.input_snapshot = {
        key: value
        for key, value in stale.input_snapshot.items()
        if key != "formal_video_artifact_id"
    }
    stale.status = "completed"
    stale.result_artifact_id = videos[0].id
    shots[0].formal_composite_artifact_id = None
    await session.flush()
    prepared = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    replacements = list(
        (
            await session.execute(select(NodeRun).where(NodeRun.id.in_(prepared.node_run_ids)))
        ).scalars()
    )
    assert [run.input_snapshot["node_key"] for run in replacements] == ["composite"]
    assert replacements[0].input_snapshot["formal_video_artifact_id"] == str(videos[0].id)


async def test_prepare_preview_is_read_only_and_stable(session: AsyncSession) -> None:
    from app.execution.models import NodeRun
    from app.production.final_film import preview_formal_tail
    from sqlalchemy import func

    project, user, edit, shots, _videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    await _canonicalize_tail_fixture(session, project, user)
    await session.flush()
    before = await session.scalar(
        select(func.count()).select_from(NodeRun).where(NodeRun.project_id == project.id)
    )
    first = await preview_formal_tail(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
    )
    after = await session.scalar(
        select(func.count()).select_from(NodeRun).where(NodeRun.project_id == project.id)
    )
    assert before == after
    assert first.operations
    assert {item.shot_id for item in first.operations} == {shot.id for shot in shots}
    assert all(item.model_identity for item in first.operations if item.kind == "voice")
    second = await preview_formal_tail(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
    )
    assert second.preparation_fingerprint == first.preparation_fingerprint


@pytest.mark.parametrize("has_other_default", [False, True])
@pytest.mark.parametrize("change_rate_only", [False, True], ids=["voice", "rate-only"])
async def test_single_export_voice_uses_the_confirmed_choice_without_editing_project_defaults(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, has_other_default: bool,
    change_rate_only: bool,
) -> None:
    from app.access.models import Workspace
    from app.execution.models import ProviderOperation
    from app.production.final_film import (
        approve_preparation,
        prepare_formal_tail,
        preview_formal_tail,
    )
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.model_profiles.service import ProductionModelProfileService
    from app.providers.models import ProviderConnection, ProviderModelBinding
    from app.shared.errors import ConflictError
    from app.shared.voice import VoiceCommandSelection
    from sqlalchemy import func

    project, user, edit, *_ = await _seed_renderable_final_film(session, canonical_graph=True)
    await _canonicalize_tail_fixture(session, project, user)
    profile = await ProductionModelProfileService(session).get_project_profile(
        project_id=project.id
    )
    binding = await session.get(ProviderModelBinding, profile.voice_model_binding_id)
    conn = await session.get(ProviderConnection, binding.connection_id)
    workspace = await session.get(Workspace, project.workspace_id)
    await DestinationService(session, actor=user, workspace=workspace).declare(
        binding_ref=str(binding.id),
        expected_revision=0,
        processing_location="external",
        expected_configuration_hash=destination_configuration_hash(binding, conn),
        purposes=["voice_generation"],
    )
    default_id = None
    options = {}
    if has_other_default:
        other = ProviderModelBinding(
            workspace_id=project.workspace_id,
            connection_id=conn.id,
            media_type="voice",
            purpose="voice",
            model_id="primary-narrator",
            enabled=True,
            catalog_entry_id=binding.catalog_entry_id,
            capability_manifest_hash=binding.capability_manifest_hash,
            created_by=user.id,
            updated_by=user.id,
        )
        session.add(other)
        await session.flush()
        default_id = other.id
        options = {"voice_id": "v2"}
    profile.voice_model_binding_id = default_id
    profile.voice_options = options
    await session.flush()
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)
    scope = dict(
        project_id=project.id, edit_session_id=edit.id, expected_timeline_version=edit.version
    )
    first = VoiceCommandSelection(binding_id=binding.id, voice_id="v1")
    second = first.model_copy(
        update={"rate_percent": 10} if change_rate_only else {"voice_id": "v2"},
    )
    preview = await preview_formal_tail(session, **scope, voice_selection=first)
    voice_ops = [op for op in preview.operations if op.requires_provider]
    assert voice_ops and all(
        op.model_identity["voice"] == "v1" and op.dialogue and op.egress for op in voice_ops
    )
    changed = await preview_formal_tail(session, **scope, voice_selection=second)
    assert changed.preparation_fingerprint != preview.preparation_fingerprint
    if change_rate_only:
        changed_voice_ops = [op for op in changed.operations if op.requires_provider]
        assert changed_voice_ops and all(
            op.model_identity["voice"] == "v1" and op.model_identity["rate_percent"] == 10
            for op in changed_voice_ops
        )
    keys = [op.operation_key for op in preview.operations]
    with pytest.raises(ConflictError):
        await prepare_formal_tail(
            session,
            **scope,
            actor_id=user.id,
            voice_selection=first,
            preparation_fingerprint=preview.preparation_fingerprint,
            command_authorization_ids=[],
        )
    with pytest.raises(ConflictError):
        await approve_preparation(
            session,
            **scope,
            actor_id=user.id,
            voice_selection=second,
            preparation_fingerprint=preview.preparation_fingerprint,
            operation_keys=keys,
        )
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0
    grants = await approve_preparation(
        session,
        **scope,
        actor_id=user.id,
        voice_selection=first,
        preparation_fingerprint=preview.preparation_fingerprint,
        operation_keys=keys,
    )
    with pytest.raises(ConflictError):
        await prepare_formal_tail(
            session,
            **scope,
            actor_id=user.id,
            voice_selection=second,
            preparation_fingerprint=preview.preparation_fingerprint,
            command_authorization_ids=grants,
        )
    prepared = await prepare_formal_tail(
        session,
        **scope,
        actor_id=user.id,
        voice_selection=first,
        preparation_fingerprint=preview.preparation_fingerprint,
        command_authorization_ids=grants,
    )
    rows = (
        await session.scalars(select(NodeRun).where(NodeRun.id.in_(prepared.node_run_ids)))
    ).all()
    speech = [
        r.input_snapshot["voice_execution"]
        for r in rows
        if "voice_execution" in r.input_snapshot
        and r.input_snapshot["voice_execution"].get("engine") == "voice_model"
    ]
    assert speech and all(
        spec["binding_id"] == str(binding.id) and spec["voice"] == "v1" for spec in speech
    )
    assert profile.voice_model_binding_id == default_id and profile.voice_options == options


async def test_prepare_authorizes_each_command_and_preview_does_not(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.production.command_models import ProductionCommandAuthorization
    from app.production.final_film import preview_formal_tail
    from sqlalchemy import func

    project, user, edit, _shots, _videos = await _seed_renderable_final_film(
        session, canonical_graph=True
    )
    await _canonicalize_tail_fixture(session, project, user)
    await session.flush()
    monkeypatch.setattr(NodeRunScheduler, "_enqueue_node_run", _fake_enqueue)

    async def _grants() -> list[ProductionCommandAuthorization]:
        return list(
            (
                await session.execute(
                    select(ProductionCommandAuthorization).where(
                        ProductionCommandAuthorization.command_key.like("final-film-prepare:%")
                    )
                )
            ).scalars()
        )

    assert await _grants() == []
    await preview_formal_tail(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
    )
    assert await _grants() == []

    prepared = await _confirm_and_prepare(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
    )
    grants = await _grants()
    assert {grant.node_run_id for grant in grants} == set(prepared.node_run_ids)
    assert all(grant.status == "accepted" for grant in grants)
    assert all(grant.actor_id == user.id for grant in grants)
    assert await session.scalar(
        select(func.count()).select_from(ProductionCommandAuthorization)
    ) == len(prepared.node_run_ids)


async def _confirm_and_prepare(
    session, *, project_id, edit_session_id, expected_timeline_version, actor_id
):
    from app.production.final_film import (
        approve_preparation,
        prepare_formal_tail,
        preview_formal_tail,
    )

    scope = dict(
        project_id=project_id,
        edit_session_id=edit_session_id,
        expected_timeline_version=expected_timeline_version,
    )
    preview = await preview_formal_tail(session, **scope)
    keys = [item.operation_key for item in preview.operations]
    ids = (
        (
            await approve_preparation(
                session,
                **scope,
                actor_id=actor_id,
                preparation_fingerprint=preview.preparation_fingerprint,
                operation_keys=keys,
            )
        )
        if keys
        else []
    )
    return await prepare_formal_tail(
        session,
        **scope,
        actor_id=actor_id,
        preparation_fingerprint=preview.preparation_fingerprint,
        command_authorization_ids=ids,
    )
