"""Run independent ARQ workers and the dispatcher on one event loop."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arq.worker import Worker

ROLES = ("dispatcher", "worker-default", "worker-heavy", "worker-encode", "worker-director")
HEARTBEAT_INTERVAL_SECONDS = 10

logger = logging.getLogger(__name__)


def create_workers() -> dict[str, Worker]:
    from arq.worker import create_worker

    from app.workers.default import WorkerSettings as Default
    from app.workers.director import WorkerSettings as Director
    from app.workers.encode import WorkerSettings as Encode
    from app.workers.heavy import WorkerSettings as Heavy

    workers = {
        role: create_worker(
            dict(vars(settings)),
            handle_signals=False,
            health_check_interval=HEARTBEAT_INTERVAL_SECONDS,
        )
        for role, settings in zip(
            ROLES[1:], (Default, Heavy, Encode, Director), strict=True
        )
    }
    if len({worker.queue_name for worker in workers.values()}) != len(workers):
        raise ValueError("Worker queues must have distinct names")
    return workers


async def supervise(workers: dict[str, Worker], stop: asyncio.Event) -> int:
    from app.runtime.resources import close_runtime_resources
    from app.shared.runtime_admission import clear_ready
    from app.workers.dispatcher import run_forever

    tasks = {"dispatcher": asyncio.create_task(run_forever(), name="dispatcher")}
    tasks.update({
        role: asyncio.create_task(worker.async_run(), name=role)
        for role, worker in workers.items()
    })
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait([stopping, *tasks.values()], return_when=asyncio.FIRST_COMPLETED)
    finally:
        try:
            for role in tasks:
                clear_ready(role)
        finally:
            stopping.cancel()
            for task in tasks.values():
                task.cancel()
            results = await asyncio.gather(stopping, *tasks.values(), return_exceptions=True)
            # ARQ settles in-flight jobs and closes each worker's Redis pool.
            # Jobs can use shared HTTP and enqueue pools through that cleanup.
            try:
                closures = await asyncio.gather(
                    *(worker.close() for worker in workers.values()), return_exceptions=True,
                )
            finally:
                await close_runtime_resources()

    failed = not stop.is_set()
    for role, result in zip(tasks, results[1:], strict=True):
        if isinstance(result, Exception):
            failed = True
            logger.error("%s stopped unexpectedly", role, exc_info=result)
    for role, result in zip(workers, closures, strict=True):
        if isinstance(result, Exception):
            failed = True
            logger.error("%s failed to close", role, exc_info=result)
    return int(failed)


async def run() -> int:
    from prometheus_client import start_http_server

    from app.config import get_settings

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        loop.add_signal_handler(signum, stop.set)
    metrics_server = None
    try:
        metrics_port = get_settings().worker_metrics_port
        if metrics_port:
            metrics_server, _ = start_http_server(metrics_port)
        return await supervise(create_workers(), stop)
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)
        if metrics_server is not None:
            await asyncio.to_thread(metrics_server.shutdown)
            metrics_server.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    raise SystemExit(asyncio.run(run()))
