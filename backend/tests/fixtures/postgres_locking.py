"""PostgreSQL lock wait assertions shared by integration tests."""

from __future__ import annotations

import asyncio

from sqlalchemy import text


async def _assert_pg_wait(agent, *, waiter, waiting_pid, holder_pid):
    async with agent.factory() as observer, asyncio.timeout(10):
        while not waiter.done():
            blockers = await observer.scalar(
                text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid}
            )
            if holder_pid in blockers:
                return
            await asyncio.sleep(0.01)
    if waiter.done():
        await waiter
    raise AssertionError("The two application-role transactions must actually wait on PostgreSQL")
