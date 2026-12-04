"""Redis publish, replay and snapshot behavior on the isolated integration service."""

import asyncio
import os
from uuid import uuid4

import pytest
from app.director import stream_emitter
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope
from redis.asyncio import Redis


@pytest.mark.skipif(not os.environ.get("TEST_DIRECTOR_REDIS_URL"), reason="isolated Redis required")
async def test_turn_publish_wakes_subscribers_and_keeps_a_bounded_replay(monkeypatch):
    monkeypatch.setattr(stream_emitter, "CAPACITY", 2)
    scope = TurnStreamScope(uuid4(), uuid4())
    redis_url = os.environ["TEST_DIRECTOR_REDIS_URL"]
    async with Redis.from_url(redis_url, decode_responses=True) as redis:
        emitter = TurnStreamEmitter(redis, scope)
        try:
            async with redis.pubsub() as subscription:
                await subscription.subscribe(scope.channel)
                await emitter.thinking(1)
                async with asyncio.timeout(5):
                    while not (event := await subscription.get_message(
                        ignore_subscribe_messages=True, timeout=0.5,
                    )):
                        pass
                first = int(event["data"])
                await emitter.answer_delta("第一个片段")
                await emitter.answer_delta("和第二个片段")

            replay = await stream_emitter._read_window(redis, scope, first)
            assert not replay.contains(first)
            ids = [int(event.id) for event in replay.events]
            assert first < ids[0] < ids[1] < 2**53
            assert [event.event for event in replay.events] == ["token_delta", "token_delta"]
            assert replay.answer == "第一个片段和第二个片段"
            assert 0 < await redis.ttl(scope.channel) <= stream_emitter.REPLAY_SECONDS
            await emitter.tool_call(2, "inspect_shot")
            assert (await stream_emitter._read_window(redis, scope, ids[-1])).answer is None
        finally:
            await redis.delete(scope.channel, scope.answer_key)
