"""Allow one additional TCP dial before a Heavy Redis connection exists."""

from __future__ import annotations

from asyncio import StreamReader, StreamWriter
from collections.abc import Awaitable, Callable

from arq.connections import ArqRedis
from redis.asyncio.connection import Connection, ConnectionPool


class HeavyRedisConnection(Connection):
    _reader: StreamReader | None
    _writer: StreamWriter | None

    async def _connect(self) -> None:
        # The pinned redis-py transport hook is not declared by types-redis.
        open_tcp: Callable[[], Awaitable[None]] = super()._connect  # type: ignore[misc]
        had_stream = self._reader is not None or self._writer is not None
        try:
            await open_tcp()
        except TimeoutError:
            if had_stream or self._reader is not None or self._writer is not None:
                raise
            # Plain TCP _connect only opens the transport. The inherited
            # connect() still performs the Redis handshake once, after this returns.
            await open_tcp()


async def use_heavy_job_pool(redis: ArqRedis) -> None:
    """Replace the startup TCP pool before Arq starts polling for jobs."""
    startup_pool = redis.connection_pool
    if type(startup_pool) is not ConnectionPool or startup_pool.connection_class is not Connection:
        return

    job_pool = ConnectionPool(
        connection_class=HeavyRedisConnection,
        max_connections=startup_pool.max_connections,
        **startup_pool.connection_kwargs,
    )
    # Arq has finished its initial PING/INFO and has no concurrent job yet.
    # Retire its idle connections so later reconnects use the same dial rule.
    await startup_pool.disconnect()
    redis.connection_pool = job_pool
