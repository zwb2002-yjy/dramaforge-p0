"""Deployment-wide permit for local FFmpeg work.

The dedicated encode queue bounds jobs per process; this lease keeps the same
bound when several worker processes share one deployment. Tests keep the local
loop semaphore so they never need Redis.
"""

from __future__ import annotations

import asyncio

from app.config import Settings, get_settings
from app.shared.concurrency_gate import loop_gate
from app.shared.redis_lease import RedisLease


class _LocalEncodeGate:
    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore

    async def __aenter__(self) -> None:
        await self._semaphore.acquire()

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self._semaphore.release()


def encode_permit(settings: Settings | None = None) -> _LocalEncodeGate | RedisLease:
    cfg = settings or get_settings()
    limit = cfg.arq_encode_max_jobs
    if cfg.app_env == "test":
        return _LocalEncodeGate(loop_gate("local_encode", "deployment", limit))
    return RedisLease(
        redis_url=cfg.redis_url,
        key="dramaforge:local-encode:permit",
        limit=limit,
        ttl_ms=120_000,
    )


__all__ = ["encode_permit"]
