"""Stateless continuations and byte accounting for read-only Director pages."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Annotated

from pydantic import BaseModel, Field

from app.config import get_settings

PageCursor = Annotated[str, Field(pattern=r"^[0-9a-f]{64}:[0-9]{1,12}:[0-9]{1,12}$")]
PageFits = Callable[[BaseModel], bool]


class PageChanged(Exception):
    """The original read cannot be continued under the same scope and revision."""


class PageTooLarge(Exception):
    """An indivisible read object or its required evidence cannot fit."""


def encoded(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()


def digest(value: object) -> str:
    return hashlib.sha256(encoded(value)).hexdigest()


def continuation(revision: str, index: int, offset: int = 0) -> str:
    # Authenticate the position too. A visible result digest must not allow inventing a range.
    position = f"{index}:{offset}"
    signature = hmac.new(
        get_settings().session_secret.encode(),
        f"director-read-page-v1:{revision}:{position}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{signature}:{position}"


def position(cursor: str | None, revision: str) -> tuple[int, int]:
    if cursor is None:
        return 0, 0
    _, index, offset = cursor.split(":")
    start, char = int(index), int(offset)
    if not hmac.compare_digest(cursor, continuation(revision, start, char)):
        raise PageChanged
    return start, char


def fits_receipt(
    page: BaseModel, *, call_id: str, provenance: dict[str, str], schema_hash: str,
    observed: dict[str, int], max_bytes: int,
) -> bool:
    """Measure the complete success envelope that AgentToolAudit will journal.

    Its normalized READ provenance is larger than ToolResult's. Reserve the largest
    possible recorded latency, the actual hash field and the model message framing.
    """
    receipt = {
        "call_id": call_id, "ok": True, "error": None, "data": page.model_dump(mode="json"),
        "observed_versions": observed, "truncated": False, "latency_ms": 86_400_000,
        "provenance": {**provenance, "schema_hash": schema_hash, "risk": "READ"},
        "result_hash": "0" * 64,
    }
    return (
        len(encoded(receipt)) <= max_bytes
        and len(json.dumps(receipt, ensure_ascii=False)) <= 32_000
    )
