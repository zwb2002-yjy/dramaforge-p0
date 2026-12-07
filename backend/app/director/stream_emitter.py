"""Turn-local live events with an expiring Redis replay window."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.events.sse import SseEnvelope

logger = logging.getLogger(__name__)
CAPACITY = 512
REPLAY_SECONDS = 900
POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
REDIS_DEADLINE_SECONDS = 0.5
_LIVE_EVENTS = frozenset({
    "thinking_step", "tool_call", "tool_result", "token_delta", "proposal_ready", "turn_snapshot",
    "metrics",
})
_TERMINAL = frozenset({"completed", "failed", "cancelled", "stale"})

# Use Redis time and the preceding retained ID to generate one integer cursor.
# Updating the snapshot and waking subscribers are part of the same write.
_APPEND = """
local now = redis.call('TIME')
local sequence = tonumber(now[1]) * 1000000 + tonumber(now[2])
local previous = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
if #previous > 0 then
    sequence = math.max(sequence, tonumber(string.match(previous[1][1], '^%d+')) + 1)
end
local id = string.format('%.0f', sequence)
redis.call('XADD', KEYS[1], 'MAXLEN', ARGV[4], id .. '-0', 'event', ARGV[1], 'data', ARGV[2])
if ARGV[1] == 'turn_snapshot' then
    redis.call('DEL', KEYS[2])
elseif ARGV[1] == 'token_delta' then
    if redis.call('STRLEN', KEYS[2]) + string.len(ARGV[3]) <= 128000 then
        redis.call('APPEND', KEYS[2], ARGV[3])
    end
