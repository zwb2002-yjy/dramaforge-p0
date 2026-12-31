"""The shared worker keeps its queue isolation and owns one shutdown boundary."""

import asyncio
from typing import cast
from unittest.mock import AsyncMock

import pytest
from app.runtime import resources
from app.workers import dispatcher, supervisor
from arq.worker import Worker


@pytest.mark.asyncio
async def test_worker_options_preserve_separate_queue_settings():
    from app.workers.default import WorkerSettings as Default
    from app.workers.director import WorkerSettings as Director
    from app.workers.encode import WorkerSettings as Encode
    from app.workers.heavy import WorkerSettings as Heavy

    workers = supervisor.create_workers()
    for worker, settings in zip(
        workers.values(), (Default, Heavy, Encode, Director), strict=True
    ):
        assert worker.loop is asyncio.get_running_loop()
        assert worker.queue_name == settings.queue_name
        assert worker.max_jobs == settings.max_jobs
        assert worker.job_timeout_s == settings.job_timeout
        assert worker.health_check_interval == supervisor.HEARTBEAT_INTERVAL_SECONDS
        assert worker.on_startup is settings.on_startup
        assert worker.cron_jobs == getattr(settings, "cron_jobs", [])
        assert worker.on_shutdown is None
    assert len({id(worker.ctx) for worker in workers.values()}) == 4


@pytest.mark.asyncio
async def test_worker_rejects_overlapping_queues(monkeypatch):
    from app.workers.default import WorkerSettings as Default
    from app.workers.heavy import WorkerSettings as Heavy

    monkeypatch.setattr(Heavy, "queue_name", Default.queue_name)
    with pytest.raises(ValueError, match="distinct names"):
        supervisor.create_workers()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["signal", "queue_exited", "queue_failed"])
async def test_supervisor_stops_every_role_before_closing_shared_resources(monkeypatch, trigger):
    from app.shared import runtime_admission

    events: list[tuple[str, str]] = []
    blocked = asyncio.Event()
    release_heavy = asyncio.Event()
    started = {role: asyncio.Event() for role in supervisor.ROLES}

    async def run(role: str) -> None:
        try:
            started[role].set()
            if role == "worker-heavy":
                await release_heavy.wait()
                if trigger == "queue_failed":
                    raise RuntimeError("synthetic heavy queue failure")
                return
            await blocked.wait()
        finally:
            events.append(("stopped", role))

    class FakeWorker:
        def __init__(self, role):
            self.role = role

        async def async_run(self):
            await run(self.role)

        async def close(self):
            assert all(("stopped", role) in events for role in supervisor.ROLES)
            events.append(("closed", self.role))

    workers = {role: cast(Worker, FakeWorker(role)) for role in supervisor.ROLES[1:]}
    monkeypatch.setattr(dispatcher, "run_forever", lambda: run("dispatcher"))
    monkeypatch.setattr(
        runtime_admission, "clear_ready", lambda role: events.append(("readiness_removed", role)),
    )

    async def close_shared():
        assert all(("closed", role) in events for role in workers)

    close_runtime = AsyncMock(side_effect=close_shared)
    monkeypatch.setattr(resources, "close_runtime_resources", close_runtime)
    stop = asyncio.Event()
    task = asyncio.create_task(supervisor.supervise(workers, stop))
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started.values())), 2)
    if trigger == "signal":
        stop.set()
    else:
        release_heavy.set()

    assert await asyncio.wait_for(task, 2) == (0 if trigger == "signal" else 1)
    assert {role for state, role in events if state == "readiness_removed"} == set(supervisor.ROLES)
    close_runtime.assert_awaited_once_with()
