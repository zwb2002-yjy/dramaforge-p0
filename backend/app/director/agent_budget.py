"""Plan and freeze prompt budgets using the bound connection's model window."""

from app.providers.contracts.text import TextContextContract

DEFAULT_CONTEXT_BYTES = 64_000
MAX_CONTEXT_BYTES = 512_000
MIN_CONTEXT_BYTES = 4_096


def estimated_input_limit(model: TextContextContract) -> int | None:
    available = model.max_input_tokens
    if model.context_window_tokens is not None:
        window = model.context_window_tokens - model.reserved_output_tokens
        available = window if available is None else min(available, window)
    return None if available is None else max(1, (available - 128) * 5 // 6)


def planned_context_bytes(requested_bytes: int, input_limit: int | None) -> int:
    if input_limit is None or requested_bytes != DEFAULT_CONTEXT_BYTES:
        return requested_bytes
    return min(MAX_CONTEXT_BYTES, max(MIN_CONTEXT_BYTES, input_limit * 3))


def frozen_input_limit(snapshot: dict[str, object]) -> int | None:
    value = snapshot.get("context_input_limit")
    return value if type(value) is int else None
