"""Soft usage advisories report long turns without changing terminal state."""

from types import SimpleNamespace

from app.director.usage_advisory import (
    SOFT_TURN_MODEL_CALL_LIMIT,
    SOFT_TURN_TOKEN_LIMIT,
    usage_advisory,
)


def turn(*, usage=None, calls=1):
    return SimpleNamespace(
        token_usage=usage or {},
        response_summary={"model_calls": calls},
    )


def test_usage_advisory_stays_quiet_below_thresholds():
    assert usage_advisory(turn(usage={"prompt_tokens": 100, "completion_tokens": 20})) is None
    assert usage_advisory(turn(calls=SOFT_TURN_MODEL_CALL_LIMIT - 1)) is None


def test_usage_advisory_reports_token_or_call_thresholds():
    below = usage_advisory(turn(usage={"prompt_tokens": SOFT_TURN_TOKEN_LIMIT - 1}))
    assert below is None

    tokens = usage_advisory(turn(usage={"prompt_tokens": 60_000, "completion_tokens": 40_000}))
    assert tokens is not None
    assert tokens.total_tokens == SOFT_TURN_TOKEN_LIMIT
    assert tokens.prompt_tokens == 60_000 and tokens.completion_tokens == 40_000
    assert "不会中断" in tokens.message

    by_calls = usage_advisory(turn(calls=SOFT_TURN_MODEL_CALL_LIMIT))
    assert by_calls is not None
    assert by_calls.total_tokens is None and by_calls.model_calls == SOFT_TURN_MODEL_CALL_LIMIT
