"""User-intent classification and quote-root recovery for Director memory."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.director.agent_memory import MemoryEntry, MemoryRoot
    from app.director.assistant_models import DirectorMessage


def _explicit_acceptance(text: str) -> bool:
    value = text.strip().lower()
    if re.search(r"不同意|不接受|不采用|不要|do not|don't|disagree|not accept", value):
        return False
    return bool(re.match(
        r"^(?:好的?[，,、 ]*)?(?:同意|接受|采用|确认|就按)|"
        r"^(?:yes\b|agreed\b|i agree\b|i accept\b)", value,
    ))


def _explicit_forget(text: str) -> bool:
    return bool(re.match(
        r"^(?:请)?(?:忘记|删除|清除|取消|别再记|不要再记)|^(?:please )?(?:forget|remove|discard)\b",
        text.strip(), re.I,
    ))


def _forbidden(text: str) -> bool:
    return bool(re.search(
        r"\b(?:formal|binding|providero(?:peration)?|api_key|bearer)\b|已授权|授权执行|已生成|已导出|执行状态",
        text, re.I,
    ))


def _root_key(root: MemoryRoot) -> str:
    return f"{root.message_id}:{root.content_hash}"


def _suppress(
    suppressed: dict[str, list[tuple[int, int]]], entry: MemoryEntry, order: list[str],
) -> None:
    for root in entry.roots:
        key = _root_key(root)
        ranges = sorted({*suppressed.get(key, []), (root.start, root.start + len(root.quote))})
        merged: list[tuple[int, int]] = []
        for start, end in ranges:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        suppressed[key] = merged
        if key in order:
            order.remove(key)
        order.append(key)


@dataclass(frozen=True)
class SourceLabel:
    message: DirectorMessage
    permitted: tuple[int, int] | None = None
    memory_entry: MemoryEntry | None = None
