"""One paid-create gate implementation for every BYOK media adapter."""

from __future__ import annotations

import asyncio
import time

import pytest
from app.providers.submission_gate import submission_gate
from app.shared.redis_lease import RedisLease


async def test_gate_is_shared_per_provider_host_and_limit() -> None:
    assert submission_gate("minimax", "https://api.example", 1) is submission_gate(
        "minimax", "https://api.example", 1
    )
    assert submission_gate("minimax", "https://api.example", 1) is not submission_gate(
        "minimax", "https://other.example", 1
    )
    assert submission_gate("minimax", "https://api.example", 1) is not submission_gate(
        "volcengine", "https://api.example", 1
    )


async def test_gate_serializes_paid_creates() -> None:
    gate = submission_gate("gate-test", "https://gate.example", 1)
    order: list[str] = []

    async def worker(index: int) -> None:
        async with gate:
            order.append(f"enter{index}")
            await asyncio.sleep(0.01)
            order.append(f"exit{index}")

    await asyncio.gather(worker(1), worker(2))

    assert order in (
        ["enter1", "exit1", "enter2", "exit2"],
        ["enter2", "exit2", "enter1", "exit1"],
    )


class _FakeSortedSetRedis:
    def __init__(self) -> None:
        self.permits: dict[str, float] = {}

    async def eval(self, script: str, _numkeys: int, key: str, *args: object) -> int:
        if "ZCARD" in script:
            now_ms, ttl_ms, limit, token = (
                int(args[0]), int(args[1]), int(args[2]), str(args[3])
            )
            self.permits = {
                member: score for member, score in self.permits.items() if score > now_ms
            }
            if len(self.permits) >= limit:
                return 0
            self.permits[token] = now_ms + ttl_ms
            return 1
        if "ZSCORE" in script:
            token, now_ms, ttl_ms = str(args[0]), int(args[1]), int(args[2])
            if token not in self.permits:
                return 0
            self.permits[token] = now_ms + ttl_ms
            return 1
        self.permits.pop(str(args[0]), None)
        return 1

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_redis_lease_bounds_two_independent_holders(monkeypatch) -> None:
    import app.shared.redis_lease as lease_module

    fake = _FakeSortedSetRedis()
    monkeypatch.setattr(lease_module.Redis, "from_url", lambda *_a, **_k: fake)
    first = RedisLease(
        redis_url="redis://unused", key="permit", limit=1, poll_interval_seconds=(0.005, 0.01)
    )
    second = RedisLease(
        redis_url="redis://unused", key="permit", limit=1, poll_interval_seconds=(0.005, 0.01)
    )
    order: list[str] = []

    async def worker(lease: RedisLease, name: str) -> None:
        async with lease:
            order.append(f"enter{name}")
            await asyncio.sleep(0.03)
            order.append(f"exit{name}")

    await asyncio.gather(worker(first, "1"), worker(second, "2"))
    assert order in (
        ["enter1", "exit1", "enter2", "exit2"],
        ["enter2", "exit2", "enter1", "exit1"],
    )
    assert fake.permits == {}


@pytest.mark.asyncio
async def test_redis_lease_reclaims_expired_member(monkeypatch) -> None:
    import app.shared.redis_lease as lease_module

    fake = _FakeSortedSetRedis()
    fake.permits["crashed-worker"] = int(time.time() * 1000) - 1
    monkeypatch.setattr(lease_module.Redis, "from_url", lambda *_a, **_k: fake)
    lease = RedisLease(
        redis_url="redis://unused", key="permit", limit=1, poll_interval_seconds=(0.001, 0.002)
    )
    async with lease:
        assert "crashed-worker" not in fake.permits
        assert len(fake.permits) == 1


def test_production_gate_is_connection_scoped_redis_lease() -> None:
    from app.config import Settings

    settings = Settings(
        app_env="development",
        session_secret="test-session-secret-32chars-min",
        byok_fernet_key="test-byok-fernet-key-replace==",
        redis_url="redis://redis.internal:6379/0",
    )
    gate = submission_gate(
        "minimax", "https://api.example", 2,
        connection_id="connection-a", settings=settings,
    )
    assert isinstance(gate, RedisLease)
    assert gate._key == "dramaforge:provider:submit:minimax:connection:connection-a"
    assert gate._limit == 2
