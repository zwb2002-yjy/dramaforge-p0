"""Live deltas retain only the declared answer and never replay a sent request."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from app.config import Settings
from app.director.answer_stream import AnswerDeltaDecoder, public_answer
from app.providers.errors import SubmissionOutcomeUnknownError
from app.providers.litellm_gateway.client import LiteLLMGatewayClient


def test_answer_decoder_handles_single_character_chunks_and_redacts_internal_fields():
    text = '你好 "\n" 😀'
    payload = json.dumps({
        "protocol": "dramaforge_reply_v1",
        "answer": text,
        "memory_update": {"version": 1, "items": ["private memory"]},
    }, ensure_ascii=True)
    decoder = AnswerDeltaDecoder()
    assert "".join(decoder.feed(char) for char in payload) == text
    assert public_answer(payload) is None
    assert public_answer("以前保存的普通答复") == "以前保存的普通答复"


@pytest.mark.parametrize("payload", [
    '{"answer":"未校验","protocol":"dramaforge_reply_v1"}',
    '普通文本或 Markdown JSON 都只在终态兼容',
    '{"protocol":"dramaforge_reply_v1","memory_update":{"answer":"内部"}}',
    '{"protocol":"dramaforge_reply_v1","answer":"<think>内部推理</think>"}',
])
def test_unframed_private_and_nested_values_are_not_streamed(payload):
    decoder = AnswerDeltaDecoder()
    assert "".join(decoder.feed(fragment) for fragment in payload) == ""


def _event(delta: dict[str, object], reason: str | None = None) -> bytes:
    return ("data: " + json.dumps({
        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
    }, ensure_ascii=False) + "\r\n\r\n").encode()


def _client(handler) -> LiteLLMGatewayClient:
    return LiteLLMGatewayClient(
        settings=Settings(litellm_gateway_url="http://proxy.invalid:4000"),
        transport=httpx.MockTransport(handler),
    )


async def test_answer_arrives_before_upstream_terminal_frame():
    answer_seen = asyncio.Event()
    release = asyncio.Event()
    seen: list[str] = []
    first = '{"protocol":"dramaforge_reply_v1","answer":"答复'
    tail = '已完成","memory_update":{"items":["内部便签"]}}'

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _event({"reasoning_content": "private reasoning"})
            frame = _event({"content": first})
            split = frame.index("答".encode()) + 1
            yield frame[:split]
            yield frame[split:]
            await release.wait()
            yield _event({"content": tail})
            yield _event({}, "stop")
            yield b'data: {"choices":[],"usage":{"total_tokens":4}}\n\ndata: [DONE]\n\n'

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

    decoder = AnswerDeltaDecoder()

    async def receive(fragment: str) -> None:
        seen.append(decoder.feed(fragment))
        answer_seen.set()

    task = asyncio.create_task(_client(handler).chat_completion(
        model="mock", payload={"messages": []}, on_text_delta=receive,
    ))
    try:
        await asyncio.wait_for(answer_seen.wait(), 5)
        assert not task.done()
        assert seen == ["答复"]
    finally:
        release.set()
        result = await asyncio.wait_for(task, 5)
    assert "".join(seen) == "答复已完成"
    assert result.data["usage"] == {"total_tokens": 4}
    assert result.data["choices"][0]["message"]["content"] == first + tail


async def test_stream_assembles_tool_arguments_without_exposing_them_as_text():
    frames = b"".join([
        _event({"tool_calls": [{"index": 0, "id": "call-A", "type": "function",
                               "function": {"name": "inspect", "arguments": '{"x":'}}]}),
        _event({"tool_calls": [{"index": 0, "function": {"arguments": '"private"}'}}]}),
        _event({}, "tool_calls"),
        b"data: [DONE]\n\n",
    ])
    client = _client(lambda _: httpx.Response(
        200, headers={"Content-Type": "text/event-stream"}, content=frames,
    ))

    async def reject_text(fragment: str) -> None:
        pytest.fail(f"tool result leaked as text: {fragment}")

    result = await client.chat_completion(model="mock", payload={}, on_text_delta=reject_text)
    [choice] = result.data["choices"]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"] == [
        {"id": "call-A", "type": "function",
         "function": {"name": "inspect", "arguments": '{"x":"private"}'}},
    ]


async def test_incomplete_stream_is_unknown_and_is_never_reissued():
    attempts = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"},
            content=_event({"content": "received"}) + _event({}, "stop"),
        )

    seen = []

    async def receive(fragment: str) -> None:
        seen.append(fragment)

    with pytest.raises(SubmissionOutcomeUnknownError) as failure:
        await _client(handler).chat_completion(model="mock", payload={}, on_text_delta=receive)
    assert seen == ["received"]
    assert attempts == 1
    assert failure.value.details["df_proxy_failure_phase"] == "df_proxy_possible_send"
