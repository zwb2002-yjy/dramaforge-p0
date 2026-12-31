"""An edit-session render freezes one version and binds MP4/SRT to its export (I9-02)."""

from __future__ import annotations

import math
import subprocess
from array import array
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.config import get_settings
from app.delivery.models import Export
from app.editing.adapter import EditingAdapter
from app.events.models import EventLog
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.edit_session_render import (
    create_edit_session_render,
    execute_edit_session_render,
)
from app.production.render_inputs import MAX_RENDER_SINGLE_INPUT_BYTES
from app.production.service import GraphService
from app.production.session_exports import SessionExports
from app.shared.errors import ConflictError, ValidationAppError
from app.storage.minio_store import reset_object_store_for_tests
from app.workers.render_context import resolve_manual_render_context
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.test_editing_timeline_schema import _adopted_version, _clip, _shot

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomclip-payload"


async def _exported_session(
    session: AsyncSession, *, clips: int = 1, export_format: str = "timeline_json",
    music: bool = False,
):
    project, user, shot, artifact = await _shot(session)
    assert artifact is not None
    store = reset_object_store_for_tests()
    stored = await store.put_bytes(object_key=f"obj/{uuid4().hex}", data=MP4, mime_type="video/mp4")
    artifact.object_key = stored.object_key
    artifact.content_hash = stored.content_hash
    artifact.byte_size = stored.byte_size
    artifact.mime_type = "video/mp4"
    music_artifact = None
    metadata: dict[str, str | float] = {}
    if music:
        music_stored = await store.put_bytes(
            object_key=f"obj/{uuid4().hex}", data=b"ID3-music", mime_type="audio/mpeg"
        )
        music_artifact = Artifact(
            project_id=project.id,
            artifact_type="audio",
            storage_state="available",
            object_key=music_stored.object_key,
            content_hash=music_stored.content_hash,
            mime_type="audio/mpeg",
            byte_size=music_stored.byte_size,
        )
        session.add(music_artifact)
        await session.flush()
        metadata = {"music_artifact_id": str(music_artifact.id), "music_volume": 0.25}
    await session.flush()
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Edit")
    clips = [_clip(shot, artifact, order=index + 1) for index in range(clips)]
    # Subtitles come from the clip text; without any, no SRT is produced.
    clips[0]["subtitle"] = "第一句字幕"
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=row.id,
        timeline={"schema_version": 2, "clips": clips, "metadata": metadata},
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
    return project, user, shot, artifact, saved, export, store, music_artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("export_format", ["mp4", "srt"])
async def test_render_freezes_the_version_and_delivers_mp4_and_srt(
    session: AsyncSession,
    export_format: str,
) -> None:
    project, user, _shot_row, _artifact, saved, export, store, _music = await _exported_session(
        session, export_format=export_format
    )
    run = await create_edit_session_render(
        session,
        project_id=project.id,
        session_id=saved.id,
        export_id=export.id,
        actor_id=user.id,
        resolve_context=resolve_manual_render_context,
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


def _decode_waveform(video: Path) -> array:
    pcm = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-map", "0:a:0",
            "-f", "s16le", "-ac", "1", "-ar", "16000", "-",
        ],
        capture_output=True, check=True, timeout=30,
    )
    return array("h", pcm.stdout)


def _original_tone_amplitude(signal: array) -> float:
    angle = math.tau * 701 / 16000
    return 2 * math.hypot(
        sum(sample * math.cos(index * angle) for index, sample in enumerate(signal)),
        sum(sample * math.sin(index * angle) for index, sample in enumerate(signal)),
    ) / len(signal)


