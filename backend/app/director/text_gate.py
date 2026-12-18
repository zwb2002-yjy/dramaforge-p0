"""Per-process concurrency bound for Director text submissions on one connection."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from app.shared.concurrency_gate import loop_gate

TEXT_CONNECTION_CONCURRENCY = 4


def text_submission_gate(resolution: Mapping[str, object]) -> asyncio.Semaphore:
    """Return the per-loop text gate for one resolved connection/model."""
    key = str(
        resolution.get("connection_revision_id") or resolution.get("model_id") or "default"
    )
    return loop_gate("director_text", key, TEXT_CONNECTION_CONCURRENCY)
