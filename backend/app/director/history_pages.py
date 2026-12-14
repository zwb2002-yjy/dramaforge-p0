"""Page a single authorized history selection, preserving complete turns when possible."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.agent import AgentMessage
from app.director.agent_history import AgentHistory
from app.director.agent_paging import (
    PageChanged,
    PageCursor,
    PageFits,
    PageTooLarge,
    continuation,
    digest,
    position,
)


class HistoryRangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    offset_groups: int = Field(default=0, ge=0, le=100_000, strict=True)
    limit_groups: int = Field(default=2, ge=1, le=4, strict=True)
    cursor: PageCursor | None = None


class HistoryFragment(BaseModel):
    """Only ordinary transcript text can be split. All offsets count Unicode characters."""

    turn_id: UUID
    message_id: UUID
    role: str
    start: int
    end: int
    total_chars: int
    content_hash: str
    fragment_hash: str
    text: str


class HistoryRangeRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    thread_id: UUID
    messages: list[AgentMessage]
    fragment: HistoryFragment | None
    selected_turn_ids: list[UUID]
    source_range_hash: str
    source_evidence: dict[str, object]
    omitted_groups: int
    start_message: int
    end_message: int
    total_messages: int
    has_more: bool
    next_cursor: str | None
    next_offset_groups: int | None


def history_page(
    history: AgentHistory, *, thread_id: UUID, request: HistoryRangeInput, scope: str,
    fits: PageFits,
) -> HistoryRangeRead:
    # A selection is bounded by the existing offset/limit query. Reload it through the
    # authorized reader on EVERY continuation, including the last fragment of a message.
    messages = history.messages
    revision = digest([
        scope, request.offset_groups, request.limit_groups, "oldest-first:turn,ordinal-v1",
        history.source_range_hash, history.source_basis.model_dump(mode="json"),
        [message.model_dump(mode="json") for message in messages],
    ])
    start, char = position(request.cursor, revision)
    groups = history.audit.get("selected_turns")
    if not isinstance(groups, list) or len(groups) != len(history.selected_turn_ids):
        raise PageChanged
    evidence: list[tuple[UUID, dict[str, object]]] = []
    boundaries: list[int] = []
    for turn_id, group in zip(history.selected_turn_ids, groups, strict=True):
        if not isinstance(group, dict) or group.get("id") != str(turn_id):
            raise PageChanged
        records = group.get("messages")
        if not isinstance(records, list) or not records:
            raise PageChanged
        for record in records:
            if not isinstance(record, dict) or len(evidence) >= len(messages):
                raise PageChanged
            message = messages[len(evidence)]
            if (
                message.role not in {"user", "assistant"} or message.tool_calls
                or record.get("role") != message.role
                or record.get("content_hash") != digest(message.content)
            ):
                raise PageChanged
            evidence.append((turn_id, record))
        boundaries.append(len(evidence))
    total = len(messages)
    if len(evidence) != total or (request.cursor and start >= total):
        raise PageChanged
    older = request.offset_groups + history.scanned_turn_count

    def page(end: int, fragment: HistoryFragment | None = None) -> HistoryRangeRead:
        following, offset = end, 0
        if fragment is not None and fragment.end < fragment.total_chars:
            following, offset = start, fragment.end
        more = following < total
        return HistoryRangeRead(
            thread_id=thread_id, messages=[] if fragment else list(messages[start:end]),
            fragment=fragment,
            selected_turn_ids=list(dict.fromkeys(key for key, _ in evidence[start:end])),
            source_range_hash=history.source_range_hash, source_evidence=history.audit,
            omitted_groups=history.window_omitted_groups, start_message=start, end_message=end,
            total_messages=total, has_more=more,
            next_cursor=continuation(revision, following, offset) if more else None,
            next_offset_groups=(
                older if not more and older < history.total_completed_groups else None
            ),
        )

    if not total:
        result = page(0)
        if fits(result):
            return result
        raise PageTooLarge
    if not char:
        # Prefer whole turns. A single oversized turn may contain several whole messages.
        for end in reversed(boundaries):
            if end > start and fits(result := page(end)):
                return result
        first_end = next(end for end in boundaries if end > start)
        for end in range(first_end - 1, start, -1):
            if fits(result := page(end)):
                return result
    message = messages[start]
    if message.history_vision_turn_id is not None:
        raise PageTooLarge
    turn_id, record = evidence[start]
    content = message.content
    content_hash = digest(content)
    if char >= len(content):
        raise PageChanged

    def part(end: int) -> HistoryRangeRead:
        text = content[char:end]
        return page(start + 1, HistoryFragment(
            turn_id=turn_id, message_id=UUID(str(record["id"])), role=message.role,
            start=char, end=end, total_chars=len(content), content_hash=content_hash,
            fragment_hash=digest(text), text=text,
        ))

    # The final fragment can drop a cursor, so try that smaller envelope separately.
    if fits(result := part(len(content))):
        return result
    low, high = char, len(content) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(part(middle)):
            low = middle
        else:
            high = middle - 1
    if low == char:
        raise PageTooLarge
    return part(low)
