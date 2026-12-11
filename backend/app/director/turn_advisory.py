"""Expose interrupted status independently of any unfinished answer or tool output."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel

INTERRUPTED_STATUSES = frozenset({"failed", "cancelled"})


class TurnAdvisory(BaseModel):
    status: Literal["failed", "cancelled"]
    reason: str | None = None


def turn_advisory(status: str | None, reason: str | None) -> TurnAdvisory | None:
    if status not in ("failed", "cancelled"):
        return None
    safe_reason = reason if reason and re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", reason) else None
    outcome: Literal["failed", "cancelled"] = "failed" if status == "failed" else "cancelled"
    return TurnAdvisory(status=outcome, reason=safe_reason)
