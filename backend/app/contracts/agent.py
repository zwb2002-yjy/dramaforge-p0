"""Model-neutral messages and responses for a bounded Agent tool loop."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

MAX_AGENT_DEADLINE_SECONDS = 7200
MAX_AGENT_ANSWER_BYTES = 128_000
MAX_QUESTION_OPTION_CHARS = 60


class AgentHaltReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    phase: Literal["preparation", "model", "tools"]
    model_step: int = Field(ge=0)
    tool_step: int = Field(ge=0)
    completed_tools: dict[str, int] = Field(default_factory=dict)
    not_executed: int = Field(default=0, ge=0)
    not_completed: int = Field(default=0, ge=0)
    can_resume: bool = False
    retry_class: Literal["none", "transient"] = "none"
    next_step: str



class MemoryQuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str = Field(pattern=r"^(current_user|current_answer|h[0-9]{1,3}|r[0-9]{1,3})$")
    quote: str = Field(min_length=1, max_length=1200)


class MemoryItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "preference", "constraint", "rejection", "accepted_discussion",
        "suggestion", "open_question",
    ]
    evidence: list[MemoryQuoteInput] = Field(min_length=1, max_length=4)
    replaces: list[str] = Field(default_factory=list, max_length=8)
    exception_to: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class MemoryForgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence: MemoryQuoteInput


class ConversationMemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    items: list[MemoryItemInput] = Field(default_factory=list, max_length=16)
    forget: list[MemoryForgetInput] = Field(default_factory=list, max_length=32)


class DirectorQuestion(BaseModel):
    """Short choices the user can tap instead of typing an answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    options: list[str] = Field(min_length=2, max_length=4)

    @field_validator("options")
    @classmethod
    def usable_options(cls, options: list[str]) -> list[str]:
        cleaned = [option.strip() for option in options]
        if any(not option or len(option) > MAX_QUESTION_OPTION_CHARS for option in cleaned) or len(
            set(cleaned)
        ) != len(cleaned):
            raise ValueError("options must be 2 to 4 distinct choices of at most 60 characters")
        return cleaned


def stored_question(raw: object) -> DirectorQuestion | None:
    """Read a question saved on a message; anything unreadable leaves a plain answer."""
    if raw is None:
        return None
    try:
        return DirectorQuestion.model_validate(raw)
    except ValidationError:
        return None


@dataclass(frozen=True)
class DirectorReply:
    answer: str
    memory: object | None = None
    memory_status: str = "missing"
    citation_chunk_ids: tuple[UUID, ...] = ()
    question: DirectorQuestion | None = None


def parse_director_reply(text: str) -> DirectorReply:
    """Decode only the versioned internal envelope; ordinary JSON stays ordinary text."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return DirectorReply(text)
    if not isinstance(value, dict) or value.get("protocol") != "dramaforge_reply_v1":
        return DirectorReply(text)
    answer = value.get("answer")
    if not isinstance(answer, str):
        return DirectorReply(text, memory_status="invalid")
    citations = []
    raw_citations = value.get("citations")
    if isinstance(raw_citations, list):
        for raw in raw_citations[:12]:
            if isinstance(raw, str):
                try:
                    citations.append(UUID(raw))
                except ValueError:
                    continue
    ids = tuple(dict.fromkeys(citations))
    if set(value) - {"protocol", "answer", "memory_update", "citations", "question"}:
        return DirectorReply(answer, memory_status="invalid", citation_chunk_ids=ids)
    # The answer already carries the question, so unusable choices only cost the buttons.
    question = stored_question(value.get("question"))
    if "memory_update" not in value:
        return DirectorReply(answer, citation_chunk_ids=ids, question=question)
    return DirectorReply(answer, value["memory_update"], "candidate", ids, question)


class AgentToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    name: str = Field(min_length=1, max_length=160, pattern=r"\S")
    arguments: dict[str, JsonValue]

    @field_validator("arguments")
    @classmethod
    def finite_json_arguments(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > 65536:
            raise ValueError("tool arguments exceed 64 KiB")
        return value


class AgentMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(default="", max_length=MAX_AGENT_ANSWER_BYTES)
    tool_calls: list[AgentToolCall] = Field(default_factory=list, max_length=12)
    tool_call_id: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    name: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"\S")

    history_vision_turn_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_role(self) -> Self:
        if self.role == "assistant":
            if len(self.content.encode("utf-8")) > MAX_AGENT_ANSWER_BYTES:
                raise ValueError("assistant content exceeds the Director output byte limit")
        elif len(self.content) > 32_000:
            raise ValueError("Director input message exceeds 32,000 characters")
        if self.history_vision_turn_id is not None and self.role != "user":
            raise ValueError("historical images belong to their original user message")
        if self.role == "tool":
            if not self.tool_call_id:
                raise ValueError("tool messages require tool_call_id")
        elif self.tool_call_id is not None or self.name is not None:
            raise ValueError("tool_call_id and name belong to tool messages")
        if self.tool_calls and self.role != "assistant":
            raise ValueError("only assistant messages may contain tool_calls")
        call_ids = [call.call_id for call in self.tool_calls]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("assistant tool call IDs must be unique")
        if (
            sum(
                len(json.dumps(call.arguments, ensure_ascii=False, allow_nan=False).encode("utf-8"))
                for call in self.tool_calls
            )
            > 65536
        ):
            raise ValueError("assistant tool arguments exceed 64 KiB in total")
        if self.role == "assistant" and not self.content.strip() and not self.tool_calls:
            raise ValueError("assistant messages require text or tool calls")
        return self


class AgentModelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(default="", max_length=MAX_AGENT_ANSWER_BYTES)
    tool_calls: list[AgentToolCall] = Field(default_factory=list, max_length=12)
    usage: dict[str, JsonValue] = Field(default_factory=dict)
    reported_cost: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    stop_reason: str | None = Field(default=None, max_length=120)

    @field_validator("usage")
    @classmethod
    def finite_usage(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        json.dumps(value, allow_nan=False)
        return value

    @model_validator(mode="after")
    def validate_response(self) -> Self:
        AgentMessage(role="assistant", content=self.text, tool_calls=self.tool_calls)
        return self


class LegacyAgentModelResponse(AgentModelResponse):
    """Validate an already prepared invocation against the exact original schema."""

    model_config = ConfigDict(title="AgentModelResponse")
    text: str = Field(default="", max_length=32_000)
