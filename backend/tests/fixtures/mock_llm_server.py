"""Synthetic HTTP fault server for the locked Proxy quality gate. No Provider IO."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from typing import Any
from uuid import UUID

# Compose runs this file directly; Proxy tests import it as a package module.
if __package__:
    from . import institution_narration as narration
else:
    import institution_narration as narration

EVENTS: list[dict[str, Any]] = []
FILM_EVENTS: list[dict[str, Any]] = []
NARRATION_EVENTS: list[dict[str, Any]] = []
NARRATION_TEXT_EVENTS: list[dict[str, Any]] = []
LOCK = Lock()
TOOL_NAME = "inspect_shot"
TOOL_ARGUMENTS = {
    "shot_id": "shot-fixture-1",
    "language": "中文",
    "options": {"detail": "summary"},
}
FILM_MODEL = "institution-film-fixture"
FIRST_USE_IDEA = "为本地家庭做一部元宵灯会宣传片。"
FIRST_USE_REPLY = "可以从一家人沿河看灯的场景开始，先讨论适合家庭观众的叙事重点。"
FILM_STILL = "N13 许可蓝色静图"
FILM_MATERIALS = "film_materials_list"
FILM_PROPOSE = "project_delivery_plan_propose"
FILM_MATERIALS_CALL = "institution-film-materials"
FILM_SHAPES = {
    "宣传片": ("N13 机构宣传片", 1),
    "单集": ("N13 机构单集漫剧", 1),
    "两集": ("N13 机构连续漫剧", 2),
}
CONTEXT_TOKENIZER = {"tokenizer_class": "synthetic-vllm", "chat_template": "quality-only-template"}


def json_hash(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def protocol_summary(body: dict[str, Any]) -> dict[str, Any]:
    """Record only protocol identifiers and hashes, never text, headers or credentials."""
    messages = []
    for message in body.get("messages", []):
        item = {"role": message.get("role")}
        if message.get("content") is not None:
            item["content_hash"] = json_hash(message["content"])
        if message.get("tool_call_id") is not None:
            item["tool_call_id"] = message["tool_call_id"]
        if message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments", ""))
                    arguments_hash = json_hash(arguments)
                except (ValueError, TypeError):
                    arguments_hash = "invalid_json"
                calls.append({
                    "id": call.get("id"), "type": call.get("type"),
                    "name": function.get("name"), "arguments_hash": arguments_hash,
                })
            item["tool_calls"] = calls
        messages.append(item)
    choice = body.get("tool_choice")
    return {
        "messages": messages,
        "tools": [{
            "type": tool.get("type"),
            "name": (tool.get("function") or {}).get("name"),
            "parameters_hash": json_hash((tool.get("function") or {}).get("parameters")),
        } for tool in body.get("tools", [])],
        "tool_choice": choice if isinstance(choice, str) else None,
        "parallel_tool_calls": body.get("parallel_tool_calls"),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: object) -> None:
        pass

    def respond(self, status: int, value: object) -> None:
        if (
            status == 200 and getattr(self, "stream_chat", False)
            and isinstance(value, dict) and value.get("choices")
        ):
            self.respond_chat_stream(value)
            return
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def respond_chat_stream(self, completion: dict[str, Any]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        choice = completion["choices"][0]
        message = choice["message"]
        identity = {
            "id": completion["id"], "created": completion["created"],
            "model": completion["model"], "object": "chat.completion.chunk",
        }

        def write(value: str) -> None:
            packet = f"data: {value}\n\n".encode()
            self.wfile.write(f"{len(packet):X}\r\n".encode() + packet + b"\r\n")
            self.wfile.flush()

        def delta(value: object, *, reason: str | None = None) -> None:
            write(json.dumps({**identity, "choices": [{
                "index": 0, "delta": value, "finish_reason": reason,
            }]}))

        with suppress(BrokenPipeError, ConnectionResetError):
            delta({"role": "assistant"})
            if message.get("content"):
                content = json.dumps({
                    "protocol": "dramaforge_reply_v1", "answer": message["content"],
                }, ensure_ascii=False)
                for offset in range(0, len(content), 12):
                    delta({"content": content[offset:offset + 12]})
            for index, call in enumerate(message.get("tool_calls") or []):
                delta({"tool_calls": [{"index": index, **call}]})
            delta({}, reason=choice["finish_reason"])
            write(json.dumps({**identity, "choices": [], "usage": completion["usage"]}))
            write("[DONE]")
            self.wfile.write(b"0\r\n\r\n")

    def do_GET(self) -> None:
        if self.path.startswith("/n13-narration/"):
            self.narration_get()
            return
        if self.path.startswith("/context-budget/"):
            parts = self.path.split("/")
            if self.path.endswith("/version"):
                self.respond(200, {"version": "0.24.0"})
            elif self.path.endswith("/tokenizer_info"):
                self.respond(200, CONTEXT_TOKENIZER)
            elif self.path.endswith("/v1/models"):
                self.respond(200, {"data": [{"id": parts[2], "max_model_len": 16384}]})
            else:
                self.respond(404, {"error": "unknown synthetic context route"})
            return
        with LOCK:
            snapshots = {"/events": list(EVENTS), "/film-events": list(FILM_EVENTS)}
        self.respond(200, snapshots.get(self.path, {"ok": True}))

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if self.path.startswith("/n13-narration/"):
            self.narration_speech(body)
            return
        if self.path == "/embedding/v1/embeddings":
            inputs = body.get("input")
            if not isinstance(inputs, list) or not all(isinstance(value, str) for value in inputs):
                self.respond(422, {"error": "expected synthetic embedding inputs"})
                return
            self.respond(200, {
                "object": "list",
                "model": body.get("model"),
                "data": [
                    {"object": "embedding", "index": idx, "embedding": [1.0, float(len(item)), 0.0]}
                    for idx, item in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            })
            return
        self.stream_chat = body.get("stream") is True
        if self.path.startswith("/context-budget/"):
            # This response is a deterministic protocol fixture, not tokenizer evidence.
            is_render = self.path.endswith("/chat/completions/render")
            fields = (
                "model", "messages", "tools", "tool_choice", "parallel_tool_calls",
                "response_format", "max_tokens", "temperature",
            )
            with LOCK:
                EVENTS.append({
                    "model": body.get("model"), "path": self.path,
                    "kind": "context_render" if is_render else "generation",
                    "input_hash": json_hash({key: body[key] for key in fields if key in body}),
                    "input_summary": {
                        "fields": {
                            key: {"type": type(body[key]).__name__, "hash": json_hash(body[key])}
                            for key in fields if key in body
                        },
                        "message_shapes": [
                            {
                                "keys": sorted(message),
                                "content_type": type(message.get("content")).__name__,
                            }
                            for message in body.get("messages", [])
                        ],
                        "protocol": protocol_summary(body),
                    },
                })
            if is_render:
                self.respond(200, {
                    "model": body["model"], "token_ids": list(range(100)), "features": None,
                    "sampling_params": {"max_tokens": body["max_tokens"]},
                })
            else:
                self.respond(200, {
                    "id": "chatcmpl-context-fixture", "object": "chat.completion",
                    "created": 0, "model": body["model"],
                    "choices": [{
                        "index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "{}"},
                    }],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 2, "total_tokens": 102},
                })
            return
        if self.path.startswith("/n13-film/"):
            self.film_completion(body)
            return
        if self.path.startswith("/n13-narration-text/"):
            self.narration_completion(body)
            return
        event = {"model": body.get("model"), "path": self.path, "port": self.server.server_port}
        if "/tools/" in self.path or "/vision/" in self.path:
            event["protocol"] = protocol_summary(body)
        with LOCK:
            EVENTS.append(event)
        if "/tools/" in self.path:
            self.tool_completion(body)
        elif "/rate-limit/" in self.path:
            self.respond(429, {"error": {"message": "synthetic rate limit"}})
        elif "/unavailable/" in self.path:
            self.respond(503, {"error": {"message": "synthetic unavailable"}})
        elif "/disconnect/" in self.path:
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            self.close_connection = True
        elif "/redirect/" in self.path:
            self.send_response(307)
            self.send_header(
                "Location", "http://litellm-mock-quality:9000/redirected/v1/chat/completions"
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            if "/timeout/" in self.path:
                time.sleep(3)
            self.respond(
                200,
                {
                    "id": "synthetic-completion",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "synthetic response"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )

    def tool_completion(self, body: dict[str, Any]) -> None:
        """Stateless two-turn exchange whose final answer requires the exact tool pair."""
        call_id = "call-" + str(body.get("model"))
        messages = body.get("messages", [])
        has_result = any(message.get("role") == "tool" for message in messages)
        if has_result:
            try:
                assistant, tool = messages[-2:]
                call = assistant["tool_calls"][0]
                valid = (
                    assistant["role"] == "assistant" and tool["role"] == "tool"
                    and len(assistant["tool_calls"]) == 1
                    and call["id"] == tool["tool_call_id"] == call_id
                    and call["type"] == "function"
                    and call["function"]["name"] == TOOL_NAME
                    and json.loads(call["function"]["arguments"]) == TOOL_ARGUMENTS
                    and json.loads(tool["content"]) == {
                        "ok": True, "data": {"version": 3, "title": "古桥"},
                    }
                )
            except (KeyError, ValueError, TypeError, IndexError):
                valid = False
            if not valid:
                self.respond(400, {"error": {"message": "synthetic tool pair mismatch"}})
                return
            message = {"role": "assistant", "content": "synthetic tools completed"}
            reason = "stop"
            usage = {"prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24}
        else:
            message = {
                "role": "assistant", "content": None,
                "tool_calls": [{
                    "id": call_id, "type": "function",
                    "function": {
                        "name": TOOL_NAME,
                        "arguments": json.dumps(TOOL_ARGUMENTS, ensure_ascii=False),
                    },
                }],
            }
            reason = "tool_calls"
            usage = {"prompt_tokens": 13, "completion_tokens": 3, "total_tokens": 16}
        self.respond(200, {
            "id": "synthetic-tools-final" if has_result else "synthetic-tools-call",
            "object": "chat.completion", "created": 1, "model": body.get("model"),
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": usage,
        })

    def first_use_completion(self) -> None:
        with LOCK:
            FILM_EVENTS.append({
                "kind": "text", "phase": "first-use-discussion", "path": self.path,
                "model": FILM_MODEL, "episode_count": None,
            })
        self.respond(200, {
            "id": "synthetic-first-use-discussion", "object": "chat.completion", "created": 1,
            "model": FILM_MODEL, "choices": [{
                "index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": FIRST_USE_REPLY},
            }], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    def narration_identity(self) -> dict[str, str] | None:
        run_id = os.environ.get("INSTITUTION_QUALITY_RUN_ID", "")
        if (
            os.environ.get("INSTITUTION_QUALITY_FIXTURE") != "1"
            or not re.fullmatch(r"df-quality-[a-z0-9-]+-institution-[1-9][0-9]*", run_id)
        ):
            return None
        return {
            "run_id": run_id, "kind": "synthetic-institution-speech",
            "model": narration.SPEECH_FIXTURE_MODEL,
        }

    def narration_get(self) -> None:
        identity = self.narration_identity()
        if identity is None:
            self.respond(404, {"error": "synthetic quality fixture not enabled"})
        elif self.path == "/n13-narration/fixture-identity":
            self.respond(200, identity)
        elif self.path == "/n13-narration/v1/models":
            if self.headers.get("Authorization") != f"Bearer {narration.SPEECH_FIXTURE_KEY}":
                self.respond(401, {"error": "synthetic voice probe credential required"})
            else:
                self.respond(200, {"data": [{"id": narration.SPEECH_FIXTURE_MODEL}]})
        elif self.path == "/n13-narration/events":
            with LOCK:
                snapshot = {"speech": list(NARRATION_EVENTS), "text": list(NARRATION_TEXT_EVENTS)}
            self.respond(200, snapshot)
        else:
            self.respond(404, {"error": "unknown fixture route"})

    def narration_speech(self, body: dict[str, Any]) -> None:
        identity = self.narration_identity()
        if identity is None or self.path != "/n13-narration/v1/audio/speech":
            self.respond(404, {"error": "unknown fixture route"})
            return
        if self.headers.get("Authorization") != f"Bearer {narration.SPEECH_FIXTURE_KEY}":
            self.respond(401, {"error": "synthetic voice credential required"})
            return
        text = body.get("input")
        try:
            if (
                not isinstance(text, str)
                or body.get("model") != narration.SPEECH_FIXTURE_MODEL
                or body.get("voice") != narration.SPEECH_FIXTURE_VOICE
                or body.get("response_format") != "wav"
                or body.get("speed") != 1.0
            ):
                raise ValueError("Unexpected approved speech request")
            segment, data = narration.speech_wav(text)
        except ValueError:
            with LOCK:
                NARRATION_EVENTS.append({"kind": "rejected_voice"})
            self.respond(422, {"error": "unexpected synthetic narration"})
            return
        with LOCK:
            NARRATION_EVENTS.append({
                "kind": "voice", "segment_key": segment, "model": narration.SPEECH_FIXTURE_MODEL,
                "voice": narration.SPEECH_FIXTURE_VOICE, "path": self.path, "speed": body["speed"],
                "input_hash": hashlib.sha256(text.encode()).hexdigest(),
                "wav_hash": hashlib.sha256(data).hexdigest(),
            })
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)

    def narration_completion(self, body: dict[str, Any]) -> None:
        phase = "invalid"
        material_call, voice_call = "narration-materials", "narration-voice"
        try:
            if (
                self.narration_identity() is None
                or self.path != "/n13-narration-text/v1/chat/completions"
                or body.get("model") != narration.DIRECTOR_FIXTURE_MODEL
            ):
                raise ValueError("Unexpected synthetic Director request")
            messages = body["messages"]
            latest_user = next(
                msg["content"] for msg in reversed(messages) if msg["role"] == "user"
            )
            if "古城灯会合成旁白" not in latest_user:
                raise ValueError("Unexpected user journey")
            tools = {tool["function"]["name"] for tool in body["tools"]}
            if not {FILM_MATERIALS, FILM_PROPOSE, "voice_capabilities"}.issubset(tools):
                raise ValueError("The actual Director tools are required")
            last = messages[-1]
            if last["role"] == "user":
                phase = "materials"
                tool, call_id, arguments = FILM_MATERIALS, material_call, {}
            elif last.get("tool_call_id") == material_call:
                phase = "voice_binding"
                tool, call_id, arguments = "voice_capabilities", voice_call, {}
            elif last.get("tool_call_id") == voice_call:
                voice = json.loads(last["content"])
                [material] = [
                    json.loads(msg["content"]) for msg in messages
                    if msg.get("tool_call_id") == material_call
                ]
                if (
                    not voice["ok"] or not material["ok"]
                    or voice["data"]["status"] != "configured"
                    or voice["data"]["model_id"] != narration.SPEECH_FIXTURE_MODEL
                    or voice["data"]["default_voice"] != narration.SPEECH_FIXTURE_VOICE
                    or not voice["data"]["destination_revision_id"]
                ):
                    raise ValueError("Actual licensed still and local voice reads required")
                by_key = {}
                for segment in narration.SEGMENTS:
                    [source] = [
                        item["source"] for item in material["data"]["items"]
                        if item["media_kind"] == "image" and item["name"] == segment.source_title
                    ]
                    if source["kind"] != "asset_version":
                        raise ValueError("Expected a fixed eligible project asset")
                    for field in ("asset_id", "asset_version_id", "asset_version_reference_id"):
                        UUID(source[field])
                    by_key[segment.key] = source
                if len({source["asset_id"] for source in by_key.values()}) != len(
                    narration.SEGMENTS
                ):
                    raise ValueError("The two sources must be independently adopted")
                arguments = narration.complete_narration_proposal(
                    by_key, binding_id=str(UUID(voice["data"]["binding_id"])),
                    voice_id=voice["data"]["default_voice"],
                )
                phase, tool, call_id = "propose", FILM_PROPOSE, "narration-plan"
            else:
                raise ValueError("Unrecognized narration tool receipt")
        except (KeyError, TypeError, ValueError, StopIteration):
            result = 422, {"error": {"message": "synthetic narration journey mismatch"}}
        else:
            result = 200, {
                "id": f"synthetic-narration-{phase}", "object": "chat.completion", "created": 1,
                "model": narration.DIRECTOR_FIXTURE_MODEL,
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": call_id, "type": "function", "function": {
                        "name": tool, "arguments": json.dumps(arguments, ensure_ascii=False),
                    }}],
                }}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        with LOCK:
            NARRATION_TEXT_EVENTS.append({
                "phase": phase, "model": narration.DIRECTOR_FIXTURE_MODEL,
            })
        self.respond(*result)

    def film_completion(self, body: dict[str, Any]) -> None:
        phase = "invalid"
        count = None
        try:
            if self.path != "/n13-film/v1/chat/completions" or body.get("model") != FILM_MODEL:
                raise ValueError("Unexpected synthetic film request")
            messages = body["messages"]
            if (
                messages and messages[-1].get("role") == "user"
                and messages[-1].get("content") == FIRST_USE_IDEA
            ):
                self.first_use_completion()
                return
            tools = {item["function"]["name"] for item in body["tools"]}
            if not {FILM_MATERIALS, FILM_PROPOSE}.issubset(tools):
                raise ValueError("Expected the current complete-film tool scope")
            latest = next(message for message in reversed(messages) if message["role"] == "user")
            [(title, count)] = [shape for label, shape in FILM_SHAPES.items()
                                if label in latest["content"]]
            if messages[-1]["role"] == "user":
                phase = "materials"
                name, call_id, arguments = FILM_MATERIALS, FILM_MATERIALS_CALL, {}
            else:
                if messages[-1].get("tool_call_id") != FILM_MATERIALS_CALL:
                    raise ValueError("The plan requires its own actual materials tool receipt")
                receipt = json.loads(messages[-1]["content"])
                if receipt["ok"] is not True:
                    raise ValueError("Material eligibility check failed")
                [source] = [item["source"] for item in receipt["data"]["items"]
                            if item["name"] == FILM_STILL and item["media_kind"] == "image"]
                if source["kind"] != "asset_version":
                    raise ValueError("Expected the fixed adopted private still")
                for field in ("asset_id", "asset_version_id", "asset_version_reference_id"):
                    UUID(source[field])
                phase = "propose"
                name, call_id = FILM_PROPOSE, "institution-film-proposal"
                arguments = {"complete_film": {"title": title, "episodes": [
                    {
                        "episode_number": number,
                        "title": f"灯下印记 · 第 {number} 集",
                        "story_markdown": (
                            f"# Episode {number} — 灯下印记\n"
                            "## Scene 1 — 河岸 / 夜\n"
                            "### Shot 1 — wide\nVisual: 蓝色静图展示灯影映水。\nDuration: 2"
                        ),
                        "clips": [{"source": source, "duration_seconds": 2,
                                   "subtitle": f"第 {number} 集，灯影映水。"}],
                    } for number in range(1, count + 1)
                ]}, "max_provider_calls": 0}
        except (KeyError, TypeError, ValueError, StopIteration):
            response = (422, {"error": {"message": "Synthetic film scenario mismatch"}})
        else:
            response = (200, {
                "id": f"synthetic-film-{phase}", "object": "chat.completion", "created": 1,
                "model": FILM_MODEL, "choices": [{
                    "index": 0, "finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": None, "tool_calls": [{
                            "id": call_id, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }],
                    },
                }], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })
        with LOCK:
            FILM_EVENTS.append({
                "kind": "text", "phase": phase, "path": self.path,
                "model": body.get("model"), "episode_count": count,
            })
        self.respond(*response)


if __name__ == "__main__":
    Thread(
        target=ThreadingHTTPServer(("0.0.0.0", 9001), Handler).serve_forever, daemon=True
    ).start()
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
