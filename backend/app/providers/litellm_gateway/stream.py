"""Read the gateway's OpenAI chat SSE without forwarding its private fields."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.contracts.common import TextDelta

MAX_STREAM_CHARS = 1_048_576
MAX_TOOL_CALLS = 12

async def _data_frames(response: httpx.Response) -> AsyncIterator[str]:
    partial = ""
    data: list[str] = []
    total = 0
    async for chunk in response.aiter_text():
        total += len(chunk)
        if total > MAX_STREAM_CHARS:
            raise ValueError("chat stream exceeds its size bound")
        *lines, partial = (partial + chunk).split("\n")
        for line in lines:
            line = line.removesuffix("\r")
            if not line:
                if data:
                    yield "\n".join(data)
                    data.clear()
            elif line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))


def _merge_tool(calls: dict[int, dict[str, Any]], delta: Any) -> None:
    if not isinstance(delta, dict):
        raise ValueError("invalid chat tool delta")
    index = delta.get("index")
    if type(index) is not int or not 0 <= index < MAX_TOOL_CALLS:
        raise ValueError("invalid chat tool index")
    call = calls.setdefault(index, {"id": "", "type": "function", "function": {
        "name": "", "arguments": "",
    }})
    call_id = delta.get("id")
    if call_id is not None:
        if not isinstance(call_id, str) or (call["id"] and call["id"] != call_id):
            raise ValueError("invalid chat tool identity")
        call["id"] = call_id
    kind = delta.get("type")
    if kind is not None and kind != "function":
        raise ValueError("invalid chat tool type")
    function = delta.get("function")
    if function is not None:
        if not isinstance(function, dict):
            raise ValueError("invalid chat tool function")
        for field in ("name", "arguments"):
            value = function.get(field)
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("invalid chat tool function fragment")
                call["function"][field] += value


async def read_chat_stream(response: httpx.Response, on_text_delta: TextDelta) -> dict[str, Any]:
    if response.headers.get("content-type", "").split(";", 1)[0] != "text/event-stream":
        raise ValueError("chat response is not an event stream")
    parts: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    model = ""
    finish: str | None = None
    async for payload in _data_frames(response):
        if payload == "[DONE]":
            if finish is None:
                break
            return {
                "model": model,
                "usage": usage,
                "choices": [{"message": {
                    "content": "".join(parts),
                    "tool_calls": [calls[index] for index in sorted(calls)],
                }, "finish_reason": finish}],
            }
        event = json.loads(payload)
        if not isinstance(event, dict) or event.get("error"):
            raise ValueError("invalid chat stream event")
        if isinstance(event.get("model"), str):
            model = event["model"]
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("chat stream requires one choice")
        if not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise ValueError("invalid chat choice")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise ValueError("invalid chat delta")
        if finish is not None:
            # A Proxy that reports usage afterwards repeats the same choice with an
            # empty delta and no new finish reason; only that summary is allowed.
            if delta or choice.get("finish_reason") is not None:
                raise ValueError("invalid chat choice")
            continue
        tool_calls = delta.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise ValueError("invalid chat tool deltas")
            for call in tool_calls:
                _merge_tool(calls, call)
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise ValueError("invalid chat content delta")
            parts.append(content)
            if content and not calls and not delta.get("refusal"):
                await on_text_delta(content)
        reason = choice.get("finish_reason")
        if reason is not None:
            if not isinstance(reason, str) or not reason:
                raise ValueError("invalid chat finish reason")
            finish = reason
    raise ValueError("chat stream ended before its terminal frame")
