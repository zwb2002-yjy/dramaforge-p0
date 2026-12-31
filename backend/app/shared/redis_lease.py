"""Cross-process expiring permits backed by a Redis sorted set.

Provider submissions and local FFmpeg encodes both need a deployment-wide
concurrency bound. A process-local semaphore cannot provide that once more than
one worker process exists. Each permit is a short-lived member; the owner
renews it while active and removes it on release, so a crashed process cannot
hold a slot forever.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from contextlib import suppress
from uuid import uuid4

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

_ACQUIRE = """
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local token = ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < limit then
    redis.call('ZADD', KEYS[1], now + ttl, token)
    redis.call('PEXPIRE', KEYS[1], ttl * 2)
    return 1
end
return 0
"""

_RENEW = """
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if score then
    redis.call('ZADD', KEYS[1], tonumber(ARGV[2]) + tonumber(ARGV[3]), ARGV[1])
    redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]) * 2)
    return 1
end
return 0
"""

_RELEASE = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""


class RedisLease:
    """An async context manager that holds one of ``limit`` shared permits."""

    def __init__(
        self,
        *,
        redis_url: str,
        key: str,
        limit: int,
        ttl_ms: int = 60_000,
        poll_interval_seconds: tuple[float, float] = (0.05, 0.15),
    ) -> None:
        if limit < 1:
            raise ValueError("lease limit must be at least one")
        if ttl_ms < 1_000:
            raise ValueError("lease ttl must be at least one second")
        self._redis_url = redis_url
        self._key = key
        self._limit = limit
        self._ttl_ms = ttl_ms
        self._poll_interval_seconds = poll_interval_seconds
        self._redis: Redis[str] | None = None
        self._token: str | None = None
        self._heartbeat: asyncio.Task[None] | None = None

    async def __aenter__(self) -> RedisLease:
        redis = Redis.from_url(
            self._redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=3,
        )
        token = uuid4().hex
        acquired = False
        try:
            while True:
                now_ms = int(time.time() * 1000)
                result = await redis.eval(  # type: ignore[no-untyped-call]
                    _ACQUIRE, 1, self._key, now_ms, self._ttl_ms, self._limit, token
                )
                if int(result) == 1:
                    acquired = True
                    break
                low, high = self._poll_interval_seconds
                await asyncio.sleep(random.uniform(low, high))
        except BaseException:
            if acquired:
                with suppress(Exception):
                    await redis.eval(_RELEASE, 1, self._key, token)  # type: ignore[no-untyped-call]
            await self._close(redis)
            raise
        self._redis = redis
        self._token = token
        self._heartbeat = asyncio.create_task(self._renew_loop())
        return self

    async def _renew_loop(self) -> None:
        redis = self._redis
        token = self._token
        if redis is None or token is None:
            return
        interval = self._ttl_ms / 3000
        while True:
            await asyncio.sleep(interval)
            try:
                renewed = await redis.eval(  # type: ignore[no-untyped-call]
                    _RENEW, 1, self._key, token, int(time.time() * 1000), self._ttl_ms
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a later renew or release still runs
                logger.warning("redis_lease_renew_failed key=%s", self._key)
                continue
            if int(renewed) != 1:
                logger.warning("redis_lease_lost key=%s", self._key)
                return

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        heartbeat = self._heartbeat
        self._heartbeat = None
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        redis = self._redis
        token = self._token
        self._redis = None
        self._token = None
        if redis is None:
            return
        try:
            if token is not None:
                await redis.eval(_RELEASE, 1, self._key, token)  # type: ignore[no-untyped-call]
        finally:
            await self._close(redis)

    @staticmethod
    async def _close(redis: Redis[str]) -> None:
        close = getattr(redis, "aclose", None)
        if close is not None:
            await close()
        else:
            await redis.close()


__all__ = ["RedisLease"]
