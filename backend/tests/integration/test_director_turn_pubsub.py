"""Redis-backed workspace SSE delivery and reconnect replay."""

import asyncio
import os
from contextlib import suppress
from uuid import uuid4

import pytest
from app.director.stream_emitter import REPLAY_SECONDS, TurnStreamEmitter, TurnStreamScope
from app.events.sse import DIRECTOR_TURN_EVENT, RedisSseBridge, SseHub
from redis.asyncio import Redis


@pytest.mark.skipif(not os.environ.get("TEST_DIRECTOR_REDIS_URL"), reason="isolated Redis required")
async def test_turn_publish_wakes_subscribers_and_keeps_a_bounded_replay():
    scope = TurnStreamScope(uuid4(), uuid4(), uuid4(), uuid4())
    redis_url = os.environ["TEST_DIRECTOR_REDIS_URL"]
    hub = SseHub(capacity=2)
    bridge = RedisSseBridge(redis_url, hub=hub)
    listener = asyncio.create_task(bridge.run_forever())
    stream = hub.stream(workspace_id=str(scope.workspace_id))
    try:
        async with Redis.from_url(redis_url, decode_responses=True) as redis:
            emitter = TurnStreamEmitter(redis, scope)
            async with asyncio.timeout(5):
                await emitter.thinking(1)
                first = await anext(stream)
                assert first is not None and first.event == DIRECTOR_TURN_EVENT
                assert first.data["actor_id"] == str(scope.actor_id)
                assert first.data["kind"] == "thinking_step"
                await emitter.answer_delta("第一个片段")
                await emitter.answer_delta("和第二个片段")
                delta = await anext(stream)
                assert delta is not None and delta.data["kind"] == "token_delta"
                assert delta.data["text"] == "第一个片段和第二个片段"
                assert delta.data["sequence"] == first.data["sequence"] + 1
                assert hub.since(first.id) == [delta]
                assert await redis.hget(scope.answer_key, "text") == delta.data["text"]
                assert 0 < await redis.ttl(scope.answer_key) <= REPLAY_SECONDS
                await emitter.tool_call(2, "shot_get")
                reset = await anext(stream)
                result = await anext(stream)
                assert reset is not None and reset.data["kind"] == "answer_reset"
                assert result is not None and result.data["kind"] == "tool_call"
                assert hub.since(first.id) == [reset, result]
                assert await redis.hget(scope.answer_key, "text") is None
    finally:
        await stream.aclose()
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener
        await bridge.close()
