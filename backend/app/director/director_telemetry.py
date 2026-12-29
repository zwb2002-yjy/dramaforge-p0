"""Aggregate metrics from committed Director turn and tool receipts."""

from collections.abc import Mapping

from prometheus_client import Counter, Histogram

from app.director.agent_contracts import AgentTurnResult

HALTS = Counter(
    "dramaforge_director_halts_total", "Director turns halted before natural completion",
    ["reason"],
)
MEMORY_SETTLEMENTS = Counter(
    "dramaforge_director_memory_settlements_total", "Director answer memory settlement outcomes",
    ["result"],
)
PINNED_NOTES = Histogram(
    "dramaforge_director_pinned_notes", "Pinned notes after a successful memory settlement",
    buckets=(0, 1, 2, 4, 8, 12, 16),
)
COMPACTION = Histogram(
    "dramaforge_director_context_compaction_fraction",
    "Fraction of estimated prompt tokens removed by compaction in completed turns",
    buckets=(0, 0.1, 0.25, 0.5, 0.75, 0.9, 1),
)
TOKENS = Counter(
    "dramaforge_director_tokens_total", "Reported model tokens in completed Director turns",
    ["kind"],
)
PROMPT_TOKEN_ABSOLUTE_ERROR = Histogram(
    "dramaforge_director_prompt_token_absolute_error",
    "Absolute difference between estimated and reported prompt tokens per pass in completed turns",
    ["direction"],
    buckets=(0, 32, 128, 512, 2048, 8192, 32768, 131072),
)
TOOL_DENIALS = Counter(
    "dramaforge_director_tool_denials_total",
    "Director tool receipts with ToolPermissionDenied",
    ["risk"],
)
NO_ZERO_TOOL_COMPLETION_FAILED = Counter(
    "dramaforge_director_no_zero_tool_completion_failed_total",
    "Completed applicable Director turns with zero successful tool receipts",
)
UTILIZATION_OUT_OF_BAND = Counter(
    "dramaforge_director_utilization_out_of_band_total",
    "Completed Director turns whose final model pass is outside 45-85 percent utilization",
)
SCHEMA_SHARE_EXCEEDED = Counter(
    "dramaforge_director_schema_share_exceeded_total",
    "Completed Director turns whose final prompt exceeds 25 percent tool schema bytes",
)

_TOOL_RISKS = {"READ": "read", "PROPOSE": "propose"}

_HALT_REASONS = frozenset({
    "context_invalid", "context_limit", "context_stale", "repeated_tool_call",
    "no_progress", "deadline_exceeded", "insufficient_balance", "quota_exhausted",
    "rate_limited", "invalid_credentials", "model_output_blocked", "model_output_truncated",
    "model_output_empty", "model_stop_unsupported", "permission_denied",
    "unknown_submission", "model_failed",
    "proposal_target_changed", "research_permission_changed", "VISION_PERMISSION_CHANGED",
})


def observe_director_tool_denial(risk: str) -> None:
    TOOL_DENIALS.labels(_TOOL_RISKS.get(risk, "unknown")).inc()


def _observe_effect_counters(effect: Mapping[str, object]) -> None:
    for name, counter in (
        ("no_zero_tool_completion", NO_ZERO_TOOL_COMPLETION_FAILED),
        ("utilization_in_band", UTILIZATION_OUT_OF_BAND),
        ("schema_share_bounded", SCHEMA_SHARE_EXCEEDED),
    ):
        verdict = effect.get(name)
        if (
            isinstance(verdict, Mapping)
            and verdict.get("applicable") is True
            and verdict.get("passed") is False
        ):
            counter.inc()


def observe_director_settlement(
    result: AgentTurnResult, memory_audit: dict[str, object], context_projection: object,
    effect_summary: object,
) -> None:
    if result.halt_receipt is not None:
        reason = result.halt_receipt.reason
        HALTS.labels(reason if reason in _HALT_REASONS else "other").inc()
    # Effect counters use the persisted terminal summary. The lifecycle only
    # calls this after the first terminal transition; duplicate finish calls
    # return before this observer, so a turn cannot increment twice.
    # A halted turn may resume with its existing call evidence. Count cumulative
    # usage and compaction once, at successful completion.
    if result.status != "completed":
        return
    if isinstance(effect_summary, Mapping):
        _observe_effect_counters(effect_summary)
    if result.memory_status is not None:
        MEMORY_SETTLEMENTS.labels(result.memory_status).inc()
    items = memory_audit.get("items")
    if result.memory_status == "updated" and type(items) is int:
        PINNED_NOTES.observe(items)
    if result.model_usage is not None:
        for kind, count in (
            ("input", result.model_usage.prompt_tokens),
            ("output", result.model_usage.completion_tokens),
        ):
            if count is not None:
                TOKENS.labels(kind).inc(count)
    if not isinstance(context_projection, dict):
        return
    passes = context_projection.get("passes")
    if not isinstance(passes, list):
        return
    for model_pass in passes:
        if not isinstance(model_pass, dict):
            continue
        estimate = model_pass.get("estimated_prompt_tokens")
        reported = model_pass.get("prompt_tokens")
        if type(estimate) is int and estimate >= 0 and type(reported) is int and reported >= 0:
            error = estimate - reported
            direction = "over" if error > 0 else "under" if error < 0 else "exact"
            PROMPT_TOKEN_ABSOLUTE_ERROR.labels(direction).observe(abs(error))
        compaction = model_pass.get("compaction")
        if not isinstance(compaction, dict):
            continue
        before, after = compaction.get("before"), compaction.get("after")
        if type(before) is int and type(after) is int and 0 <= after <= before and before:
            COMPACTION.observe((before - after) / before)
