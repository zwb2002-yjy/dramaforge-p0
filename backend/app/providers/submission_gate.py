"""Deployment-wide paid-create gate shared by every BYOK media adapter.

Worker slots bound how many media jobs run, not how many Provider ``create``
requests are in flight for one connection. The gate is keyed by the stable
connection identity when available, so two connections sharing a host do not
block each other and a connection revision change does not reset its count.
Production uses a Redis lease shared across worker processes; unit tests and
local-only runs keep the per-loop semaphore behavior.
"""

from __future__ import annotations

import asyncio
from weakref import WeakKeyDictionary

from app.config import Settings
from app.shared.concurrency_gate import loop_gate
from app.shared.redis_lease import RedisLease


class _LocalGate:
    """Async context manager facade over the process-local loop gate."""

    def __init__(self, semaphore: asyncio.Semaphore) -> None:
        self._semaphore = semaphore

    async def __aenter__(self) -> None:
        await self._semaphore.acquire()

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self._semaphore.release()


SubmissionGate = _LocalGate | RedisLease

_LOCAL_GATES: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, str, int], _LocalGate]
] = WeakKeyDictionary()


def _local_gate(provider: str, key: str, limit: int) -> _LocalGate:
    loop = asyncio.get_running_loop()
    gates = _LOCAL_GATES.setdefault(loop, {})
    gate_key = (provider, key, limit)
    gate = gates.get(gate_key)
    if gate is None:
        gate = _LocalGate(loop_gate(provider, key, limit))
        gates[gate_key] = gate
    return gate


def submission_gate(
    provider: str,
    host: str,
    limit: int,
    *,
    connection_id: object | None = None,
    settings: Settings | None = None,
) -> SubmissionGate:
    """Return a gate for one stable connection, or provider+host without one."""
    key = f"connection:{connection_id}" if connection_id else host
    if settings is None or settings.app_env == "test":
        return _local_gate(provider, key, limit)
    return RedisLease(
        redis_url=settings.redis_url,
        key=f"dramaforge:provider:submit:{provider}:{key}",
        limit=limit,
        ttl_ms=60_000,
    )


__all__ = ["SubmissionGate", "submission_gate"]
