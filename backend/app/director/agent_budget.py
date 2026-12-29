"""Plan and freeze prompt budgets using the bound connection's model window."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from app.shared.text_binding import TextContextContract

DEFAULT_CONTEXT_BYTES = 64_000
GOAL_PLANNING_CONTEXT_BYTES = 128_000
MAX_CONTEXT_BYTES = 512_000
MIN_CONTEXT_BYTES = 4_096

# Without recorded usage a request is assumed to spend one token per three bytes.
DEFAULT_TOKENS_PER_BYTE = Fraction(1, 3)
MIN_TOKENS_PER_BYTE = Fraction(1, 8)
MAX_TOKENS_PER_BYTE = Fraction(3, 5)
# Calibration follows the most demanding recent call, with room for a denser request.
CALIBRATION_MARGIN = Fraction(21, 20)
CALIBRATION_SAMPLE_LIMIT = 48
CALIBRATION_MIN_SAMPLES = 6


@dataclass(frozen=True)
class ContextCalibration:
    """The most demanding recent call of the bound model, kept as exact evidence."""

    tokens: int
    byte_count: int
    samples: int

    @property
    def tokens_per_byte(self) -> Fraction:
        ratio = CALIBRATION_MARGIN * Fraction(self.tokens, self.byte_count)
        return min(MAX_TOKENS_PER_BYTE, max(MIN_TOKENS_PER_BYTE, ratio))

    def evidence(self) -> dict[str, object]:
        return {"tokens": self.tokens, "bytes": self.byte_count, "samples": self.samples}


def calibrate_tokens(samples: Sequence[tuple[int, int]]) -> ContextCalibration | None:
    """Learn from completed calls how many tokens one byte of this model's prompt costs.

        Too few calls keep the uncalibrated estimate. Among enough calls the highest
        tokens-per-byte wins: a request that underestimates its tokens is rejected by
        the window, while an overestimate only keeps less history.
    """
    valid = [
        (tokens, byte_count) for tokens, byte_count in samples
        if type(tokens) is int and type(byte_count) is int and tokens > 0 and byte_count > 0
    ]
    if len(valid) < CALIBRATION_MIN_SAMPLES:
        return None
    tokens, byte_count = max(valid, key=lambda sample: Fraction(sample[0], sample[1]))
    return ContextCalibration(tokens, byte_count, len(valid))


def frozen_calibration(snapshot: dict[str, object]) -> ContextCalibration | None:
    """Read the calibration a turn froze at admission; older turns carry none."""
    raw = snapshot.get("context_calibration")
    if not isinstance(raw, dict):
        return None
    tokens, byte_count, samples = raw.get("tokens"), raw.get("bytes"), raw.get("samples")
    if (
        type(tokens) is not int or type(byte_count) is not int or type(samples) is not int
        or tokens <= 0 or byte_count <= 0
        or not CALIBRATION_MIN_SAMPLES <= samples <= CALIBRATION_SAMPLE_LIMIT
    ):
        return None
    return ContextCalibration(tokens, byte_count, samples)


def frozen_tokens_per_byte(snapshot: dict[str, object]) -> Fraction:
    calibration = frozen_calibration(snapshot)
    return DEFAULT_TOKENS_PER_BYTE if calibration is None else calibration.tokens_per_byte


def estimated_input_limit(model: TextContextContract) -> int | None:
    available = model.max_input_tokens
    if model.context_window_tokens is not None:
        window = model.context_window_tokens - model.reserved_output_tokens
        available = window if available is None else min(available, window)
    return None if available is None else max(1, (available - 128) * 5 // 6)


def planned_context_bytes(
    requested_bytes: int, input_limit: int | None,
    tokens_per_byte: Fraction = DEFAULT_TOKENS_PER_BYTE,
    *,
    goal_planning: bool = False,
) -> int:
    if requested_bytes != DEFAULT_CONTEXT_BYTES:
        return requested_bytes
    if input_limit is None:
        # A complete-film turn presents a richer tool contract. Reserve room
        # for the first read receipts without dropping current-turn evidence.
        return GOAL_PLANNING_CONTEXT_BYTES if goal_planning else requested_bytes
    return min(
        MAX_CONTEXT_BYTES,
        max(MIN_CONTEXT_BYTES, int(input_limit / tokens_per_byte)),
    )


def frozen_input_limit(snapshot: dict[str, object]) -> int | None:
    value = snapshot.get("context_input_limit")
    return value if type(value) is int else None
