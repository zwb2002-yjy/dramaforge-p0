"""Evaluate bounded, persisted Director evidence without model calls."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import ceil


def object_map(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def nonnegative_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


@dataclass(frozen=True)
class ToolCallFacts:
    tool_name: str
    risk: str
    ok: bool
    latency_ms: int | None
    result_bytes: int
    observed_versions: Mapping[str, int]
    entities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TurnFacts:
    turn_status: str
    turn_kind: str
    token_usage: Mapping[str, object]
    context: Mapping[str, object]
    history: Mapping[str, object]
    memory: Mapping[str, object]
    calls: tuple[ToolCallFacts, ...]
    proposal_targets: frozenset[str]
    wait_reason: str | None = None
    requires_tools: bool | None = None
    tool_call_count: int | None = None

    @property
    def observed_tool_calls(self) -> int:
        return len(self.calls) if self.tool_call_count is None else self.tool_call_count

    @property
    def read_entities(self) -> frozenset[str]:
        return frozenset(
            key for call in self.calls if call.risk == "READ" and call.ok
            for key in set(call.observed_versions) | call.entities
        )


@dataclass(frozen=True)
class Verdict:
    name: str
    passed: bool | None
    reason: str
    evidence: dict[str, object]


def _runtime_requires_tools(intent_snapshot: Mapping[str, object]) -> bool | None:
    """Use only the accepted intent and frozen tool contract for applicability."""
    intent = intent_snapshot.get("intent")
    if intent == "conversation" or intent_snapshot.get("purpose") == "discussion":
        return False
    if not isinstance(intent, str) or intent not in {
        "create_goal", "continue_goal", "supplement", "revise_goal",
    }:
        return None
    if intent == "supplement" and not isinstance(intent_snapshot.get("goal_state"), dict):
        return None
    tools = intent_snapshot.get("tools")
    if not isinstance(tools, list):
        return None
    return bool(tools)


def runtime_turn_facts(
    *,
    turn_status: str,
    turn_kind: str,
    intent_snapshot: Mapping[str, object],
    response_summary: Mapping[str, object],
) -> TurnFacts:
    context = object_map(response_summary.get("context"))
    return TurnFacts(
        turn_status=turn_status,
        turn_kind=turn_kind,
        token_usage={},
        context=context,
        history={},
        memory={},
        calls=(),
        proposal_targets=frozenset(),
        requires_tools=_runtime_requires_tools(intent_snapshot),
        tool_call_count=nonnegative_int(response_summary.get("tool_calls")),
    )


def runtime_effect_verdict(
    *,
    turn_status: str,
    turn_kind: str,
    intent_snapshot: Mapping[str, object],
    response_summary: Mapping[str, object],
) -> dict[str, object]:
    """Project the runtime-safe P2-P4 verdicts without inferring missing evidence."""
    turn = runtime_turn_facts(
        turn_status=turn_status,
        turn_kind=turn_kind,
        intent_snapshot=intent_snapshot,
        response_summary=response_summary,
    )
    zero_tool = no_zero_tool_completion(turn)
    if (
        turn.turn_status == "completed" and turn.turn_kind == "agent"
        and turn.requires_tools is True and turn.tool_call_count is None
    ):
        zero_tool = Verdict(
            "P2", None, "missing_tool_call_count", {"requires_tools": True},
        )
    elif (
        turn.turn_status == "completed" and turn.turn_kind == "agent"
        and turn.requires_tools is None
    ):
        zero_tool = Verdict(
            "P2", None, "tool_applicability_unknown", {"requires_tools": None},
        )
    else:
        # Runtime receives an aggregate call count, not read-entity evidence.
        zero_tool = Verdict(zero_tool.name, zero_tool.passed, zero_tool.reason, {
            key: value for key, value in zero_tool.evidence.items() if key != "facts_read"
        })
    verdicts = (
        ("no_zero_tool_completion", zero_tool),
        ("utilization_in_band", utilization_in_band(turn)),
        ("schema_share_bounded", schema_share_bounded(turn)),
    )
    completed_agent = turn.turn_status == "completed" and turn.turn_kind == "agent"
    zero_tool_applies = turn.requires_tools if completed_agent else False
    return {
        name: {
            "passed": verdict.passed if (
                name != "no_zero_tool_completion" or zero_tool_applies is True
            ) else None,
            "applicable": (
                zero_tool_applies if name == "no_zero_tool_completion" else completed_agent
            ),
            "reason": verdict.reason,
            "evidence": verdict.evidence,
        }
        for name, verdict in verdicts
    }


def proposal_targets_were_read(turn: TurnFacts) -> Verdict:
    missing = turn.proposal_targets - turn.read_entities
    return Verdict(
        "P1", not missing if turn.proposal_targets else None,
        "compared" if turn.proposal_targets else "no_structured_targets",
        {"targets": len(turn.proposal_targets), "unread": len(missing)},
    )


def no_zero_tool_completion(turn: TurnFacts) -> Verdict:
    applies = (
        turn.turn_status == "completed" and turn.turn_kind == "agent"
        and turn.requires_tools is True
    )
    return Verdict(
        "P2", bool(turn.observed_tool_calls) if applies else None,
        "compared" if applies else "no_completed_task_requiring_tools",
        {
            "calls": turn.observed_tool_calls,
            "facts_read": len(turn.read_entities),
            "requires_tools": turn.requires_tools,
        },
    )


def utilization_in_band(turn: TurnFacts) -> Verdict:
    prompt = nonnegative_int(turn.context.get("prompt_tokens"))
    window = nonnegative_int(turn.context.get("window_tokens"))
    value = prompt / window if prompt is not None and window else None
    return Verdict(
        "P3", 0.45 <= value <= 0.85 if value is not None else None,
        "compared" if value is not None else "missing_provider_usage_or_window",
        {"utilization": value, "prompt_tokens": prompt, "window_tokens": window},
    )


def schema_share_bounded(turn: TurnFacts) -> Verdict:
    schema = nonnegative_int(turn.context.get("tools_schema_bytes"))
    prompt = nonnegative_int(turn.context.get("prompt_bytes"))
    share = schema / prompt if schema is not None and prompt else None
    return Verdict(
        "P4", share <= 0.25 if share is not None else None,
        "compared" if share is not None else "missing_prompt_or_schema_bytes",
        {"schema_share": share},
    )


def tool_choice_hit(turn: TurnFacts, expected: frozenset[str]) -> Verdict:
    actual = {call.tool_name for call in turn.calls if call.ok}
    hit_rate = len(actual & expected) / len(expected) if expected else None
    return Verdict(
        "P5", hit_rate >= 0.8 if hit_rate is not None else None,
        "compared" if expected else "needs_expected_tools",
        {"expected_tools": len(expected), "hit_rate": hit_rate},
    )


def memory_survives_unrelated(turn: TurnFacts, *, unrelated_change: bool) -> Verdict:
    active = object_map(turn.memory.get("previous")).get("active_ids")
    retained = len(active) if isinstance(active, list) else None
    applies = unrelated_change and retained is not None
    return Verdict(
        "P6", bool(retained) if applies else None,
        "compared" if applies else "needs_unrelated_change_sample",
        {"selected_items": retained},
    )


def typed_halt(turn: TurnFacts, *, expected_limit: bool) -> Verdict:
    typed = turn.wait_reason in {
        "context_limit", "model_output_truncated", "deadline_exceeded", "no_progress",
        "repeated_tool_call", "model_call_limit", "tool_call_limit",
    }
    return Verdict(
        "P7", typed if expected_limit else None,
        "compared" if expected_limit else "needs_limit_sample",
        {"typed_limit": typed},
    )


def percentile95(values: Iterable[int]) -> int | None:
    ordered = sorted(values)
    return ordered[ceil(len(ordered) * 0.95) - 1] if ordered else None


def latency_not_regressed(
    calls: Iterable[ToolCallFacts], baseline: Mapping[str, int],
) -> Verdict:
    samples: dict[str, list[int]] = {}
    for call in calls:
        if call.ok and call.latency_ms is not None:
            samples.setdefault(call.tool_name, []).append(call.latency_ms)
    current = {name: percentile95(values) for name, values in sorted(samples.items())}
    compared = {
        name: value <= baseline[name] for name, value in current.items()
        if name in baseline and value is not None
    }
    return Verdict(
        "P8", all(compared.values()) if compared else None,
        "compared" if compared else "needs_same_tool_baseline",
        {"tool_p95_ms": current, "matched_tools": len(compared)},
    )
