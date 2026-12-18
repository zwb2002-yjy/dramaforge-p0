"""Deterministic soft usage advisory for long Director turns.

This never blocks, halts, or downgrades a turn; it only makes cumulative usage
visible once a turn crosses a generous threshold.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.director.turn_models import DirectorTurn

SOFT_TURN_TOKEN_LIMIT = 100_000
SOFT_TURN_MODEL_CALL_LIMIT = 20


class UsageAdvisory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Literal["long_turn_usage"] = "long_turn_usage"
    message: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    model_calls: int = 0
    token_limit: int = SOFT_TURN_TOKEN_LIMIT
    model_call_limit: int = SOFT_TURN_MODEL_CALL_LIMIT


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def usage_advisory(turn: DirectorTurn) -> UsageAdvisory | None:
    usage = turn.token_usage if isinstance(turn.token_usage, dict) else {}
    prompt = _count(usage.get("prompt_tokens"))
    completion = _count(usage.get("completion_tokens"))
    total = (
        (prompt or 0) + (completion or 0)
        if prompt is not None or completion is not None else None
    )
    raw_calls = turn.response_summary.get("model_calls")
    calls = raw_calls if type(raw_calls) is int and raw_calls >= 0 else 0
    if (total is None or total < SOFT_TURN_TOKEN_LIMIT) and calls < SOFT_TURN_MODEL_CALL_LIMIT:
        return None
    return UsageAdvisory(
        message=(
            f"本轮已累计 {total or 0} token、{calls} 次模型调用，超过软提醒阈值；"
            "本轮会继续，不会中断。"
        ),
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        model_calls=calls,
    )