@pytest.mark.parametrize(("writer", "retain"), [
    ("manual", False), ("manual", True), ("final_film", True),
])
async def test_opted_in_private_video_delivers_real_original_sound(
    session: AsyncSession, tmp_path, monkeypatch: pytest.MonkeyPatch, writer: str, retain: bool,
) -> None:
    from app.api.schemas.review_editing import EditTimelineUpdateRequest
    from app.api.v1.review_editing import get_timeline_preview_plan
    from app.production.delivery_graph import FINAL_FILM_NODE
    from app.production.final_film import (
        execute_final_film_node_run,
        queue_final_film_render,
    )
    from tests.fixtures.final_film_seed import _fake_enqueue

    monkeypatch.setattr(
        "app.runtime.scheduler.NodeRunScheduler.enqueue_node_run_only", _fake_enqueue,
    )
    monkeypatch.setattr(
        "app.production.timeline_renderer.get_settings",
        lambda: SimpleNamespace(app_env="production"),
    )
    source = tmp_path / "tone-source.mp4"
    # A generated local test tone, not a real media or Provider request. Presence
    # of a stream alone is insufficient: silent legacy renders also have AAC.
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
            "-i", "color=c=blue:s=160x96:r=24:d=1.2",
            "-f", "lavfi", "-i", "sine=frequency=701:sample_rate=48000:duration=1.2",
            "-c:v", "libx264", "-c:a", "aac", "-threads", "1", "-shortest", str(source),
        ],
        check=True, timeout=30,
    )
    project, user, shot, _ = await _shot(session, formal=False)
    asset, version, picture, member = await _adopted_version(session, project=project, user=user)
    store = reset_object_store_for_tests()
    stored = await store.put_bytes(
        object_key=f"obj/{uuid4().hex}", data=source.read_bytes(), mime_type="video/mp4",
    )
    picture.object_key = stored.object_key
    picture.content_hash = stored.content_hash
    picture.byte_size = stored.byte_size
    picture.duration_seconds = Decimal("1.200")
    await session.flush()
    adapter = EditingAdapter(session)
    row = await adapter.create_session(project_id=project.id, user_id=user.id, name="Audio choice")
    draft = {
        "schema_version": 2,
        "clips": [
            {
                **_clip(shot, picture),
                "source": {
                    "kind": "asset_version",
                    "asset_id": str(asset.id),
                    "asset_version_id": str(version.id),
                    "asset_version_reference_id": str(member.id),
                },
                "source_in_seconds": 0.2, "source_out_seconds": 0.9, "duration_seconds": 0.7,
                "subtitle": "The cut", "audio_volume": 0.7,
                **({"retain_source_audio": True} if retain else {}),
            },
        ],
        "metadata": {},
    }
    body = EditTimelineUpdateRequest.model_validate(
        {"timeline": draft, "expected_session_version": 1}
    )
    preview = await get_timeline_preview_plan(project.id, row.id, body, user, session, None)
    assert row.version == 1
    assert preview.clips[0].video_artifact_id == picture.id
    assert preview.clips[0].audio_artifact_id is None
    assert preview.clips[0].retain_source_audio is (True if retain else None)
    assert preview.clips[0].source_in_ms == 200 and preview.clips[0].end_ms == 700

    saved = await adapter.save_timeline(
        project_id=project.id, session_id=row.id, timeline=draft, expected_session_version=1,
    )
    await session.commit()
    if writer == "manual":
        exported, _ = await SessionExports(session).create_session_export(
            project_id=project.id, session_id=saved.id, requested_by=user.id, format="mp4",
            idempotency_key=f"export-source-audio-{uuid4()}",
        )
        run = await create_edit_session_render(
            session, project_id=project.id, session_id=saved.id, export_id=exported.id,
            actor_id=user.id, resolve_context=resolve_manual_render_context,
        )
        assert run.input_snapshot["instructions"][0].get("retain_source_audio") is (
            True if retain else None
        )
        assert run.input_snapshot["instructions"][0]["audio_artifact_id"] is None
        node_key, execute = "edit_session_render", execute_edit_session_render
    else:
        job = await queue_final_film_render(
            session, project_id=project.id, edit_session_id=saved.id, actor_id=user.id,
            expected_timeline_version=saved.version, idempotency_key=f"film-source-audio-{uuid4()}",
            name="Original audio", resolve_context=resolve_manual_render_context,
        )
        run = await session.get(NodeRun, job.node_run_id)
        assert run is not None
        assert run.input_snapshot["timeline"]["clips"][0]["retain_source_audio"] is True
        run.status = "running"
        node_key, execute = FINAL_FILM_NODE, execute_final_film_node_run
    assert run.input_snapshot["source_hashes"] == {str(picture.id): picture.content_hash}
    assert run.input_snapshot["private_source_grants"][0]["selection"]["artifact_id"] == str(
        picture.id
    )
    await session.commit()
    materialized = await GraphService(session).materialize_definition(
        version_id=run.graph_version_id
    )
    result = await execute(session, run=run, node=materialized.nodes[node_key], obj_store=store)
    await session.commit()
    media = await session.get(Artifact, result.artifact_id)
    assert media is not None
    subtitles = await session.scalar(select(Artifact).where(
        Artifact.produced_by_run_id == run.id, Artifact.artifact_type == "subtitle",
    ))
    assert subtitles is not None
    assert await store.get_bytes(object_key=subtitles.object_key) == (
        b"1\n00:00:00,000 --> 00:00:00,700\nThe cut\n"
    )
    operation = await session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
    )
    assert operation is not None and operation.actual_provider == "local_ffmpeg"
    delivered = tmp_path / "delivered.mp4"
    delivered.write_bytes(await store.get_bytes(object_key=media.object_key))
    signal = _decode_waveform(delivered)
    assert len(signal) / 16000 == pytest.approx(0.7, abs=0.1)
    peak = max(abs(sample) for sample in signal)
    amplitude = _original_tone_amplitude(signal)
    rms = math.sqrt(sum(sample * sample for sample in signal) / len(signal))
    mean = sum(signal) / len(signal)
    centered_rms = math.sqrt(sum((sample - mean) ** 2 for sample in signal) / len(signal))
    if retain:
        assert peak > 700
        assert amplitude > 500 and rms > 250
    else:
        from app.production.timeline_renderer import TimelineRenderClip, render_timeline

        # AAC may have a small nonzero noise floor. Compare the entire decoded
        # result with a silent control, and prove the source's known tone is absent.
        bare_picture = tmp_path / "no-source-audio.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-i", str(source),
                "-map", "0:v:0", "-c:v", "copy", "-an", str(bare_picture),
            ],
            check=True, timeout=30,
        )
        control = await render_timeline(
            [TimelineRenderClip(
                **run.input_snapshot["instructions"][0], video_path=bare_picture,
            )],
            lineage=run.input_snapshot["timeline_hash"],
            output_path=tmp_path / "silent-control.mp4",
            normalize_visual=True, local_inputs=True,
        )
        assert signal == _decode_waveform(control.output_path)
        assert amplitude < 1
    print(
        f"{writer}, retain={retain}: peak {peak}; RMS {rms:.1f}; "
        f"DC-removed RMS {centered_rms:.1f}; 701 Hz {amplitude:.2f}"
    )


