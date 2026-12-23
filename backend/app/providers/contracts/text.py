"""Text capability request contracts."""

from __future__ import annotations

import base64
import json
from hashlib import sha256
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretBytes, field_validator, model_validator

from app.shared import text_binding
from app.shared.vision import MAX_VISION_PARTS

# Exact request fields the strict counting profile can verify. The Proxy keeps
# its own copy (``REQUEST_KEYS`` in infra/litellm/context_budget.py); a
# cross-check test fails when the two sides drift. Native options outside this
# set are rejected before submission instead of failing the Proxy render
# preflight with a content error that names no option.
TEXT_STRICT_WIRE_KEYS = frozenset({
    "model", "messages", "tools", "tool_choice", "parallel_tool_calls",
    "response_format", "max_tokens", "temperature", "metadata",
})


def supports_parallel_calls(capabilities: object) -> bool:
    return isinstance(capabilities, dict) and all(
        capabilities.get(key) is True for key in ("tool_calling", "tool_results", "parallel_calls")
    )


def text_request_hash(model: str, payload: dict[str, Any]) -> str:
    wire = {**payload, "model": model}
    metadata = dict(wire.get("metadata") or {})
    metadata.pop("dramaforge_context_budget", None)
    if metadata:
        wire["metadata"] = metadata
    else:
        wire.pop("metadata", None)
    return sha256(json.dumps(
        wire, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


class TextToolFunction(BaseModel):
    """Chat protocol function call; arguments are JSON on the wire."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160, pattern=r"\S")
    arguments: str = Field(max_length=65536)

    @field_validator("arguments")
    @classmethod
    def json_object_arguments(cls, value: str) -> str:
        try:
            arguments = json.loads(value)
        except RecursionError as exc:
            raise ValueError("tool arguments exceed JSON nesting limits") from exc
        if not isinstance(arguments, dict):
            raise ValueError("tool arguments must be a JSON object")
        encoded = json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > 65536:
            raise ValueError("tool arguments exceed 64 KiB")
        return value


class TextToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    type: Literal["function"] = "function"
    function: TextToolFunction


class TextMessage(BaseModel):
    """One chat message (spec §67). Business code sends a semantic message list;
    the adapter maps it to each provider's message format."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = ""
    # Transient server-prepared PNGs. Invocation history stores their hashes and identities.
    media_parts: list[SecretBytes] = Field(
        default_factory=list, max_length=MAX_VISION_PARTS, exclude=True, repr=False
    )
    tool_calls: list[TextToolCall] = Field(default_factory=list, max_length=12)
    tool_call_id: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    name: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"\S")

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        if self.media_parts and self.role != "user":
            raise ValueError("only user input may contain images")
        if self.role == "tool":
            if not self.tool_call_id:
                raise ValueError("tool messages require tool_call_id")
        elif self.tool_call_id is not None or self.name is not None:
            raise ValueError("tool_call_id and name belong to tool messages")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant messages may contain tool_calls")
        call_ids = [call.id for call in self.tool_calls]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("assistant tool call IDs must be unique")
        if self.content is None and not self.tool_calls:
            raise ValueError("null content requires assistant tool calls")
        if self.role == "assistant" and not (self.content or "").strip() and not self.tool_calls:
            raise ValueError("assistant messages require text or tool calls")
        return self


def openai_chat_message(message: TextMessage, *, preview: bool = False) -> dict[str, Any]:
    """Serialize the chat message used by the LiteLLM adapter and prompt metrics."""
    item: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.media_parts:
        parts: list[dict[str, object]] = [{"type": "text", "text": message.content or ""}]
        for part in message.media_parts:
            png = part.get_secret_value()
            if preview:
                parts.append({"type": "image", "sha256": sha256(png).hexdigest(),
                              "byte_size": len(png)})
            else:
                url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": url}})
        item["content"] = parts
    if message.tool_calls:
        item["tool_calls"] = [call.model_dump(mode="json") for call in message.tool_calls]
    if message.tool_call_id is not None:
        item["tool_call_id"] = message.tool_call_id
    if message.name is not None:
        item["name"] = message.name
    return item


class TextGenerateRequest(BaseModel):
    """Text generation has one message-list contract for every caller."""

    model_config = ConfigDict(extra="forbid")

    messages: list[TextMessage] = Field(min_length=1)
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Literal["none", "auto", "required"] | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = Field(default=None, strict=True)
    response_format: dict[str, Any] | None = None
    native_options: dict[str, Any] = Field(default_factory=dict)
    estimate_context: bool = Field(default=False, exclude=True)
    context_budget_receipt: text_binding.TextContextBudgetReceipt | None = Field(
        default=None, exclude=True, repr=False,
    )
