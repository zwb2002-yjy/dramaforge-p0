"""Phase 5 V2 Gate restart-recovery + binding-freeze evidence on real PostgreSQL.

Covers the Phase 5 Gate items that need persistence proof:

- Worker restart recovery: ``recover_interrupted_provider_jobs`` re-queues a
  running unified NodeRun through the real PG SQL function
  ``app.resumable_provider_node_run_contexts`` and the RLS scope path.
- API restart no task loss: the resident dispatcher re-enqueues a pending NodeRun
  from a durable Outbox row.
- 旧任务不会读取新的 Binding: a NodeRun created by ``queue_branch_nodes`` freezes
  ``model_binding_id`` at dispatch; when the project later re-points at a second
  binding, execution still submits against the frozen binding (explicit_binding),
  never the newer one.

No Provider is contacted; the worker is driven inline with a fake unified plugin.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project
from app.config import Settings, clear_settings_cache
from app.director.story_media_sources import recheck_workbench_story_media_sources
from app.events.models import OutboxEvent
from app.execution.experiment_nodes import queue_branch_nodes
from app.execution.models import (
    NodeRun,
    ProviderOperation,
)
from app.providers import registry as registry_module
from app.providers.registry import ProviderPlugin, register_plugin
from app.runtime.scheduler import NodeRunScheduler, WorkerRuntime
from app.shared.enums import OutboxStatus
from app.workers.planned_dispatch import require_node_run_dispatch
from pg_support import database_url
from pg_support import pg_session as pg_session
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.fixtures.postgres_projects import _project
from tests.fixtures.production_graph_pg import _seed_graph_and_run
from tests.fixtures.production_test_support import (
    _FAKE_MANIFEST,
    _RUNTIME_HOLDER,
    FAKE_PROFILE,
    FAKE_PROVIDER,
    _byok,
    _p5_plugin,
    _seed_binding,
)
from tests.fixtures.project_media import select_project_media


@pytest.fixture
def p5_plugin() -> ProviderPlugin:
    clear_settings_cache()
    _RUNTIME_HOLDER.clear()
    plugin = _p5_plugin()
    register_plugin(plugin)
    try:
        yield plugin
    finally:
        registry_module._registry.pop((FAKE_PROVIDER, FAKE_PROFILE), None)
        _RUNTIME_HOLDER.clear()
        clear_settings_cache()


# ---------------------------------------------------------------------------
# Test 1: Worker restart recovery on real PG
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_restart_requeues_resumable_unified_run_pg(
    pg_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers.jobs import recover_interrupted_provider_jobs

    user, project_id, workspace_id = await _project(pg_session)
    run = await _seed_graph_and_run(
        pg_session,
        project_id=project_id,
        user_id=user.id,
        node_key="keyframe",
        node_type="keyframe",
        status="running",
        snapshot={
            "shot_id": str(uuid4()),
            "node_key": "keyframe",
            "source_commit": "p5-restart-commit",
            "dispatch_generation": "initial-submit",
        },
    )
    await pg_session.flush()
    remote_id = f"p5-remote-{uuid4().hex[:8]}"
    # Recovery cannot steal an attempt inside the hard timeout + safety margin.
    old = datetime.now(UTC) - timedelta(minutes=32)
    run.started_at = old
    snapshot_before = dict(run.input_snapshot)
    op = ProviderOperation(
        node_run_id=run.id,
        attempt_no=1,
        purpose="primary",
        operation_kind="keyframe.generate",
        actual_provider=FAKE_PROVIDER,
        actual_model="p5-img-model",
        created_at=old,
        submitted_at=old,
        protocol_profile=FAKE_PROFILE,
        request_fingerprint="f" * 64,
        status="submitted",
        request_summary={"kind": "keyframe"},
        response_summary={},
        provider_operation_id=remote_id,
        resume_token={
            "provider_type": FAKE_PROVIDER,
            "protocol_profile": FAKE_PROFILE,
            "remote_task_id": remote_id,
            "query_kind": "task_id",
        },
        execution_path_version="unified-v1",
    )
    pg_session.add(op)
    await pg_session.commit()

    # recover_interrupted_provider_jobs opens its own session via
    # get_session_factory; route it to a fresh factory on the same PG target.
    factory_engine = create_async_engine(database_url(), pool_pre_ping=True)
    factory = async_sessionmaker(factory_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(
        "app.workers.jobs.get_session_factory",
        lambda: factory,
    )
    enqueue = AsyncMock(return_value="p5-resume-job")
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", enqueue)

    await recover_interrupted_provider_jobs({})

    # Re-open a fresh session: admission must preserve the running facts and identity.
    async with factory() as observer:
        await select_access_scope(
            observer,
            user_id=user.id,
            workspace_id=workspace_id,
            project_id=project_id,
        )
        observed_run = await observer.get(NodeRun, run.id)
        assert observed_run is not None
        assert observed_run.status == "running"
        assert observed_run.input_snapshot == snapshot_before
        observed_op = await observer.get(ProviderOperation, op.id)
        assert observed_op is not None
        assert observed_op.provider_operation_id == remote_id
        assert observed_op.attempt_no == 1
        assert observed_op.status == "submitted"
    # The resolver scans all recoverable rows in this isolated quality database,
    # including durable rows left by other matrix cases. Prove this run is
    # enqueued exactly once, and no resolved run is scheduled twice in one scan.
    scheduled = [call.args[0] for call in enqueue.await_args_list]
    assert scheduled.count(run.id) == 1
    assert len(scheduled) == len(set(scheduled))
    await factory_engine.dispose()


# ---------------------------------------------------------------------------
# Test 2: API restart no task loss — resident dispatcher re-enqueues
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("TEST_DIRECTOR_REDIS_URL"), reason="isolated Redis required")
async def test_api_restart_outbox_reenqueues_pending_node_run_pg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.execution.scheduling import node_run_dispatch_generation
    from app.runtime.queue_pool import close_queue_pools, queue_pool
    from app.runtime.scheduler import queue_scoped_job_id
    from app.workers.dispatcher import dispatch_once
    from arq.jobs import Job
    from pg_support import (
        _alembic,
        _async_url,
        _create_database,
        _drop_database,
    )

    # One isolated dataset retains the resident's production batch limits and
    # cannot be masked by pending events left by unrelated integration cases.
    dbname = f"dramaforge_api_restart_{uuid4().hex[:8]}"
    queue_name = f"dramaforge:test-api-restart:{uuid4().hex}"
    redis_url = os.environ["TEST_DIRECTOR_REDIS_URL"]
    await _create_database(dbname)
    admin = create_async_engine(_async_url(dbname))
    runtime = create_async_engine(_async_url(dbname))
    factory = async_sessionmaker(runtime, expire_on_commit=False)
    redis = None
    job_id = None
    stream_id = None
    stream = "dramaforge:stream:node_run.enqueue"
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("ARQ_HEAVY_QUEUE_NAME", queue_name)
    monkeypatch.setattr("app.workers.dispatcher.get_session_factory", lambda: factory)
    clear_settings_cache()
    try:
        _alembic(dbname)
        redis = await queue_pool(redis_url)
        snapshot = {"shot_id": str(uuid4()), "node_key": "keyframe"}
        async with async_sessionmaker(admin, expire_on_commit=False)() as seeder:
            user, project_id, workspace_id = await _project(seeder)
            run = await _seed_graph_and_run(
                seeder, project_id=project_id, user_id=user.id, node_key="keyframe",
                node_type="keyframe", snapshot=snapshot,
            )
            run_id = run.id
            job_id = queue_scoped_job_id(
                queue_name=queue_name, node_run_id=run_id,
                dispatch_generation=node_run_dispatch_generation(run),
            )
            await seeder.commit()
        scope = dict(user_id=user.id, workspace_id=workspace_id, project_id=project_id)
        async with factory() as api_session:
            await select_access_scope(api_session, **scope)
            with monkeypatch.context() as interrupted:
                endpoint_enqueue = AsyncMock(side_effect=asyncio.CancelledError)
                interrupted.setattr(NodeRunScheduler, "_enqueue_node_run", endpoint_enqueue)
                with pytest.raises(asyncio.CancelledError):
                    await NodeRunScheduler(api_session).enqueue_node_run_only(run_id)
                endpoint_enqueue.assert_awaited_once_with(run_id)
        assert await redis.zscore(queue_name, job_id) is None

        async with factory() as observer:
            await select_access_scope(observer, **scope)
            original = (await observer.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == "node_run.enqueue",
                OutboxEvent.payload["node_run_id"].as_string() == str(run_id),
            ))).one()
            assert original.status == OutboxStatus.PENDING.value
            event_row_id, event_id = original.id, original.event_id

        await dispatch_once(worker_id="phase5-test-dispatcher")
        await dispatch_once(worker_id="phase5-test-dispatcher")

        async with factory() as observer:
            await select_access_scope(observer, **scope)
            published = await observer.get(OutboxEvent, event_row_id)
            assert published is not None and published.event_id == event_id
            assert published.status == OutboxStatus.PUBLISHED.value and published.attempt_count == 1
            summary = published.last_error_summary
            assert summary is not None and summary.startswith("stream_id=")
            stream_id = summary.removeprefix("stream_id=")
            restored = await observer.get(NodeRun, run_id)
            assert restored is not None and restored.status == "queued"
            assert restored.input_snapshot == snapshot
        messages = await redis.xrange(stream, min=stream_id, max=stream_id)
        assert [fields[b"event_id"].decode() for _, fields in messages] == [str(event_id)]
        job = await Job(job_id, redis, _queue_name=queue_name).info()
        assert job is not None and job.function == "execute_node_run" and job.args == (str(run_id),)
        assert await redis.zcard(queue_name) == 1
    finally:
        if redis is not None:
            if stream_id is not None:
                await redis.xdel(stream, stream_id)
            if job_id is not None:
                await redis.delete(queue_name, f"arq:job:{job_id}")
        await close_queue_pools()
        await runtime.dispose()
        await admin.dispose()
        await _drop_database(dbname)
        clear_settings_cache()


# ---------------------------------------------------------------------------
# Test 3: 旧任务不会读取新的 Binding — frozen dispatch wins over a later change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_old_task_never_reads_new_binding_pg(
    pg_session: AsyncSession,
    p5_plugin: ProviderPlugin,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.execution.provider_execution as provider_execution
    from app.assets.models import Episode, Scene, Shot

    _byok(monkeypatch)
    user, project_id, workspace_id = await _project(pg_session)

    project = await pg_session.get(Project, project_id)
    assert project is not None
    project.allow_external_cloud = True

    # A concrete shot (the branch queue requires a Shot).
    episode = Episode(project_id=project_id, episode_number=1, title="E")
    pg_session.add(episode)
    await pg_session.flush()
    scene = Scene(episode_id=episode.id, scene_number=1, location_name="L", time_of_day="day")
    pg_session.add(scene)
    await pg_session.flush()
    shot = Shot(
        project_id=project_id,
        scene_id=scene.id,
        shot_number=1,
        sort_order=1,
        visual_description="portrait",
        dialogue="",
        status="draft",
        duration_seconds=5,
    )
    pg_session.add(shot)
    await pg_session.flush()

    # Binding B1: the model the operator reviewed at dispatch.
    suffix = uuid4().hex[:8]
    b1_model = f"p5-img-{suffix}"
    b1_manifest = {**_FAKE_MANIFEST, "model_id": b1_model}
    b1, _conn = await _seed_binding(
        pg_session,
        project_id=project_id,
        workspace_id=workspace_id,
        user_id=user.id,
        provider_type=FAKE_PROVIDER,
        protocol_profile=FAKE_PROFILE,
        model_id=b1_model,
        media_kind="image",
        purpose="keyframe",
        manifest=b1_manifest,
        invoke_model_value=b1_model,
    )
    await pg_session.commit()

    # Dispatch while B1 is current. Order follows keys: prompt first, then keyframe.
    run_ids = await queue_branch_nodes(
        pg_session,
        project_id=project_id,
        shot_id=shot.id,
        user_id=user.id,
        node_keys=["prompt", "keyframe"],
    )
    assert len(run_ids) == 2
    prompt_run = await pg_session.get(NodeRun, run_ids[0])
    run = await pg_session.get(NodeRun, run_ids[1])
    assert prompt_run is not None and run is not None
    assert (run.input_snapshot or {})["model_binding_id"] == str(b1.id)
    # The prompt node is a zero-cost upstream that must complete before keyframe.
    runtime = WorkerRuntime(
        pg_session, check_workbench_story_sources=recheck_workbench_story_media_sources,
        before_planned_dispatch=require_node_run_dispatch,
    )
    assert await runtime.process_one(prompt_run.id)
    await pg_session.commit()

    # Later, the operator re-points the project at a DIFFERENT binding B2.
    b2_model = f"p5-img-{suffix}-v2"
    b2_manifest = {**_FAKE_MANIFEST, "model_id": b2_model}
    b2, _ = await _seed_binding(
        pg_session,
        project_id=project_id,
        workspace_id=workspace_id,
        user_id=user.id,
        provider_type=FAKE_PROVIDER,
        protocol_profile=FAKE_PROFILE,
        model_id=b2_model,
        media_kind="image",
        purpose="keyframe",
        manifest=b2_manifest,
        invoke_model_value=b2_model,
        connection=_conn,
        project_binding=False,
    )
    await select_project_media(pg_session, project_id, b2)
    await pg_session.commit()

    # Execute the OLD run. It must submit against B1 (frozen at dispatch), not B2.
    monkeypatch.setattr(
        provider_execution,
        "get_settings",
        lambda: Settings(
            app_env="test",
            database_url=database_url(),
        ),
    )
    runtime = WorkerRuntime(
        pg_session, check_workbench_story_sources=recheck_workbench_story_media_sources,
        before_planned_dispatch=require_node_run_dispatch,
    )
    ok = await runtime.process_one(run.id)
    assert ok
    await pg_session.refresh(run)
    assert run.status == "completed", (
        f"run status={run.status} error={run.error_code}:{run.error_summary}"
    )

    op = (
        await pg_session.execute(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
        )
    ).scalar_one()
    assert op.status == "succeeded"
    assert op.model_binding_id == b1.id
    assert op.actual_model == b1_model
    runtime = _RUNTIME_HOLDER.get("runtime")
    assert runtime is not None
    assert runtime.compiled_model == b1_model  # B1's invoke value, not B2's
    assert b2.id != b1.id