async def test_manual_render_inherits_plan_context_after_a_later_edit(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.assets.models import ProjectFile, ProjectFileRevision, Scene, ScriptDocument
    from app.assets.render_lineage import render_origins_available
    from app.assets.source_use import SourceUseService
    from app.assets.source_use_models import ArtifactSourceUse
    from app.director.agent_sources import direct_source_basis
    from app.director.assistant_models import DirectorThread
    from app.director.business_flows import DomainFlowObservation
    from app.director.complete_film_plan import CompleteFilmPlanInput, film_episode_key
    from app.director.master_runs import MasterRunService
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.director.turn_models import DirectorTurn
    from app.editing.timeline_schema import timeline_hash
    from app.shared.errors import ValidationAppError
    from app.shared.production_source_evidence import (
        RENDER_CONTEXT_SOURCE_EVIDENCE,
        MediaContextSourceGrant,
    )
    from app.workers.planned_dispatch import require_node_run_dispatch

    project, user, shot, artifact, saved, _, store, _music = await _exported_session(
        session, export_format="mp4",
    )
    scene = await session.get(Scene, shot.scene_id)
    assert scene is not None
    project.work_type, project.planned_episode_count = "single_comic", 1
    script = "# 第1集：桥\n## 场景1：桥\n### 镜头1：远景\n画面：灯亮。"
    session.add(ScriptDocument(
        project_id=project.id, imported_by=user.id, filename="bridge.md", raw_text=script,
        content_hash=sha256(script.encode()).hexdigest(),
    ))
    thread = DirectorThread(
        project_id=project.id, scope_type="project", scope_entity_id=project.id, created_by=user.id,
    )
    session.add(thread)
    await session.flush()
    turn = DirectorTurn(
        project_id=project.id, workspace_id=project.workspace_id, actor_id=user.id,
        thread_id=thread.id, scope_type="project", scope_entity_id=project.id, turn_kind="agent",
        request_key="protected-local-render", context_hash="1" * 64, status="completed",
        intent_snapshot={"intent": "create_goal", "research": {"fixture": "source text"}},
    )
    session.add(turn)
    await session.flush()
    basis = direct_source_basis(turn, "research")
    source = ProjectFile(project_id=project.id, filename="bridge.txt")
    session.add(source)
    await session.flush()
    source_revision = ProjectFileRevision(
        project_id=project.id, file_id=source.id, number=1, filename=source.filename,
        object_key="bridge.txt", content_hash="2" * 64, byte_size=8, mime_type="text/plain",
        request_key="local-render-file", request_hash="3" * 64,
    )
    session.add(source_revision)
    await session.flush()
    source_use = SourceUseService(session, actor=user, project=project)
    declaration = await source_use.declare(
        file_revision_id=source_revision.id, allowed_uses=["creation", "export"],
        statement="允许本地创作和导出。", request_key="local-render-source",
    )
    grant = MediaContextSourceGrant(
        origin_turn_id=turn.id, origin_snapshot_hash=basis.origins[0].snapshot_hash,
        file_revision_id=source_revision.id, content_hash=source_revision.content_hash,
        input_role="context:0",
        source_revisions={declaration.subject_id: declaration.id},
    )
    permitted = True

    async def freeze_context(*args, **kwargs):
        assert kwargs["basis"] == basis and kwargs["purpose"] == "render"
        return (grant,) if permitted else ()

    async def freeze_timeline(*args, **kwargs):
        return saved.timeline

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", freeze_timeline)
    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_media_context_sources", freeze_context,
    )
    monkeypatch.setattr("app.workers.render_context.freeze_media_context_sources", freeze_context)
    service = MasterRunService(session, actor=user, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="用资料编辑桥面")
    film = CompleteFilmPlanInput.model_validate({
        "title": "桥", "episodes": [{
            "episode_number": 1, "title": "桥", "story_markdown": script,
            "clips": [{"source": {
                "kind": "public_material", "publication_id": str(uuid4()),
                "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4()),
            }, "duration_seconds": 5, "subtitle": "初版字幕"}],
        }],
    })
    plan, prop = await service.propose_complete_film(turn, film=film, source_basis=basis)
    approval = await ProposalService(session, actor=user).partial_apply(
        project=project, proposal_id=prop, apply_input=PartialApplyInput(decisions=[
            ProposalDecision(item_id=plan.decision_ref, decision="accepted"),
        ]),
    )
    assert approval.accepted == [plan.decision_ref]
    saved.episode_id = scene.episode_id
    flows = service._flows()
    instance = next(row for row in await flows.list_for_run(run.id)
                    if row.flow_key == film_episode_key(1))
    save = next(step for step in await flows.steps(instance.id) if step.step_key == "save_edit")
    saved_version = saved.version
    await flows.record_domain_observation(
        run=run, instance=instance, step=save, observation=DomainFlowObservation(
            "succeeded", evidence={
                "episode_id": str(saved.episode_id), "edit_session_id": str(saved.id),
                "timeline_version": saved_version, "timeline_hash": timeline_hash(saved.timeline),
            },
        ),
    )
    await service.control(run_id=run.id, operation="pause", expected_revision=run.revision)
    clip = _clip(shot, artifact, order=1)
    clip["subtitle"] = "后期字幕"
    edited = await EditingAdapter(session).save_timeline(
        project_id=project.id, session_id=saved.id, expected_session_version=saved_version,
        timeline={"schema_version": 2, "clips": [clip], "metadata": {}},
    )
    export, _ = await SessionExports(session).create_session_export(
        project_id=project.id, session_id=edited.id, requested_by=user.id,
        format="mp4", idempotency_key="protected-new-edit",
    )
    job = await create_edit_session_render(
        session, project_id=project.id, session_id=edited.id, export_id=export.id,
        actor_id=user.id, resolve_context=resolve_manual_render_context,
    )
    frozen = job.input_snapshot[RENDER_CONTEXT_SOURCE_EVIDENCE]
    assert frozen["execution"] is None and frozen["timeline_version"] == saved_version + 1
    [origin] = frozen["origin_saves"]
    assert origin["saved_version"] == saved_version and origin["plan_id"] == str(plan.id)
    await session.commit()
    materialized = await GraphService(session).materialize_definition(
        version_id=job.graph_version_id,
    )
    result = await execute_edit_session_render(
        session, run=job, node=materialized.nodes["edit_session_render"], obj_store=store,
        before_planned_dispatch=require_node_run_dispatch,
    )
    subtitle_id = UUID(export.manifest["subtitle_artifact_id"])
    uses = list(await session.scalars(select(ArtifactSourceUse).where(
        ArtifactSourceUse.consumer_node_run_id == job.id,
    )))
    assert {row.artifact_id for row in uses} == {result.artifact_id, subtitle_id}
    assert {row.source_revision_id for row in uses} == {declaration.id}
    assert run.status == "paused" and run.current_plan_id == plan.id
    for artifact_id in (result.artifact_id, subtitle_id):
        assert await render_origins_available(session, project.id, artifact_id)

    permitted = False
    await source_use.declare(
        file_revision_id=source_revision.id, allowed_uses=[], state="revoked",
        statement="撤回资料导出许可。", request_key="revoke-local-render-source",
    )
    for artifact_id in (result.artifact_id, subtitle_id):
        assert not await render_origins_available(session, project.id, artifact_id)
    later_export, _ = await SessionExports(session).create_session_export(
        project_id=project.id, session_id=edited.id, requested_by=user.id,
        format="mp4", idempotency_key="protected-revoked",
    )
    with pytest.raises(ValidationAppError) as denied:
        await create_edit_session_render(
            session, project_id=project.id, session_id=edited.id, export_id=later_export.id,
            actor_id=user.id, resolve_context=resolve_manual_render_context,
        )
    assert denied.value.details["code"] == "RENDER_CONTEXT_SOURCE_CHANGED"


