"""Real PG + MinIO crash/network/concurrent cleanup proofs; no paid Provider."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import urllib3
from app.config import get_settings
from app.delivery.models import Export
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.final_film import execute_final_film_node_run, queue_final_film_render
from app.production.final_film_uploads import cleanup_final_film_uploads
from app.runtime.scheduler import NodeRunScheduler
from app.storage import scratch
from app.storage.minio_store import MinioObjectStore
from app.workers.render_context import resolve_manual_render_context
from minio import Minio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_phase5_restart_recovery_pg import pg_session as pg_session
from test_phase5_restart_recovery_pg import pytestmark as pytestmark

from fixtures.final_film_seed import _fake_enqueue, _seed_renderable_final_film


async def _queued(session, monkeypatch, store, *, key, caption: str | None = None):
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, _, _ = await _seed_renderable_final_film(session, object_store=store)
    if caption:
        timeline = dict(edit.timeline)
        clips = [dict(clip) for clip in timeline["clips"]]
        clips[0]["subtitle"] = caption
        edit.timeline = {**timeline, "clips": clips}
        await session.flush()
    queued = await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=user.id,
        idempotency_key=key,
        name="Fault proof",
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    return project.id, user.id, edit.id, queued.node_run_id


async def test_real_sigkill_preserves_journal_and_recovers_only_orphans(
    pg_session,
    monkeypatch,
    tmp_path,
):
    session = pg_session
    store = MinioObjectStore(get_settings())
    project_id, _, _, run_id = await _queued(session, monkeypatch, store, key="kill-proof")
    temp_root = tmp_path / "worker-temp"
    temp_root.mkdir()
    process = subprocess.Popen(
        [sys.executable, "tests/fixtures/final_film_kill_worker.py", str(run_id)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": str(temp_root)},
    )
    assert process.stdout is not None
    try:
        line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 25)
        assert line, (
            process.stderr.read() if process.poll() is not None else "worker not at upload barrier"
        )
        evidence = json.loads(line)
        key, directory = evidence["uploaded_key"], Path(evidence["scratch"])
        assert await store.get_size(object_key=key) > 0
        assert directory.parent == temp_root / "dramaforge-owned-media-v1"
        monkeypatch.setattr(scratch, "_root", lambda: directory.parent)
        assert scratch.sweep_owned_media() == 0
        process.kill()
        await asyncio.to_thread(process.wait, 10)
        assert scratch.sweep_owned_media() == 1 and not directory.exists()
        operation = await session.scalar(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run_id)
        )
        assert (
            operation.request_summary["upload_objects"] and operation.status == "submission_started"
        )
        assert await cleanup_final_film_uploads(session, node_run_id=run_id, store=store) == 0
        operation.submitted_at = datetime.now(UTC) - timedelta(minutes=32)
        await session.commit()
        assert await cleanup_final_film_uploads(session, node_run_id=run_id, store=store) >= 1
        with pytest.raises(KeyError):
            await store.get_size(object_key=key)
        assert (
            await session.scalar(
                select(func.count()).select_from(Export).where(Export.project_id == project_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Artifact)
                .where(Artifact.produced_by_run_id == run_id)
            )
            == 0
        )
        # Unknown in-flight PUTs keep their journal even after a successful sweep.
        await session.refresh(operation)
        assert operation.request_summary["upload_objects"]
        assert operation.request_summary["uploads_finished"] is False
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.wait, 10)
        for handle in (process.stdout, process.stderr):
            if handle:
                handle.close()


async def test_storage_response_loss_and_concurrent_cleanup_keep_successful_delivery(
    pg_session,
    monkeypatch,
):
    session = pg_session
    settings = get_settings()
    store = MinioObjectStore(settings)
    project_id, _, _, run_id = await _queued(session, monkeypatch, store, key="network-proof")
    run = await session.get(NodeRun, run_id)
    run.status = "running"
    await session.commit()
    node = await session.get(GraphNode, run.graph_node_id)
    target = urlsplit(settings.minio_endpoint)
    dropped = []

    async def lose_response(reader, writer):
        upstream_reader, upstream_writer = await asyncio.open_connection(
            target.hostname, target.port or 9000
        )
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(
                (
                    int(line.split(b":", 1)[1])
                    for line in header.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                0,
            )
            upstream_writer.write(header)
            while length:
                chunk = await reader.read(min(65536, length))
                if not chunk:
                    raise ConnectionError("incomplete request")
                upstream_writer.write(chunk)
                await upstream_writer.drain()
                length -= len(chunk)
            await upstream_writer.drain()
            # Actual MinIO has answered the completed write. Drop that response
            # before the SDK sees it, rather than replacing storage with a mock.
            await upstream_reader.readuntil(b"\r\n\r\n")
            dropped.append(True)
        finally:
            upstream_writer.close()
            writer.close()
            await upstream_writer.wait_closed()
            await writer.wait_closed()

    server = await asyncio.start_server(lose_response, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    class DisconnectedUploadStore(MinioObjectStore):
        def iter_bytes(self, **kwargs):
            return store.iter_bytes(**kwargs)

    disconnected = DisconnectedUploadStore(settings)
    disconnected._client = Minio(
        f"127.0.0.1:{port}",
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
        secure=False,
        region=settings.minio_region,
        http_client=urllib3.PoolManager(retries=False, timeout=urllib3.Timeout(connect=2, read=2)),
    )
    try:
        with pytest.raises((OSError, urllib3.exceptions.HTTPError)):
            await execute_final_film_node_run(session, run=run, node=node, obj_store=disconnected)
        assert dropped, "the failure must happen after a real MinIO response"
    finally:
        server.close()
        await server.wait_closed()
    await session.refresh(run)
    assert run.status == "failed"
    operation = await session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == run_id)
    )
    keys = list(operation.request_summary["upload_objects"])
    assert keys, "failed network cleanup must keep discoverable keys"
    assert (
        await session.scalar(
            select(func.count()).select_from(Export).where(Export.project_id == project_id)
        )
        == 0
    )

    # A separate successful film runs while two cleanup callers compete on the
    # failed upload. They must preserve its Artifact and every source object.
    good_project, _, _, good_id = await _queued(session, monkeypatch, store, key="successful-proof")
    good_run = await session.get(NodeRun, good_id)
    good_run.status = "running"
    await session.commit()
    good_node = await session.get(GraphNode, good_run.graph_node_id)
    factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def clean():
        async with factory() as separate:
            return await cleanup_final_film_uploads(separate, node_run_id=run_id, store=store)

    result, _, _ = await asyncio.gather(
        execute_final_film_node_run(session, run=good_run, node=good_node, obj_store=store),
        clean(),
        clean(),
    )
    artifact = await session.get(Artifact, result.artifact_id)
    assert artifact and await store.get_size(object_key=artifact.object_key) == artifact.byte_size
    assert (
        await session.scalar(
            select(func.count()).select_from(Export).where(Export.project_id == good_project)
        )
        == 1
    )
    for key in keys:
        with pytest.raises(KeyError):
            await store.get_size(object_key=key)


async def test_two_process_scoped_export_requests_share_one_run_and_completed_artifact(
    pg_session, monkeypatch
):
    session = pg_session
    store = MinioObjectStore(get_settings())
    project, user, edit, _, _ = await _seed_renderable_final_film(session, object_store=store)
    project_id, actor_id, edit_id = project.id, user.id, edit.id
    enqueued = []

    async def enqueue(_self, node_run_id):
        enqueued.append(node_run_id)
        return f"job-{node_run_id}"

    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", enqueue)
    factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def request():
        async with factory() as separate:
            result = await queue_final_film_render(
                separate,
                project_id=project_id,
                edit_session_id=edit_id,
                expected_timeline_version=1,
                actor_id=actor_id,
                idempotency_key="concurrent-export",
                name="Concurrent",
                resolve_context=resolve_manual_render_context,
            )
            await separate.commit()
            return result

    first, second = await asyncio.gather(request(), request())
    assert first.node_run_id == second.node_run_id and len(enqueued) == 1
    run = await session.get(NodeRun, first.node_run_id)
    node = await session.get(GraphNode, run.graph_node_id)
    run.status = "running"
    await session.commit()
    completed = await execute_final_film_node_run(session, run=run, node=node, obj_store=store)
    replay_a, replay_b = await asyncio.gather(request(), request())
    assert replay_a.node_run_id == replay_b.node_run_id == run.id
    assert replay_a.result.artifact_id == replay_b.result.artifact_id == completed.artifact_id
    assert len(enqueued) == 1
    assert (
        await session.scalar(
            select(func.count()).select_from(Export).where(Export.project_id == project_id)
        )
        == 1
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(ProviderOperation)
            .where(ProviderOperation.node_run_id == run.id)
        )
        == 1
    )
    artifact = await session.get(Artifact, completed.artifact_id)
    assert await store.get_size(object_key=artifact.object_key) == artifact.byte_size


async def test_concurrent_prepare_confirmations_reuse_one_set_of_runs(pg_session, monkeypatch):
    from app.production.command_models import ProductionCommandAuthorization
    from app.production.final_film import (
        approve_preparation,
        prepare_formal_tail,
        preview_formal_tail,
    )
    from app.shared.errors import ConflictError

    project, actor, edit, _, _ = await _seed_renderable_final_film(pg_session, canonical_graph=True)
    await pg_session.commit()
    scope = dict(
        project_id=project.id, edit_session_id=edit.id, expected_timeline_version=edit.version
    )
    preview = await preview_formal_tail(pg_session, **scope)
    keys = [op.operation_key for op in preview.operations]
    assert keys
    confirmation = dict(
        **scope, actor_id=actor.id, preparation_fingerprint=preview.preparation_fingerprint
    )
    before = await pg_session.scalar(
        select(func.count(NodeRun.id)).where(NodeRun.project_id == project.id)
    )
    with pytest.raises(ConflictError):
        await prepare_formal_tail(pg_session, **confirmation, command_authorization_ids=[])
    await pg_session.rollback()
    factory = async_sessionmaker(pg_session.bind, expire_on_commit=False)

    async def confirm():
        async with factory() as session:
            return await approve_preparation(session, **confirmation, operation_keys=keys)

    ids, duplicate = await asyncio.gather(confirm(), confirm())
    assert ids == duplicate

    async def submit():
        async with factory() as session:
            return await prepare_formal_tail(session, **confirmation, command_authorization_ids=ids)

    first, duplicate_receipt = await asyncio.gather(submit(), submit())
    assert await confirm() == ids
    assert first.node_run_ids == duplicate_receipt.node_run_ids
    assert len(set(first.node_run_ids)) == len(keys)
    assert await pg_session.scalar(
        select(func.count(NodeRun.id)).where(NodeRun.project_id == scope["project_id"])
    ) == before + len(keys)
    assert await pg_session.scalar(
        select(func.count(ProductionCommandAuthorization.id)).where(
            ProductionCommandAuthorization.id.in_(ids),
            ProductionCommandAuthorization.status == "accepted",
        )
    ) == len(keys)
    assert (
        await pg_session.scalar(
            select(func.count(ProviderOperation.id)).where(
                ProviderOperation.node_run_id.in_(first.node_run_ids)
            )
        )
        == 0
    )

    # Duplicate Worker deliveries must not turn the one accepted voice command
    # into a second upstream request, including the window before its result commits.
    import io
    import wave

    import httpx
    from app.execution.voice_path import execute_voice_node_run
    from app.providers.voice_runtime import get_voice_adapter
    from app.shared.errors import ValidationAppError
    from app.storage.minio_store import reset_object_store_for_tests

    wav = io.BytesIO()
    with wave.open(wav, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(bytes(12000))
    requests = []

    def upstream(request):
        requests.append(request)
        return httpx.Response(200, content=wav.getvalue(), headers={"content-type": "audio/wav"})

    async def fixture_key(*args, **kwargs):
        return "fixture-key"

    async def isolated_adapter(spec, **kwargs):
        return await get_voice_adapter(spec, **kwargs, transport=httpx.MockTransport(upstream))

    monkeypatch.setattr("app.providers.workspace_credentials.configured_byok_keyring", lambda: {})
    monkeypatch.setattr("app.security.credentials.read_credential_by_id", fixture_key)
    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", isolated_adapter)
    voice_id = await pg_session.scalar(
        select(NodeRun.id).where(
            NodeRun.id.in_(first.node_run_ids),
            NodeRun.input_snapshot["node_key"].as_string() == "voice",
        )
    )
    assert voice_id is not None
    store = reset_object_store_for_tests()

    async def deliver():
        async with factory() as session:
            run = await session.get(NodeRun, voice_id)
            node = await session.get(GraphNode, run.graph_node_id)
            result = await execute_voice_node_run(
                session,
                run=run,
                node=node,
                snapshot=run.input_snapshot,
                store=store,
                prompt=run.input_snapshot["dialogue"],
            )
            await session.commit()
            return result

    outcomes = await asyncio.gather(deliver(), deliver(), return_exceptions=True)
    rejected = [result for result in outcomes if isinstance(result, BaseException)]
    assert len(rejected) == 1 and isinstance(rejected[0], ValidationAppError), outcomes
    assert "VOICE_OPERATION_ALREADY_SUBMITTED" in str(rejected[0])
    assert len(requests) == 1
    original = await pg_session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == voice_id)
    )
    assert original.status == "succeeded"


@pytest.mark.parametrize("phase", ["claimed", "encoding"])
async def test_killed_local_worker_replays_one_explicit_retry(pg_session, monkeypatch, phase):
    from app.production.final_film_uploads import reconcile_local_render

    session = pg_session
    store = MinioObjectStore(get_settings())
    project, owner, edit, old = await _queued(
        session, monkeypatch, store, key="local-crash-" + phase, caption="隔离渲染恢复验证"
    )
    process = subprocess.Popen(
        [sys.executable, "tests/fixtures/final_film_kill_worker.py", str(old), phase],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout
        line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 25)
        assert line and json.loads(line)["phase"] == phase
        process.kill()
        await asyncio.to_thread(process.wait, 10)
        run = await session.get(NodeRun, old, populate_existing=True)
        assert run.status == "running" and run.started_at is not None
        run.started_at = datetime.now(UTC) - timedelta(minutes=32)
        await session.commit()
        await reconcile_local_render(session, old)
        assert run.status == "failed" and run.result_artifact_id is None
        args = dict(
            project_id=project,
            edit_session_id=edit,
            expected_timeline_version=1,
            actor_id=owner,
            idempotency_key="local-crash-" + phase,
            name="Fault proof",
            resolve_context=resolve_manual_render_context,
        )
        retry = await queue_final_film_render(session, **args)
        assert retry.node_run_id != old and retry.attempt_no == 2
        assert (await queue_final_film_render(session, **args)).node_run_id == retry.node_run_id
        next_run = await session.get(NodeRun, retry.node_run_id)
        node = await session.get(GraphNode, next_run.graph_node_id)
        next_run.status = "running"
        await session.commit()
        await execute_final_film_node_run(session, run=next_run, node=node, obj_store=store)
        readback = await queue_final_film_render(session, **args)
        assert readback.status == "completed" and readback.node_run_id == retry.node_run_id
        assert readback.result and readback.result.subtitle_artifact_id
        assert (
            await session.scalar(
                select(func.count()).select_from(Export).where(Export.project_id == project)
            )
            == 1
        )
        providers = list(
            await session.scalars(
                select(ProviderOperation.actual_provider).where(
                    ProviderOperation.node_run_id.in_([old, retry.node_run_id])
                )
            )
        )
        assert providers and set(providers) == {"local_ffmpeg"}
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.wait, 10)
        for handle in (process.stdout, process.stderr):
            if handle:
                handle.close()


async def test_killed_legacy_edit_upload_keeps_receipt_and_retries_cleanly(pg_session):
    from app.production.edit_session_render import (
        create_edit_session_render,
        execute_edit_session_render,
    )
    from app.production.final_film_uploads import reconcile_local_render
    from app.production.session_exports import SessionExports

    db = pg_session
    store = MinioObjectStore(get_settings())
    project, user, edit, *_ = await _seed_renderable_final_film(db, object_store=store)
    clips = [dict(clip) for clip in edit.timeline["clips"]]
    clips[0]["subtitle"] = "合成字幕"
    edit.timeline = {**edit.timeline, "clips": clips}
    await db.flush()
    receipt, _ = await SessionExports(db).create_session_export(
        project_id=project.id,
        session_id=edit.id,
        requested_by=user.id,
        format="mp4",
        idempotency_key="interrupted-edit",
    )
    args = dict(
        project_id=project.id, session_id=edit.id, export_id=receipt.id, actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
    first = await create_edit_session_render(db, **args)
    await db.commit()
    process = subprocess.Popen(
        [sys.executable, "tests/fixtures/final_film_kill_worker.py", str(first.id)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout
        line = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), 25)
        assert line, (
            process.stderr.read() if process.stderr and process.poll() is not None else "no upload"
        )
        key = json.loads(line)["uploaded_key"]
        assert await store.get_size(object_key=key) > 0
        process.kill()
        await asyncio.to_thread(process.wait, 10)
        first.started_at = datetime.now(UTC) - timedelta(minutes=32)
        await db.commit()
        await reconcile_local_render(db, first.id)
        await db.refresh(receipt)
        assert receipt.result_artifact_id is None and receipt.status == "failed"
        assert await cleanup_final_film_uploads(db, node_run_id=first.id, store=store) >= 1
        with pytest.raises(KeyError):
            await store.get_size(object_key=key)
        retry = await create_edit_session_render(db, **args)
        assert retry.parent_run_id == first.id and retry.attempt_no == first.attempt_no + 1
        await db.commit()
        retry.status = "running"
        await db.commit()
        await execute_edit_session_render(
            db, run=retry, node=await db.get(GraphNode, retry.graph_node_id), obj_store=store
        )
        await db.commit()
        old, replayed = await SessionExports(db).create_session_export(
            project_id=project.id,
            session_id=edit.id,
            requested_by=user.id,
            format="mp4",
            idempotency_key="interrupted-edit",
        )
        assert not replayed and old.id == receipt.id and old.status == "completed"
        assert old.manifest["subtitle_artifact_id"] and old.render_node_run_id == retry.id
    finally:
        if process.poll() is None:
            process.kill()
        await asyncio.to_thread(process.wait, 10)
        for handle in (process.stdout, process.stderr):
            if handle:
                handle.close()

@pytest.mark.parametrize(
    ("before_cancel", "expected_status"),
    [("queued", "cancelled"), ("running", "cancel_requested")],
)
async def test_waiting_film_retry_returns_the_cancelled_attempt(
    pg_session, monkeypatch, before_cancel, expected_status
):
    from app.access.models import Project
    from app.production import final_film
    from app.production.run_control import ProductionRunControl

    project_id, actor_id, edit_id, first_id = await _queued(
        pg_session, monkeypatch, MinioObjectStore(get_settings()), key="cancel-retry"
    )
    first = await pg_session.get(NodeRun, first_id)
    first.status = "failed"
    await pg_session.commit()

    factory = async_sessionmaker(pg_session.bind, expire_on_commit=False)
    seen = asyncio.Event()
    resume = asyncio.Event()
    read_original = final_film.existing_film_command
    enqueued = []

    async def observe(session, **kwargs):
        original = await read_original(session, **kwargs)
        if session.info.get("wait_before_retry"):
            assert original.node_run_id == first_id and original.status == "failed"
            seen.set()
            await resume.wait()
        return original

    async def enqueue(_scheduler, node_run_id):
        enqueued.append(node_run_id)
        return str(node_run_id)

    monkeypatch.setattr(final_film, "existing_film_command", observe)
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", enqueue)

    async def retry(*, wait=False):
        async with factory() as session:
            session.info["wait_before_retry"] = wait
            job = await queue_final_film_render(
                session, project_id=project_id, edit_session_id=edit_id,
                expected_timeline_version=1, actor_id=actor_id, idempotency_key="cancel-retry",
                name="Fault proof",
                resolve_context=resolve_manual_render_context,
            )
            await session.commit()
            return job

    waiting = asyncio.create_task(retry(wait=True))
    try:
        await asyncio.wait_for(seen.wait(), timeout=10)
        second = await retry()
        async with factory() as session:
            project = await session.get(Project, project_id)
            run = await session.get(NodeRun, second.node_run_id)
            assert run.status == "queued"
            if before_cancel == "running":
                run.status = "running"
                run.started_at = datetime.now(UTC)
                await session.flush()
            await ProductionRunControl(session).request_cancel(project=project, run_id=run.id)
            await session.commit()
    finally:
        resume.set()
        replay = await asyncio.wait_for(waiting, timeout=10)

    assert replay.node_run_id == second.node_run_id and replay.status == expected_status
    assert enqueued == [second.node_run_id]
    async with factory() as session:
        matching_runs = await session.scalar(
            select(func.count(NodeRun.id)).where(
                NodeRun.project_id == project_id,
                NodeRun.input_snapshot["idempotency_key"].as_string() == "cancel-retry",
            )
        )
        assert matching_runs == 2
