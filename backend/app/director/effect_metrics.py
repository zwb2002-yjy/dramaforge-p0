"""Evaluate bounded, persisted Director evidence without model calls."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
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
    proposal_targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class TurnFacts:
    turn_status: str
    turn_kind: str
    token_usage: Mapping[str, object]
    context: Mapping[str, object]
    history: Mapping[str, object]
    memory: Mapping[str, object]
    calls: tuple[ToolCallFacts, ...]
    wait_reason: str | None = None
    requires_tools: bool | None = None

    @property
    def read_entities(self) -> frozenset[str]:
        return frozenset(
            key for call in self.calls if call.risk == "READ" and call.ok
            for key in call.observed_versions
        )


@dataclass(frozen=True)
class Verdict:
    name: str
    passed: bool | None
    reason: str
    evidence: dict[str, object]


def requires_tools(intent_snapshot: Mapping[str, object]) -> bool | None:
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


def _tool_completion(
    turn: TurnFacts, count: int | None, successes: int | None,
) -> Verdict:
    evidence: dict[str, object] = {"requires_tools": turn.requires_tools}
    completed = turn.turn_status == "completed" and turn.turn_kind == "agent"
    if completed and turn.requires_tools is None:
        return Verdict("P2", None, "tool_applicability_unknown", evidence)
    if count is not None:
        evidence["calls"] = count
    if not completed or turn.requires_tools is False:
        return Verdict("P2", None, "no_completed_task_requiring_tools", evidence)
    if count is None:
        return Verdict("P2", None, "missing_tool_call_count", evidence)
    if count == 0:
        return Verdict("P2", False, "compared", evidence)
    if successes is None or not 0 <= successes <= count:
        return Verdict("P2", None, "missing_tool_receipts", evidence)
    evidence["successful_calls"] = successes
    return Verdict("P2", successes > 0, "compared", evidence)


def no_zero_tool_completion(turn: TurnFacts) -> Verdict:
    return _tool_completion(turn, len(turn.calls), sum(call.ok for call in turn.calls))


def runtime_effect_verdict(
    *,
    turn_status: str,
    turn_kind: str,
    intent_snapshot: Mapping[str, object],
    response_summary: Mapping[str, object],
    tool_results: tuple[bool, ...] = (),
) -> dict[str, object]:
    """Compare the aggregate with terminal receipts, without exposing tool contents."""
    turn = TurnFacts(
        turn_status, turn_kind, {}, object_map(response_summary.get("context")), {}, {}, (),
        requires_tools=requires_tools(intent_snapshot),
    )
    count = nonnegative_int(response_summary.get("tool_calls"))
    zero_tool = _tool_completion(
        turn, count, sum(tool_results) if len(tool_results) == count else None,
    )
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
    """Receipts are in tool-step order. A later read cannot justify an earlier edit."""
    reads: dict[str, int] = {}
    targets = unread = stale = unknown = 0
    for call in turn.calls:
        if not call.ok:
            continue
        if call.risk == "READ":
            reads.update(call.observed_versions)
        elif call.risk == "PROPOSE":
            targets += len(call.proposal_targets) or 1
            if not call.proposal_targets:
                unknown += 1
            for target in call.proposal_targets:
                if target not in call.observed_versions:
                    unknown += 1
                elif target not in reads:
                    unread += 1
                elif reads[target] != call.observed_versions[target]:
                    stale += 1
    evidence: dict[str, object] = {
        "targets": targets, "unread": unread, "stale": stale, "unknown": unknown,
    }
    if unread or stale:
        return Verdict("P1", False, "missing_prior_versioned_read", evidence)
    if not targets or unknown:
        reason = "no_structured_targets" if not targets else "incomplete"
        return Verdict("P1", None, reason, evidence)
    return Verdict("P1", True, "compared", evidence)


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
        {"schema_share": share, "tools_schema_bytes": schema, "prompt_bytes": prompt},
    )


def tool_choice_hit(turn: TurnFacts, expected: Collection[str]) -> Verdict:
    required = Counter(expected)
    actual = Counter(call.tool_name for call in turn.calls if call.ok)
    hits = (required & actual).total()
    return Verdict(
        "P5", hits == len(expected) == len(turn.calls) if expected else None,
        "compared" if expected else "needs_expected_tools",
        {
            "expected_tools": len(expected), "hit_rate": hits / len(expected) if expected else None,
            "missed": len(expected) - hits, "extra": (actual - required).total(),
            "failed": len(turn.calls) - actual.total(),
        },
    )


def memory_survives_unrelated(turn: TurnFacts, *, expected_ids: frozenset[str]) -> Verdict:
    active = object_map(turn.memory.get("previous")).get("active_ids")
    if not expected_ids or not isinstance(active, list) or not all(
        isinstance(item, str) for item in active
    ):
        return Verdict("P6", None, "needs_memory_comparison", {})
    missing = len(expected_ids - set(active))
    unexpected = len(active) - len(expected_ids) + missing
    return Verdict(
        "P6", not missing and not unexpected, "compared",
        {"selected_items": len(active), "missing": missing, "unexpected": unexpected},
    )


def typed_halt(turn: TurnFacts, *, expected_reason: str) -> Verdict:
    typed = turn.wait_reason in {
        "context_limit", "model_output_truncated", "deadline_exceeded", "no_progress",
        "repeated_tool_call", "model_call_limit", "tool_call_limit",
    }
    return Verdict(
        "P7", typed and turn.turn_status == "failed" and turn.wait_reason == expected_reason,
        "compared", {"typed_limit": typed, "reason_matches": turn.wait_reason == expected_reason},
    )


def percentile95(values: Iterable[int]) -> int | None:
    ordered = sorted(values)
    return ordered[ceil(len(ordered) * 0.95) - 1] if ordered else None


def latency_not_regressed(
    calls: Iterable[ToolCallFacts], baseline: Mapping[str, int],
) -> Verdict:
    samples: dict[str, list[int]] = {}
    elapsed: dict[str, list[int]] = {}
    attempts: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    missing: Counter[str] = Counter()
    for call in calls:
        name = call.tool_name
        attempts[name] += 1
        if not call.ok:
            failures[name] += 1
        if call.latency_ms is None:
            missing[name] += 1
        else:
            elapsed.setdefault(name, []).append(call.latency_ms)
            if call.ok:
                samples.setdefault(name, []).append(call.latency_ms)
    current = {name: percentile95(values) for name, values in sorted(samples.items())}
    matched = current.keys() & baseline.keys()
    regressed = any(
        value > baseline[name] for name, value in current.items()
        if value is not None and name in baseline
    )
    evidence: dict[str, object] = {
        "tool_p95_ms": current, "matched_tools": len(matched),
        "attempt_p95_ms": {name: percentile95(values) for name, values in sorted(elapsed.items())},
        "attempts": dict(attempts), "failures": dict(failures), "missing_latency": dict(missing),
        "missing_tools": sorted(baseline.keys() - current.keys()),
    }
    if regressed:
        return Verdict("P8", False, "latency_regressed", evidence)
    if not matched:
        return Verdict("P8", None, "needs_same_tool_baseline", evidence)
    if failures or missing or len(matched) != len(baseline):
        return Verdict("P8", None, "incomplete_or_failed_samples", evidence)
    return Verdict("P8", True, "compared", evidence)
