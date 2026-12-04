"""Independent ARQ queues retain progress and retry semantics on one event loop."""

import asyncio
import os
from threading import Event
from uuid import uuid4

import pytest
from app.shared import runtime_admission
from app.workers import dispatcher, supervisor
from arq.connections import RedisSettings, create_pool
from arq.worker import Worker, func


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("TEST_DIRECTOR_REDIS_URL"), reason="isolated Redis required")
async def test_offloaded_heavy_job_preserves_other_queue_progress_and_retries_on_shutdown(
    monkeypatch,
):
    token = uuid4().hex
    redis_settings = RedisSettings.from_dsn(os.environ["TEST_DIRECTOR_REDIS_URL"])
    heavy_running = asyncio.Event()
    heavy_release = Event()
    dispatcher_progress = asyncio.Event()
    stop = asyncio.Event()

    async def heavy_job(ctx):
        heavy_running.set()
        await asyncio.to_thread(heavy_release.wait)

    async def light_job(ctx):
        assert ctx["redis"].default_queue_name != workers["worker-heavy"].queue_name
        return ctx["redis"].default_queue_name

    async def dispatch():
        dispatcher_progress.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(dispatcher, "run_forever", dispatch)
    monkeypatch.setattr(runtime_admission, "clear_ready", lambda role: None)
    heavy = func(heavy_job, name="heavy_job")
    light = func(light_job, name="light_job")
    workers = {
        role: Worker(
            functions=[heavy if role == "worker-heavy" else light],
            queue_name=f"test:{token}:{role}",
            redis_settings=redis_settings,
            handle_signals=False,
            health_check_interval=supervisor.HEARTBEAT_INTERVAL_SECONDS,
            max_jobs=1,
        )
        for role in supervisor.ROLES[1:]
    }

    producer = await create_pool(redis_settings)
    runtime = asyncio.create_task(supervisor.supervise(workers, stop))
    try:
        heavy_queue = workers["worker-heavy"].queue_name
        heavy = await producer.enqueue_job(
            "heavy_job", _queue_name=heavy_queue, _job_id=f"{token}:heavy",
        )
        assert heavy is not None
        await asyncio.wait_for(heavy_running.wait(), 15)
        await asyncio.wait_for(dispatcher_progress.wait(), 15)

        for role in ("worker-default", "worker-director"):
            queue = workers[role].queue_name
            light = await producer.enqueue_job(
                "light_job", _queue_name=queue, _job_id=f"{token}:{role}",
            )
            assert light is not None and await light.result(timeout=15) == queue

        assert not heavy_release.is_set()
        stop.set()
        assert await asyncio.wait_for(runtime, 15) == 0
        assert await producer.zscore(heavy_queue, heavy.job_id) is not None
        for worker in workers.values():
            assert not await producer.exists(worker.health_check_key)
    finally:
        heavy_release.set()
        stop.set()
        await asyncio.gather(runtime, return_exceptions=True)
        keys = [key async for key in producer.scan_iter(match=f"*{token}*")]
        if keys:
            await producer.delete(*keys)
        await producer.aclose()
