"""Per-process paid-create gate shared by every BYOK media adapter.

Worker slots bound how many media jobs run, not how many Provider ``create``
requests are in flight for one connection/host. Agnes had its own gate while
MiniMax and Ark had none; this module is the single implementation, keyed by
provider and normalized host so different connections do not share a quota by
accident.
"""

from __future__ import annotations

import asyncio

from app.shared.concurrency_gate import loop_gate


def submission_gate(provider: str, host: str, limit: int) -> asyncio.Semaphore:
    """Return the per-loop create gate for one provider host."""
    return loop_gate(provider, host, limit)
