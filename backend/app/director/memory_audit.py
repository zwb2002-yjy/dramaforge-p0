"""Bounded advisory memory receipts and compatibility for frozen selection facts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# Rejected updates expose bounded diagnosis codes and keep the public ``invalid`` status.
MemoryAuditReason = Literal[
    # The note update itself was rejected.
    "thread_unavailable",
    "invocation_unavailable",
    "update_not_parsed",
    "malformed_update",
    "observed_versions_invalid",
    "evidence_quote_invalid",
    "forget_target_unavailable",
    "forget_without_user_wording",
    "historical_update_restricted",
    "forgotten_source_reactivated",
    "root_turn_unavailable",
    "historical_facts_changed",
    "production_fact_not_memory",
    "preference_without_user_wording",
    "acceptance_not_prior_suggestion",
    "acceptance_not_explicit",
    "replacement_without_current_user",
    "replacement_unavailable",
    "memory_budget_exceeded",
    "scope_unconfirmed",
    "exception_unconfirmed",
    # Advisory bookkeeping could not run at all; the produced answer is unaffected.
    "selection_unavailable",
    "history_unavailable",
]


class MemoryRejection(ValueError):
    """A note update that must not be stored, carrying only a bounded code."""

    def __init__(self, code: MemoryAuditReason) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MemoryUpdateResult:
    record: dict[str, object] | None
    audit: dict[str, object]


def invalid_memory_audit(
    reason: MemoryAuditReason, *, previous: dict[str, object] | None = None,
) -> MemoryUpdateResult:
    """Audit for a rejected or unavailable note update: no record, no private text."""
    audit: dict[str, object] = {"status": "invalid", "reasons": [reason]}
    if previous is not None:
        audit["previous"] = previous
    return MemoryUpdateResult(None, audit)


def memory_selection_matches(expected: object, current: object) -> bool:
    if (
        isinstance(expected, dict)
        and "promotion_fingerprint" not in expected
        and isinstance(current, dict)
    ):
        # Previously admitted turns/checkpoints did not freeze this digest.
        # Their existing selected IDs, source/version and focus checks still apply.
        current = {key: value for key, value in current.items() if key != "promotion_fingerprint"}
    return expected == current
