"""Text capability request contracts."""

from __future__ import annotations

import base64
import json
from hashlib import sha256
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretBytes, field_validator, model_validator

from app.shared.vision import MAX_VISION_PARTS

TEXT_CONTEXT_BUDGET_ERRORS = frozenset({
    "DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "DIRECTOR_MODEL_CONTEXT_UNKNOWN",
    "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED", "DIRECTOR_CONTEXT_CONTRACT_STALE",
    "DIRECTOR_TOKEN_CONTEXT_LIMIT", "DIRECTOR_TOKEN_COUNT_UNAVAILABLE",
    "DIRECTOR_TOKEN_OPTION_UNSUPPORTED",
})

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


class TextContextContract(BaseModel):
    """Explicit per-connection input-window contract; missing facts stay unknown."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["unverified", "strict"] = "unverified"
    counter_profile: Literal["vllm_chat_render_text_v1"] | None = None
    counter_version: Literal[
        "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389"
    ] | None = None
    context_window_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    max_input_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    max_output_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    reserved_output_tokens: int = Field(default=4096, strict=True, ge=1, le=2147483647)
    tokenizer_config_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    deployment_evidence_ref: str | None = Field(default=None, min_length=1, max_length=240)

    @model_validator(mode="after")
    def complete_strict_contract(self) -> Self:
        if self.mode == "unverified" and self.context_window_tokens is not None:
            if self.reserved_output_tokens >= self.context_window_tokens:
                raise ValueError("Output reservation must leave room for input")
            if (self.max_input_tokens or 0) > self.context_window_tokens:
                raise ValueError("Input limit cannot exceed the model window")
        if self.mode == "strict":
            if (
                self.counter_profile is None or self.counter_version is None
                or self.context_window_tokens is None or self.max_output_tokens is None
                or self.tokenizer_config_hash is None or not self.deployment_evidence_ref
            ):
                raise ValueError(
                    "Strict checking requires a verified controlled-deployment contract",
                )
            if not (
                self.reserved_output_tokens <= self.max_output_tokens <= self.context_window_tokens
            ):
                raise ValueError("Output reservation and limit must fit the model window")
            if (
                self.max_input_tokens is not None
                and self.max_input_tokens > self.context_window_tokens
            ):
                raise ValueError("Input limit cannot exceed the model window")
        return self

    def fingerprint(self) -> str:
        return sha256(json.dumps(
            self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()


class TextContextBudgetReceipt(BaseModel):
    """Non-content proof for the exact outgoing request, not generation authorization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    counting_mode: Literal["exact", "proven_upper_bound", "estimated", "unknown"]
    contract_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_tokens: int | None = Field(default=None, strict=True, ge=0)
    reserved_output_tokens: int = Field(strict=True, ge=1)
    context_window_tokens: int | None = Field(default=None, strict=True, ge=1)
    counter_version: str | None = None
    # The Proxy holds this non-replayable proof only until the matching generation request.
    proof: str | None = Field(default=None, max_length=128, exclude=True, repr=False)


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
    context_budget_receipt: TextContextBudgetReceipt | None = Field(
        default=None, exclude=True, repr=False,
    )