end
redis.call('EXPIRE', KEYS[1], ARGV[5])
redis.call('EXPIRE', KEYS[2], ARGV[5])
redis.call('PUBLISH', KEYS[1], id)
return id
"""


@dataclass(frozen=True)
class TurnStreamScope:
    project_id: UUID
    turn_id: UUID

    @property
    def channel(self) -> str:
        return f"dramaforge:director:turn:{self.project_id}:{self.turn_id}"

    @property
    def answer_key(self) -> str:
        return f"{self.channel}:answer"

    def data(self, **fields: object) -> dict[str, object]:
        return {"turn_id": str(self.turn_id), **fields}


@dataclass(frozen=True)
class TurnStreamSnapshot:
    status: str
    text: str | None
    message: str | None
    proposal_ids: tuple[str, ...] = ()
    transport_status: str | None = None
    citations: tuple[dict[str, Any], ...] = ()

    @property
    def terminal(self) -> bool:
        return self.status in _TERMINAL

    def frame(
        self, scope: TurnStreamScope, *, id: str = "", live_answer: str | None = None,
    ) -> SseEnvelope:
        event = "turn_snapshot"
        if self.terminal:
            event = "turn_done" if self.status == "completed" else "turn_error"
        return SseEnvelope(id, event, scope.data(
            status=self.status, text=self.text if self.terminal else live_answer,
            message=self.message, proposal_ids=self.proposal_ids,
            transport_status=self.transport_status,
            citations=self.citations,
        ))


class TurnStreamEmitter:
    """Best-effort public projection. Redis errors cannot change a turn outcome."""

    def __init__(self, redis: Redis[str], scope: TurnStreamScope) -> None:
        self._redis = redis
        self._scope = scope
        self._failed = False
        self._has_answer = False

    async def thinking(self, step: int) -> None:
        await self._clear_answer()
        await self._emit("thinking_step", step=step, status="thinking", message="导演正在整理思路")

    async def tool_call(self, step: int, tool_name: str) -> None:
        await self._clear_answer()
        await self._emit("tool_call", step=step, tool_name=tool_name, status="running")

    async def tool_result(self, step: int, tool_name: str, *, ok: bool) -> None:
        await self._emit(
            "tool_result", step=step, tool_name=tool_name, status="completed" if ok else "failed",
        )

    async def proposal_ready(self, proposal_ids: list[Any]) -> None:
        ids = []
        for value in proposal_ids:
            try:
                ids.append(str(UUID(str(value))))
            except ValueError:
                continue
        if ids:
            await self._emit("proposal_ready", proposal_ids=ids)

    async def answer_delta(self, text: str) -> None:
        self._has_answer = True
        await self._emit("token_delta", answer_fragment=text, text=text)

    async def context_metrics(self, context: dict[str, object]) -> None:
        await self._emit("metrics", context=context)

    async def _clear_answer(self) -> None:
        if self._has_answer:
            self._has_answer = False
            await self._emit(
                "turn_snapshot", status="thinking", text=None, message=None, proposal_ids=[],
            )

    async def _emit(self, event: str, *, answer_fragment: str = "", **data: object) -> None:
        if self._failed:
            return
        try:
            async with asyncio.timeout(REDIS_DEADLINE_SECONDS):
                await self._redis.eval(  # type: ignore[no-untyped-call]
                    _APPEND, 2, self._scope.channel, self._scope.answer_key, event,
                    json.dumps(self._scope.data(**data), ensure_ascii=False),
                    answer_fragment, CAPACITY, REPLAY_SECONDS,
                )
        except (RedisError, TimeoutError):
            self._failed = True
            logger.warning("director_turn_stream_unavailable")

    async def notify_changed(self) -> None:
        # Call only after the durable turn transaction has committed.
        try:
            async with asyncio.timeout(REDIS_DEADLINE_SECONDS):
                await self._redis.publish(self._scope.channel, "state")
        except (RedisError, TimeoutError):
            pass


@dataclass(frozen=True)
class _ReplayWindow:
    first: int | None
    last: int | None
    events: list[SseEnvelope]
    answer: str | None

    def contains(self, cursor: int | None) -> bool:
        return (
            cursor is not None and self.first is not None and self.last is not None
            and self.first <= cursor <= self.last
        )


def _numeric_id(value: str) -> int:
    return int(value.partition("-")[0])


async def _read_window(
    redis: Redis[str], scope: TurnStreamScope, cursor: int | None,
) -> _ReplayWindow:
    async with asyncio.timeout(REDIS_DEADLINE_SECONDS), redis.pipeline(transaction=True) as pipe:
        pipe.xrange(scope.channel, count=1)
        pipe.xrevrange(scope.channel, count=1)
        pipe.get(scope.answer_key)
        if cursor is not None:
            pipe.xrange(scope.channel, min=f"({cursor}-0", count=CAPACITY)
        first, last, answer, *events = await pipe.execute()
    return _ReplayWindow(
        _numeric_id(first[0][0]) if first else None,
        _numeric_id(last[0][0]) if last else None,
        [
            SseEnvelope(str(_numeric_id(id)), fields["event"], json.loads(fields["data"]))
            for id, fields in (events[0] if events else [])
            if fields["event"] in _LIVE_EVENTS
        ],
        answer,
    )


async def stream_turn(
    redis: Redis[str], scope: TurnStreamScope, *,
    initial: TurnStreamSnapshot, read_snapshot: Callable[[], Awaitable[TurnStreamSnapshot]],
    cursor: int | None = None,
) -> AsyncGenerator[SseEnvelope | None, None]:
    """Subscribe before replay. The database remains authoritative on every terminal path."""
    if initial.terminal:
        yield initial.frame(scope)
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + HEARTBEAT_SECONDS
    next_read = loop.time()
    first = True
    state = initial
    async with redis.pubsub() as events:
        connected = False
        while True:
            try:
                if not connected:
                    async with asyncio.timeout(REDIS_DEADLINE_SECONDS):
                        await events.subscribe(scope.channel)
                    connected = True
                window = await _read_window(redis, scope, cursor if first else (cursor or 0))
            except (RedisError, TimeoutError):
                connected = False
                window = _ReplayWindow(None, None, [], None)

            if (cursor is None and first) or (cursor is not None and not window.contains(cursor)):
                if first or cursor is not None or window.last is not None:
                    yield state.frame(
                        scope, id=str(window.last) if window.last is not None else "",
                        live_answer=window.answer,
                    )
                cursor = window.last
            elif window.events:
                for envelope in window.events:
                    yield envelope
                    cursor = int(envelope.id)
            first = False

            now = loop.time()
            if now >= next_read:
                state = await read_snapshot()
                if state.terminal:
                    yield state.frame(scope, id=str(cursor + 1) if cursor is not None else "")
                    return
                next_read = now + POLL_SECONDS
            if now >= deadline:
                yield None
                deadline = now + HEARTBEAT_SECONDS

            if not connected:
                await asyncio.sleep(POLL_SECONDS)
                continue
            try:
                message = await events.get_message(
                    ignore_subscribe_messages=True,
                    timeout=max(0.0, min(next_read, deadline) - loop.time()),
                )
                if message and message["data"] == "state":
                    next_read = loop.time()
            except RedisError:
                connected = False
                await asyncio.sleep(POLL_SECONDS)
