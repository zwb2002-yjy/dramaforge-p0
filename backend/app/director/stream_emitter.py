"""Publish private, bounded Director progress through the workspace SSE stream."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.contracts.agent import MAX_AGENT_ANSWER_BYTES
from app.events.sse import DIRECTOR_TURN_STREAM

logger = logging.getLogger(__name__)
ANSWER_BATCH_SECONDS = 0.2
REPLAY_SECONDS = 900
REDIS_DEADLINE_SECONDS = 0.5
# The newest operations a reconnecting browser reads back with the live snapshot.
TRACE_OPERATIONS = 4

# Record each turn's cursor and latest public answer atomically with the workspace
# event. An authorized snapshot can fill any gap outside the hub's replay window.
_APPEND = """
local data = cjson.decode(ARGV[1])
if data.kind ~= 'state_changed' then
    data.sequence = redis.call('HINCRBY', KEYS[2], 'sequence', 1)
    if data.kind == 'answer_reset' then
        redis.call('HDEL', KEYS[2], 'text')
    elseif data.kind == 'token_delta' then
        local text = redis.call('HGET', KEYS[2], 'text') or ''
        if string.len(text) + string.len(data.text) <= tonumber(ARGV[3]) then
            redis.call('HSET', KEYS[2], 'text', text .. data.text)
        end
    elseif data.kind == 'tool_call' or data.kind == 'tool_result' then
        local list = {}
        local stored = redis.call('HGET', KEYS[2], 'operations')
        if stored then list = cjson.decode(stored) end
        local row = {step = data.step, tool_name = data.tool_name, status = data.status}
        local replaced = false
        for index, item in ipairs(list) do
            if item.step == data.step then list[index] = row; replaced = true end
        end
        if not replaced then list[#list + 1] = row end
        while #list > tonumber(ARGV[4]) do table.remove(list, 1) end
        redis.call('HSET', KEYS[2], 'operations', cjson.encode(list))
    end
    redis.call('EXPIRE', KEYS[2], ARGV[2])
end
redis.call('XADD', KEYS[1], 'MAXLEN', '~', 2000, '*', 'payload', cjson.encode(data))
"""


@dataclass(frozen=True)
class TurnStreamScope:
    workspace_id: UUID
    project_id: UUID
    actor_id: UUID
    turn_id: UUID

    @property
    def answer_key(self) -> str:
        return f"dramaforge:director:answer:{self.project_id}:{self.turn_id}"

    def data(self, **fields: object) -> dict[str, object]:
        return {
            "workspace_id": str(self.workspace_id),
            "project_id": str(self.project_id),
            "actor_id": str(self.actor_id),
            "turn_id": str(self.turn_id),
            **fields,
        }


class TurnStreamEmitter:
    """Best-effort public projection. Redis errors cannot change a turn outcome."""

    def __init__(self, redis: Redis[str], scope: TurnStreamScope) -> None:
        self._redis = redis
        self._scope = scope
        self._lock = asyncio.Lock()
        self._failed = False
        self._answer_bytes = 0
        self._parts: list[str] = []
        self._batch: asyncio.Task[None] | None = None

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

    async def proposal_ready(self, proposal_ids: list[object]) -> None:
        ids = []
        for value in proposal_ids:
            try:
                ids.append(str(UUID(str(value))))
            except ValueError:
                continue
        if ids:
            await self._emit("proposal_ready", proposal_ids=ids)

    async def answer_delta(self, text: str) -> None:
        size = len(text.encode())
        if self._failed or not text or self._answer_bytes + size > MAX_AGENT_ANSWER_BYTES:
            return
        self._answer_bytes += size
        self._parts.append(text)
        if self._batch is None:
            self._batch = asyncio.create_task(self._flush_after_window())

    async def context_metrics(self, context: dict[str, object]) -> None:
        await self._emit("metrics", context=context)

    async def _flush_after_window(self) -> None:
        try:
            await asyncio.sleep(ANSWER_BATCH_SECONDS)
            await self._flush_answer()
        finally:
            self._batch = None
            if self._parts and not self._failed:
                self._batch = asyncio.create_task(self._flush_after_window())

    async def _flush_answer(self) -> None:
        async with self._lock:
            if self._parts:
                text = "".join(self._parts)
                self._parts.clear()
                await self._publish("token_delta", text=text)

    async def _wait_for_batch(self) -> None:
        while self._batch is not None:
            await self._batch

    async def _clear_answer(self) -> None:
        if self._answer_bytes:
            await self._wait_for_batch()
            self._answer_bytes = 0
            await self._emit("answer_reset")

    async def _emit(self, kind: str, **data: object) -> None:
        async with self._lock:
            await self._publish(kind, **data)

    async def _publish(self, kind: str, **data: object) -> None:
        if self._failed and kind != "state_changed":
            return
        try:
            async with asyncio.timeout(REDIS_DEADLINE_SECONDS):
                await self._redis.eval(  # type: ignore[no-untyped-call]
                    _APPEND, 2, DIRECTOR_TURN_STREAM, self._scope.answer_key,
                    json.dumps(self._scope.data(kind=kind, **data), ensure_ascii=False),
                    REPLAY_SECONDS, MAX_AGENT_ANSWER_BYTES, TRACE_OPERATIONS,
                )
        except (RedisError, TimeoutError):
            self._failed = True
            logger.warning("director_turn_stream_unavailable")

    async def notify_changed(self) -> None:
        # The caller has closed the durable turn transaction.
        await self._wait_for_batch()
        await self._emit("state_changed")


async def notify_turn_changed(scope: TurnStreamScope, settings: Settings) -> None:
    if settings.app_env == "test":
        return
    async with Redis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=1,
    ) as redis:
        await TurnStreamEmitter(redis, scope).notify_changed()
