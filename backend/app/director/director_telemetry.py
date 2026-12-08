"""Aggregate metrics from committed Director turn settlements."""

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

_HALT_REASONS = frozenset({
    "context_invalid", "context_limit", "context_stale", "repeated_tool_call",
    "no_progress", "deadline_exceeded", "insufficient_balance", "quota_exhausted",
    "rate_limited", "invalid_credentials", "model_output_blocked", "model_output_truncated",
    "model_stop_unsupported", "permission_denied", "unknown_submission", "model_failed",
    "proposal_target_changed", "research_permission_changed", "VISION_PERMISSION_CHANGED",
})


def observe_director_settlement(
    result: AgentTurnResult, memory_audit: dict[str, object], context_projection: object,
) -> None:
    if result.halt_receipt is not None:
        reason = result.halt_receipt.reason
        HALTS.labels(reason if reason in _HALT_REASONS else "other").inc()
    # A halted turn may resume with its existing call evidence. Count cumulative
    # usage and compaction once, at successful completion.
    if result.status != "completed":
        return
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
        compaction = model_pass.get("compaction") if isinstance(model_pass, dict) else None
        if not isinstance(compaction, dict):
            continue
        before, after = compaction.get("before"), compaction.get("after")
        if type(before) is int and type(after) is int and 0 <= after <= before and before:
            COMPACTION.observe((before - after) / before)
