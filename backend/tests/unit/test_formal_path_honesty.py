"""Regression: no silent fake / no local:* enqueue / outbox lease reclaim."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.events.models import OutboxEvent
from app.events.outbox import OutboxDispatcher, StreamPublisher
from app.shared.enums import OutboxStatus
from sqlalchemy.ext.asyncio import AsyncSession


def test_queue_scoped_job_id_prevents_stale_job_collision_after_stack_restart() -> None:
    from app.runtime.scheduler import queue_scoped_job_id

    node_run_id = uuid4()
    old_queue = "dramaforge:heavy:old-source"
    new_queue = "dramaforge:heavy:new-source"

    old_job_id = queue_scoped_job_id(
        queue_name=old_queue,
        node_run_id=node_run_id,
    )
    new_job_id = queue_scoped_job_id(
        queue_name=new_queue,
        node_run_id=node_run_id,
    )
    repeated_new_job_id = queue_scoped_job_id(
        queue_name=new_queue,
        node_run_id=node_run_id,
    )

    assert old_job_id != new_job_id
    assert new_job_id == repeated_new_job_id

    recovery_job_id = queue_scoped_job_id(
        queue_name=new_queue,
        node_run_id=node_run_id,
        dispatch_generation="repair-resume-1",
    )
    assert recovery_job_id != new_job_id
    assert recovery_job_id == queue_scoped_job_id(
        queue_name=new_queue,
        node_run_id=node_run_id,
        dispatch_generation="repair-resume-1",
    )


def test_formal_dispatch_uses_its_bound_source_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import clear_settings_cache
    from app.runtime.scheduler import dispatch_source_commit

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DRAMAFORGE_SOURCE_COMMIT", "source-for-runtime")
    clear_settings_cache()
    try:
        assert dispatch_source_commit() == "source-for-runtime"
    finally:
        monkeypatch.setenv("APP_ENV", "test")
        clear_settings_cache()


@pytest.mark.asyncio
async def test_enqueue_does_not_return_local_on_redis_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.runtime.scheduler import NodeRunScheduler
    from app.shared.errors import ValidationAppError

    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.commit = AsyncMock()
    sched = NodeRunScheduler(session)

    async def boom(*_a, **_k):
        raise OSError("redis down")

    monkeypatch.setattr("arq.create_pool", boom)
    with pytest.raises(ValidationAppError) as ei:
        await sched._enqueue_node_run(uuid4())
    assert "QUEUE_UNAVAILABLE" in ei.value.message or "Redis" in ei.value.message
    assert "local:" not in ei.value.message


@pytest.mark.asyncio
async def test_media_node_enqueues_on_heavy_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.config import get_settings
    from app.runtime.scheduler import NodeRunScheduler

    session = MagicMock()
    session.get = AsyncMock(
        side_effect=[
            SimpleNamespace(graph_node_id=uuid4(), input_snapshot={}, output_summary={}),
            SimpleNamespace(node_type="keyframe"),
        ]
    )
    redis = MagicMock()
    redis.enqueue_job = AsyncMock(return_value=SimpleNamespace(job_id="heavy-job"))
    redis.close = AsyncMock()

    async def create_pool(*_args, **_kwargs):
        return redis

    monkeypatch.setattr("arq.create_pool", create_pool)

    job_id = await NodeRunScheduler(session)._enqueue_node_run(uuid4())

    assert job_id == "heavy-job"
    assert redis.enqueue_job.await_args.kwargs["_queue_name"] == get_settings().arq_heavy_queue_name


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_type", "node_key"),
    [
        ("composite", "composite"),
        ("export", "final_film_assembly"),
        ("export", "edit_session_render"),
    ],
)
async def test_local_ffmpeg_nodes_enqueue_on_encode_queue(
    monkeypatch: pytest.MonkeyPatch, node_type: str, node_key: str,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.config import get_settings
    from app.runtime.scheduler import NodeRunScheduler

    session = MagicMock()
    session.get = AsyncMock(
        side_effect=[
            SimpleNamespace(graph_node_id=uuid4(), input_snapshot={}, output_summary={}),
            SimpleNamespace(node_type=node_type, node_key=node_key),
        ]
    )
    redis = MagicMock()
    redis.enqueue_job = AsyncMock(return_value=SimpleNamespace(job_id="encode-job"))
    redis.close = AsyncMock()

    async def create_pool(*_args, **_kwargs):
        return redis

    monkeypatch.setattr("arq.create_pool", create_pool)

    job_id = await NodeRunScheduler(session)._enqueue_node_run(uuid4())

    assert job_id == "encode-job"
    assert (
        redis.enqueue_job.await_args.kwargs["_queue_name"]
        == get_settings().arq_encode_queue_name
    )


@pytest.mark.asyncio
async def test_queued_node_run_page_rotates_past_the_same_prefix() -> None:
    from app.access.models import Project, User, Workspace
    from app.access.work_scopes import list_queued_node_run_page
    from app.execution.models import NodeRun
    from app.shared.base import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    t1 = datetime(2026, 1, 2, tzinfo=UTC)
    try:
        async with factory() as db:
            user = User(email="rotate@example.com", display_name="R", password_hash="x")
            db.add(user)
            await db.flush()
            workspace = Workspace(name="Rotate", owner_user_id=user.id)
            db.add(workspace)
            await db.flush()
            project = Project(
                workspace_id=workspace.id,
                name="Rotate",
                aspect_ratio="16:9",
                budget_limit=0,
                work_type="single_comic",
            )
            db.add(project)
            await db.flush()
            for index, created_at in enumerate((t0, t0, t0, t1), start=1):
                db.add(
                    NodeRun(
                        id=uuid4(),
                        project_id=project.id,
                        graph_version_id=uuid4(),
                        graph_node_id=uuid4(),
                        idempotency_key=f"rotate-{index}",
                        input_hash="a" * 64,
                        status="queued",
                        input_snapshot={},
                        created_by=user.id,
                        created_at=created_at,
                    )
                )
            await db.commit()

            first = await list_queued_node_run_page(db, limit=2)
            assert len(first) == 2
            second = await list_queued_node_run_page(
                db,
                limit=2,
                after_created_at=first[-1][2],
                after_node_run_id=first[-1][0],
            )
            assert len(second) == 2
            assert {row[0] for row in first}.isdisjoint({row[0] for row in second})
            third = await list_queued_node_run_page(
                db,
                limit=2,
                after_created_at=second[-1][2],
                after_node_run_id=second[-1][0],
            )
            assert third == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_outbox_reclaim_expired_lease() -> None:
    from app.shared.base import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db_session:
        project_id = uuid4()
        ev = OutboxEvent(
            event_id=uuid4(),
            project_id=project_id,
            topic="node.queued",
            payload={"x": 1},
            schema_version=1,
            status=OutboxStatus.LEASED.value,
            locked_by="dead-worker",
            leased_until=datetime.now(UTC) - timedelta(seconds=60),
            attempt_count=1,
            next_attempt_at=datetime.now(UTC) - timedelta(seconds=120),
        )
        db_session.add(ev)
        await db_session.flush()

        disp = OutboxDispatcher(db_session, StreamPublisher())
        n = await disp.reclaim_expired_leases()
        assert n >= 1
        await db_session.refresh(ev)
        assert ev.status == OutboxStatus.PENDING.value
        assert ev.locked_by is None

        claimed = await disp.claim_pending(worker_id="w1", limit=5)
        assert any(c.id == ev.id for c in claimed)
        assert claimed[0].status == OutboxStatus.LEASED.value
    await engine.dispose()


def test_compose_stack_does_not_force_memory_store() -> None:
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    text = (repo / "docker-compose.yml").read_text(encoding="utf-8")
    assert "DRAMA_FORCE_MEMORY_STORE" not in text


def test_identity_review_has_no_biometric_runtime_contract() -> None:
    from app.consistency.identity_policy import identity_evidence_policy_snapshot

    policy = identity_evidence_policy_snapshot()
    assert policy["automatic_identity_decision"] is False
    assert "threshold" not in policy
    assert "embedding" not in policy


@pytest.mark.asyncio
async def test_resolve_media_file_no_stub_outside_test(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import clear_settings_cache
    from app.execution.media_io import _resolve_media_file
    from app.shared.errors import ValidationAppError

    monkeypatch.setenv("APP_ENV", "development")
    clear_settings_cache()
    try:
        with pytest.raises(ValidationAppError) as ei:
            await _resolve_media_file(
                kind="keyframe",
                remote="r1",
                prompt="p",
                artifact_uri=None,
                destination=tmp_path / f"media-{uuid4().hex}",
            )
        assert "PROVIDER_MEDIA_MISSING" in ei.value.message or "STUB" in ei.value.message
    finally:
        monkeypatch.setenv("APP_ENV", "test")
        clear_settings_cache()
