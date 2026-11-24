"""An edit-session render freezes one version and binds MP4/SRT to its export (I9-02)."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from app.config import get_settings
from app.delivery.models import Export
from app.editing.adapter import EditingAdapter
from app.events.models import EventLog
from app.execution.models import Artifact, NodeRun
from app.production.edit_session_render import (
    create_edit_session_render,
    execute_edit_session_render,
)
from app.production.service import GraphService
from app.production.session_exports import SessionExports
from app.shared.errors import ConflictError
from app.storage.minio_store import reset_object_store_for_tests
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.test_editing_timeline_schema import _clip, _shot

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomclip-payload"


async def _exported_session(
    session: AsyncSession, *, clips: int = 1, export_format: str = "timeline_json"
):
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    store = reset_object_store_for_tests()
    stored = await store.put_bytes(object_key=f"obj/{uuid4().hex}", data=MP4, mime_type="video/mp4")
    artifact.object_key = stored.object_key
    artifact.content_hash = stored.content_hash
    artifact.byte_size = stored.byte_size
    artifact.mime_type = "video/mp4"
    await session.flush()
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clips = [_clip(shot, artifact, order=index + 1) for index in range(clips)]
    # Subtitles come from the clip text; without any, no SRT is produced.
    clips[0]["subtitle"] = "第一句字幕"
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": clips, "metadata": {}},
        expected_session_version=1,
    )
    await session.commit()
    export, _created = await SessionExports(session).create_session_export(
        project_id=project.id,
        session_id=saved.id,
        requested_by=user.id,
        format=export_format,
        idempotency_key=f"export-{uuid4().hex}",
    )
    await session.commit()
    return project, user, shot, artifact, saved, export, store


@pytest.mark.asyncio
@pytest.mark.parametrize("export_format", ["mp4", "srt"])
async def test_render_freezes_the_version_and_delivers_mp4_and_srt(
    session: AsyncSession,
    export_format: str,
) -> None:
    project, user, _shot_row, _artifact, saved, export, store = await _exported_session(
        session, export_format=export_format
    )
    run = await create_edit_session_render(
        session,
        project_id=project.id,
        session_id=saved.id,
        export_id=export.id,
        actor_id=user.id,
    )
    await session.commit()
    snapshot = run.input_snapshot
    assert snapshot["source_commit"] == get_settings().source_commit
    assert snapshot["timeline_version"] == saved.version
    assert snapshot["timeline_hash"] == export.timeline_hash
    assert snapshot["export_id"] == str(export.id)
    assert len(snapshot["instructions"]) == 1
    notices = select(EventLog).where(
        EventLog.project_id == project.id, EventLog.event_type == "delivery_facts_changed",
    )
    assert await session.scalar(notices) is None

    materialized = await GraphService(session).materialize_definition(
        version_id=run.graph_version_id
    )
    node = materialized.nodes["edit_session_render"]
    result = await execute_edit_session_render(session, run=run, node=node, obj_store=store)
    await session.commit()

    rendered = await session.get(Artifact, result.artifact_id)
    assert rendered is not None
    assert rendered.mime_type == "video/mp4"
    assert rendered.produced_by_run_id == run.id
    assert (await store.get_bytes(object_key=rendered.object_key))[
        :12
    ] == b"\x00\x00\x00\x18ftypmp42"

    refreshed = await session.get(Export, export.id)
    assert refreshed is not None
    assert refreshed.status == "completed"
    assert refreshed.render_node_run_id == run.id
    subtitle_id = refreshed.manifest["subtitle_artifact_id"]
    assert subtitle_id is not None
    subtitle = await session.get(Artifact, UUID(str(subtitle_id)))
    assert subtitle is not None and subtitle.mime_type == "application/x-subrip"
    expected_id = subtitle.id if export_format == "srt" else rendered.id
    assert refreshed.result_artifact_id == expected_id
    _, delivered = await SessionExports(session).delivery_artifact(
        project_id=project.id, export_id=export.id
    )
    assert delivered.id == expected_id
    srt = (await store.get_bytes(object_key=subtitle.object_key)).decode("utf-8")
    assert "1\n00:00:00,000 --> 00:00:05,000" in srt
    notice = (await session.scalars(notices)).one()
    assert notice.payload["notice"] == {
        "kind": "delivery_facts_changed", "project_id": str(project.id),
    }


@pytest.mark.asyncio
async def test_dispatch_is_idempotent_per_frozen_snapshot(session: AsyncSession) -> None:
    project, user, _shot_row, _artifact, saved, export, _store = await _exported_session(session)
    first = await create_edit_session_render(
        session, project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id
    )
    await session.commit()
    saved.version += 1
    await session.commit()
    again = await create_edit_session_render(
        session, project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id
    )
    await session.commit()
    assert again.id == first.id
    runs = list(
        await session.scalars(select(NodeRun).where(NodeRun.graph_node_id == first.graph_node_id))
    )
    assert len(runs) == 1


@pytest.mark.asyncio
async def test_a_stale_export_cannot_render_a_newer_session(session: AsyncSession) -> None:
    project, user, shot, artifact, saved, export, _store = await _exported_session(session)
    replacement = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="f" * 64,
        mime_type="video/mp4",
        byte_size=16,
    )
    session.add(replacement)
    await session.flush()
    shot.formal_video_artifact_id = replacement.id
    await session.flush()
    await EditingAdapter(session).save_timeline(
        project_id=project.id,
        session_id=saved.id,
        timeline={"schema_version": 2, "clips": [_clip(shot, replacement)], "metadata": {}},
        expected_session_version=2,
    )
    await session.commit()
    with pytest.raises(ConflictError) as stale:
        await create_edit_session_render(
            session,
            project_id=project.id,
            session_id=saved.id,
            export_id=export.id,
            actor_id=user.id,
        )
    assert stale.value.details["code"] == "RENDER_VERSION_STALE"


async def test_failed_render_retries_once_with_same_receipt(session):
    project, user, _, _, saved, export, _ = await _exported_session(session, export_format="mp4")
    args = dict(project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id)
    first = await create_edit_session_render(session, **args)
    first.status = "failed"
    export.status = "failed"
    await session.commit()
    retried = await create_edit_session_render(session, **args)
    await session.commit()
    assert retried.id != first.id and retried.parent_run_id == first.id
    assert retried.attempt_no == first.attempt_no + 1 and first.status == "failed"
    assert export.status == "queued" and export.render_node_run_id == retried.id
    assert (await create_edit_session_render(session, **args)).id == retried.id

    other = await EditingAdapter(session).create_session(
        project_id=project.id, user_id=user.id, name="Other"
    )
    with pytest.raises(ConflictError):
        await SessionExports(session).create_session_export(
            project_id=project.id,
            session_id=other.id,
            format=export.format,
            idempotency_key=export.idempotency_key,
            requested_by=user.id,
        )
