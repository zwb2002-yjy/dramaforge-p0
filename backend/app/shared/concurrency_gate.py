"""Per-loop named semaphore gates shared by provider and Director submissions."""

from __future__ import annotations

import asyncio
from weakref import WeakKeyDictionary

_GATES: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, str, int], asyncio.Semaphore]
] = WeakKeyDictionary()


def loop_gate(namespace: str, key: str, limit: int) -> asyncio.Semaphore:
    """Return the gate for one namespace/key/limit tuple on the running loop."""
    loop = asyncio.get_running_loop()
    gates = _GATES.setdefault(loop, {})
    gate_key = (namespace, key, limit)
    gate = gates.get(gate_key)
    if gate is None:
        gate = asyncio.Semaphore(limit)
        gates[gate_key] = gate
    return gate
