"""Bounded reading of the Proxy chat stream, including its usage summary."""

from __future__ import annotations

import httpx
import pytest
from app.providers.litellm_gateway.stream import read_chat_stream

_FRAMES = (
    'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n'
    'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
    '"id":"call-1","type":"function",'
    '"function":{"name":"film_materials_list","arguments":"{}"}}]}}]}\n\n'
    'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
    'data: {"choices":[{"index":0,"delta":{}}],'
    '"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
    "data: [DONE]\n\n"
)


def _response(body: str) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream; charset=utf-8"},
        content=body.encode(),
    )


@pytest.mark.asyncio
async def test_usage_summary_after_the_finish_frame_keeps_the_answer() -> None:
    deltas: list[str] = []

    async def on_delta(text: str) -> None:
        deltas.append(text)

    parsed = await read_chat_stream(_response(_FRAMES), on_delta)

    choice = parsed["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "film_materials_list"
    assert parsed["usage"]["total_tokens"] == 2
    assert deltas == []


@pytest.mark.asyncio
async def test_new_output_after_the_finish_frame_is_still_rejected() -> None:
    body = (
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"late"}}]}\n\n'
        "data: [DONE]\n\n"
    )

    async def on_delta(text: str) -> None:
        raise AssertionError("a late delta must never reach the caller")

    with pytest.raises(ValueError, match="invalid chat choice"):
        await read_chat_stream(_response(body), on_delta)


@pytest.mark.asyncio
async def test_stream_without_a_terminal_frame_is_rejected() -> None:
    body = 'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'

    async def on_delta(text: str) -> None:
        return None

    with pytest.raises(ValueError, match="terminal frame"):
        await read_chat_stream(_response(body), on_delta)