@pytest.mark.asyncio
async def test_dispatch_is_idempotent_per_frozen_snapshot(session: AsyncSession) -> None:
    project, user, _shot_row, _artifact, saved, export, _store, _music = await _exported_session(
        session
    )
    first = await create_edit_session_render(
        session, project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    saved.version += 1
    await session.commit()
    again = await create_edit_session_render(
        session, project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    assert again.id == first.id
    runs = list(
        await session.scalars(select(NodeRun).where(NodeRun.graph_node_id == first.graph_node_id))
    )
    assert len(runs) == 1


@pytest.mark.asyncio
async def test_a_stale_export_cannot_render_a_newer_session(session: AsyncSession) -> None:
    project, user, shot, artifact, saved, export, _store, _music = await _exported_session(
        session
    )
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
            resolve_context=resolve_manual_render_context,
        )
    assert stale.value.details["code"] == "RENDER_VERSION_STALE"


async def test_failed_render_retries_once_with_same_receipt(session):
    project, user, _, _, saved, export, _, _music = await _exported_session(
        session, export_format="mp4"
    )
    args = dict(
        project_id=project.id, session_id=saved.id, export_id=export.id, actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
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


@pytest.mark.asyncio
async def test_episode_render_freezes_and_mixes_background_music(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.production import timeline_renderer

    project, user, _shot, _artifact, saved, export, store, music = await _exported_session(
        session, export_format="mp4", music=True
    )
    assert music is not None
    run = await create_edit_session_render(
        session,
        project_id=project.id,
        session_id=saved.id,
        export_id=export.id,
        actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    assert run.input_snapshot["music"] == {
        "artifact_id": str(music.id),
        "volume": 0.25,
    }
    assert run.input_snapshot["source_hashes"][str(music.id)] == music.content_hash

    captured: dict[str, object] = {}
    original = timeline_renderer.render_timeline

    async def spy(*args, **kwargs):
        captured.update(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(timeline_renderer, "render_timeline", spy)
    materialized = await GraphService(session).materialize_definition(
        version_id=run.graph_version_id
    )
    await execute_edit_session_render(
        session,
        run=run,
        node=materialized.nodes["edit_session_render"],
        obj_store=store,
    )
    await session.commit()
    assert captured["music_volume"] == 0.25
    music_path = captured["music_path"]
    assert music_path is not None and Path(str(music_path)).name == str(music.id)


@pytest.mark.asyncio
async def test_episode_render_rejects_oversized_input_before_queue(
    session: AsyncSession,
) -> None:
    project, user, _shot, artifact, saved, export, _store, _music = await _exported_session(
        session, export_format="mp4"
    )
    artifact.byte_size = MAX_RENDER_SINGLE_INPUT_BYTES + 1
    await session.flush()
    with pytest.raises(ValidationAppError) as rejected:
        await create_edit_session_render(
            session,
            project_id=project.id,
            session_id=saved.id,
            export_id=export.id,
            actor_id=user.id,
            resolve_context=resolve_manual_render_context,
        )
    assert rejected.value.details["code"] == "RENDER_INPUT_TOO_LARGE"
