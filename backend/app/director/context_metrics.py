"""Count-only projections of the chat messages and tools used for a model pass."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from app.director.agent_budget import DEFAULT_TOKENS_PER_BYTE
from app.director.agent_context import estimated_tokens
from app.director.usage_advisory import usage_advisory
from app.providers.contracts.text import TextMessage, openai_chat_message
from app.shared.text_binding import TextContextBudgetReceipt, TextContextContract

if TYPE_CHECKING:
    from app.director.invocation_models import DirectorInvocation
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
                if turn.cost_status == "reported" and turn.provider_cost is not None
                else None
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
    messages: list[TextMessage],
    tools: Sequence[dict[str, Any]],
    required_user_groups: int,
) -> dict[str, int]:
    buckets = dict.fromkeys(_BUCKETS, 0)
    users = [index for index, message in enumerate(messages) if message.role == "user"]
    current = users[-required_user_groups]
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


def _text_type(messages: list[TextMessage], required_user_groups: int) -> str:
    # Classify the user's request, without the English instructions or the tool schema.
    if any(message.media_parts for message in messages):
        return "multimodal"
    users = [message.content or "" for message in messages if message.role == "user"]
    content = "".join(users[-required_user_groups:])
    han = re.search(r"[\u3400-\u9fff]", content)
    latin = re.search(r"[a-zA-Z]", content)
    if han and latin:
        return "mixed"
    return "han" if han else "latin" if latin else "other"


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
    required_user_groups: int = 1,
    prompt_version: str | None = None,
    model_identity: str | None = None,
    omission_reasons: Sequence[str] = (),
    directory_bytes: int = 0,
    fitting_caps: Mapping[str, int] | None = None,
    fitting_bucket_bytes: Mapping[str, int] | None = None,
    omitted_facts: Sequence[str] = (),
) -> dict[str, object]:
    buckets = _prompt_buckets(messages, tools, required_user_groups)
    prompt_bytes = sum(buckets.values())
    text_type = _text_type(messages, required_user_groups)
    # PNG wire bytes have no reliable conversion to visual tokens. Preserve the
    # preflight and reported usage, but exclude images from text error histograms.
    after = (
        None if text_type == "multimodal" else 4 + estimated_tokens(prompt_bytes, tokens_per_byte)
    )
    before = after
    if original_messages is not None:
        before = None
        if not any(row.media_parts for row in original_messages):
            earlier = _prompt_buckets(original_messages, tools, required_user_groups)
            before = 4 + estimated_tokens(sum(earlier.values()), tokens_per_byte)
    schema = json.dumps(tools, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    reasons = list(omission_reasons)
    if window_omitted_groups and "history_window" not in reasons:
        reasons.append("history_window")
    bucket_tokens = {
        name: estimated_tokens(count, tokens_per_byte) if after is not None else None
        for name, count in buckets.items()
    }
    return {
        "step": step,
        "model_identity": model_identity,
        "text_type": text_type,
        "prompt_version": prompt_version,
        "tools_count": len(tools),
        "tools_digest": hashlib.sha256(schema.encode()).hexdigest(),
        "tools_schema_share": buckets["tools_schema"] / prompt_bytes,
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
        "fitting": {
            "caps": dict(fitting_caps or {}),
            "bucket_bytes": dict(fitting_bucket_bytes or {}),
            "omitted_facts": list(omitted_facts),
        },
        "compaction": {
            "before": before,
            "after": after,
            "boundary": omitted_history_groups,
            "window_omitted_groups": window_omitted_groups,
            "omission_reasons": reasons,
            "directory_bytes": directory_bytes,
        },
    }


def _token_count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def context_with_usage(
    measured: Mapping[str, object],
    usage: Mapping[str, object],
) -> dict[str, object]:
    prompt = _token_count(usage.get("prompt_tokens"))
    completion = _token_count(usage.get("completion_tokens"))
    window = _token_count(measured.get("window_tokens"))
    estimate = _token_count(measured.get("estimated_prompt_tokens"))
    return {
        **measured,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "prompt_token_error": (
            estimate - prompt if estimate is not None and prompt is not None else None
        ),
        "utilization": prompt / window if prompt is not None and window else None,
    }


def turn_context_metrics(
    passes: list[dict[str, object]],
    usage: Mapping[str, object],
) -> dict[str, object]:
    first_answer = next((row["ttfb_ms"] for row in passes if "ttfb_ms" in row), None)
    return {
        **passes[-1],
        "passes": passes,
        "pass_count": len(passes),
        "total_prompt_tokens": _token_count(usage.get("prompt_tokens")),
        "total_completion_tokens": _token_count(usage.get("completion_tokens")),
        **({"ttfb_ms": first_answer} if first_answer is not None else {}),
    }


def compact_turn_context(metrics: Mapping[str, object]) -> dict[str, object]:
    """Only current counts belong on the repeatedly updated control row."""
    return {key: value for key, value in metrics.items() if key != "passes"}


def project_invocation_usage(
    turn: DirectorTurn,
    invocations: Sequence[DirectorInvocation],
    *,
    update_transport: bool,
) -> dict[str, object] | None:
    costs = [item.reported_cost for item in invocations]
    if costs and all(value is not None for value in costs):
        turn.provider_cost = sum((value for value in costs if value is not None), Decimal(0))
        turn.cost_status = "reported"
    else:
        turn.provider_cost = None
        turn.cost_status = "unknown"
    usage: dict[str, int] = {}
    passes: list[tuple[int, dict[str, object]]] = []
    for invocation in invocations:
        for key, value in invocation.token_usage.items():
            if type(value) is int and value >= 0:
                usage[key] = usage.get(key, 0) + value
        measures = invocation.response_summary.get("context_metrics")
        if isinstance(measures, dict):
            step = measures.get("step")
            if type(step) is int:
                passes.append((step, context_with_usage(measures, invocation.token_usage)))
    turn.token_usage = {key: value for key, value in usage.items()}
    if update_transport:
        turn.transport_status = "succeeded"
    if not passes:
        return None
    passes.sort(key=lambda item: item[0])
    advisory = usage_advisory(turn)
    metrics = {
        **turn_context_metrics([row for _, row in passes], usage),
        "usage": DirectorUsageRead.from_turn(turn).model_dump(mode="json"),
        "usage_advisory": advisory.model_dump(mode="json") if advisory else None,
    }
    projection = turn.response_summary.get("context")
    turn.response_summary = {
        **turn.response_summary,
        "context": {
            **(compact_turn_context(projection) if isinstance(projection, dict) else {}),
            **compact_turn_context(metrics),
        },
    }
    return metrics
