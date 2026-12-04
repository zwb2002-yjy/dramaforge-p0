"""Run all queues and the outbox dispatcher under a single Compose service."""

from __future__ import annotations

import asyncio
import signal
import sys
from contextlib import suppress
from pathlib import Path

ROLES = ("dispatcher", "worker-default", "worker-heavy", "worker-director")


async def run() -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    children: dict[str, asyncio.subprocess.Process] = {}
    waits: list[asyncio.Task[int]] = []
    stopping = asyncio.create_task(stop.wait())
    try:
        for role in ROLES:
            if stop.is_set():
                return 0
            if role == "dispatcher":
                args = [sys.executable, "-m", "app.workers.dispatcher"]
            else:
                module = f"app.workers.{role.removeprefix('worker-')}.WorkerSettings"
                args = [str(Path(sys.executable).with_name("arq")), module]
            child = await asyncio.create_subprocess_exec(*args)
            children[role] = child
            waits.append(asyncio.create_task(child.wait()))

        await asyncio.wait([stopping, *waits], return_when=asyncio.FIRST_COMPLETED)
        return 0 if stop.is_set() else 1
    finally:
        stopping.cancel()
        for role, child in children.items():
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    # asyncio.run unwinds the dispatcher's tasks on SIGINT.
                    child.send_signal(signal.SIGINT if role == "dispatcher" else signal.SIGTERM)
        await asyncio.gather(stopping, *waits, return_exceptions=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
