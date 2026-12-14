"""Count-only projections of the chat messages and tools used for a model pass."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from app.director.agent_budget import DEFAULT_TOKENS_PER_BYTE
from app.director.agent_context import estimated_tokens
from app.providers.contracts.text import (
    TextContextBudgetReceipt,
    TextContextContract,
    TextMessage,
    openai_chat_message,
)

if TYPE_CHECKING:
    from app.director.turn_models import DirectorTurn

_BUCKETS = ("system", "tools_schema", "history", "memory", "sources", "current", "framing")


class DirectorUsageRead(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reported_cost: str | None = None
    currency: str

    @classmethod
    def from_turn(cls, turn: DirectorTurn) -> DirectorUsageRead:
        return cls(
            prompt_tokens=_token_count(turn.token_usage.get("prompt_tokens")),
            completion_tokens=_token_count(turn.token_usage.get("completion_tokens")),
            reported_cost=(
                format(turn.provider_cost, "f")
                if turn.cost_status == "reported" and turn.provider_cost is not None else None
            ),
            currency=turn.currency,
        )


def _wire_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _message_bucket(message: TextMessage, *, historical: bool) -> str:
    if message.role == "system":
        try:
            value = json.loads(message.content or "")
        except (ValueError, RecursionError):
            return "system"
        if isinstance(value, dict):
            if "conversation_memory" in value:
                return "memory"
            if {"history_window", "history_compaction", "legacy_history_advisory"}.intersection(
                value,
            ):
                return "history"
            if {"recorded_facts", "selected_context"}.intersection(value):
                return "sources"
        return "system"
    if historical:
        return "history"
    return "sources" if message.role == "tool" else "current"


def _prompt_buckets(
    messages: list[TextMessage], tools: Sequence[dict[str, Any]],
) -> dict[str, int]:
    buckets = dict.fromkeys(_BUCKETS, 0)
    current = max(index for index, message in enumerate(messages) if message.role == "user")
    for index, message in enumerate(messages):
        bucket = _message_bucket(message, historical=index < current)
        buckets[bucket] += _wire_bytes(openai_chat_message(message))
    if tools:
        buckets["tools_schema"] = _wire_bytes(tools)
    # The compact UTF-8 chat prompt is {"messages":[...],"tools":[...]}.
    # Count array separators and object keys separately from the content.
    buckets["framing"] = len('{"messages":[]}') + max(len(messages) - 1, 0)
    if tools:
        buckets["framing"] += len(',"tools":')
    return buckets


def measure_context(
    *,
    step: int,
    messages: list[TextMessage],
    tools: Sequence[dict[str, Any]],
    budget: TextContextContract | None,
    receipt: TextContextBudgetReceipt | None,
    original_messages: list[TextMessage] | None,
    omitted_history_groups: int,
    window_omitted_groups: int | None,
    tokens_per_byte: Fraction = DEFAULT_TOKENS_PER_BYTE,
) -> dict[str, object]:
    buckets = _prompt_buckets(messages, tools)
    prompt_bytes = sum(buckets.values())
    after = 4 + estimated_tokens(prompt_bytes, tokens_per_byte)
    before = after
    if original_messages is not None:
        before = 4 + estimated_tokens(
            sum(_prompt_buckets(original_messages, tools).values()), tokens_per_byte,
        )
    bucket_tokens = {
        name: estimated_tokens(count, tokens_per_byte) for name, count in buckets.items()
    }
    return {
        "step": step,
        "window_tokens": budget.context_window_tokens if budget is not None else None,
        "reserved_output_tokens": budget.reserved_output_tokens if budget is not None else None,
        "estimated_prompt_tokens": after,
        # The ratio this pass was planned with, so the estimate can be compared
        # with the counted or reported tokens of the same request.
        "tokens_per_byte": round(tokens_per_byte.numerator / tokens_per_byte.denominator, 4),
        "counted_input_tokens": receipt.input_tokens if receipt is not None else None,
        "counting_mode": receipt.counting_mode if receipt is not None else "unknown",
        "prompt_bytes": prompt_bytes,
        "tools_schema_bytes": buckets["tools_schema"],
        "bucket_tokens": bucket_tokens,
        "bucket_bytes": buckets,
        "compaction": {
            "before": before, "after": after, "boundary": omitted_history_groups,
            "window_omitted_groups": window_omitted_groups,
        },
    }


def _token_count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def context_with_usage(
    measured: Mapping[str, object], usage: Mapping[str, object],
) -> dict[str, object]:
    prompt = _token_count(usage.get("prompt_tokens"))
    completion = _token_count(usage.get("completion_tokens"))
    window = _token_count(measured.get("window_tokens"))
    return {
        **measured,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "utilization": prompt / window if prompt is not None and window else None,
    }


def turn_context_metrics(
    passes: list[dict[str, object]], usage: Mapping[str, object],
) -> dict[str, object]:
    first_answer = next((row["ttfb_ms"] for row in passes if "ttfb_ms" in row), None)
    return {
        **passes[-1],
        "passes": passes,
        "total_prompt_tokens": _token_count(usage.get("prompt_tokens")),
        "total_completion_tokens": _token_count(usage.get("completion_tokens")),
        **({"ttfb_ms": first_answer} if first_answer is not None else {}),
    }
