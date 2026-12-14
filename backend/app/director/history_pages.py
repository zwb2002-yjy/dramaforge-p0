"""Page authorized history selections, preserving complete turns when possible."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from hmac import compare_digest
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.contracts.agent import AgentMessage
from app.director.agent_history import AgentHistory
from app.director.agent_paging import (
    PageChanged,
    PageFits,
    PageTooLarge,
    continuation,
    digest,
    position,
)


MAX_GROUP_OFFSET = 100_000
HistoryCursor = Annotated[
    str, Field(pattern=r"^[0-9]{1,6}(?::[0-9a-f]{64}){2}:[0-9]{1,12}:[0-9]{1,12}$"),
]
HistoryLoader = Callable[[int, bool], Awaitable[AgentHistory]]


class HistoryRangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    offset_groups: int = Field(default=0, ge=0, le=MAX_GROUP_OFFSET, strict=True)
    limit_groups: int = Field(default=2, ge=1, le=4, strict=True)
    cursor: HistoryCursor | None = None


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


def _extend_revision(revision: str, history: AgentHistory, offset: int) -> str:
    return digest([
        revision, offset, history.source_range_hash, history.source_basis.model_dump(mode="json"),
        [message.model_dump(mode="json") for message in history.messages],
    ])


def _cursor_binding(query: str, offset: int, revision: str) -> str:
    return digest([query, offset, revision])


def _cursor(query: str, offset: int, revision: str, start: int, char: int = 0) -> str:
    signature = continuation(_cursor_binding(query, offset, revision), start, char)
    return f"{offset}:{revision}:{signature}"


async def history_page(
    load_range: HistoryLoader, *, thread_id: UUID, request: HistoryRangeInput, scope: str,
    fits: PageFits,
) -> HistoryRangeRead:
    origin = current = request.offset_groups
    query = digest([
        scope, str(thread_id), origin, request.limit_groups,
        "history-v2:groups-newest-first:messages-oldest-first",
    ])
    expected_revision = None
    start = char = 0
    if request.cursor is not None:
        group_offset, expected_revision, signed_position = request.cursor.split(":", 2)
        current = int(group_offset)
        if (
            str(current) != group_offset or not origin <= current <= MAX_GROUP_OFFSET
            or (current - origin) % request.limit_groups
        ):
            raise PageChanged
        # Authenticate the offset before letting it control database reads.
        start, char = position(signed_position, _cursor_binding(query, current, expected_revision))

    # There is no shared revision for historical source authorization. Reauthorize
    # the traversed windows one at a time under the existing tool timeout.
    revision = query
    for offset in range(origin, current, request.limit_groups):
        earlier = await load_range(offset, False)
        if earlier.scanned_turn_count != request.limit_groups:
            raise PageChanged
        revision = _extend_revision(revision, earlier, offset)
    history = await load_range(current, True)
    revision = _extend_revision(revision, history, current)
    if expected_revision is not None and not compare_digest(revision, expected_revision):
        raise PageChanged

    older = current + history.scanned_turn_count
    # Reserve the exact encoded cursor size while fitting the page. Read the older
    # window only if this page reaches the end of the current selection.
    next_range = None
    if current < older < history.total_completed_groups and older <= MAX_GROUP_OFFSET:
        if history.scanned_turn_count != request.limit_groups:
            raise PageChanged
        next_range = _cursor(query, older, revision, 0)
    result = _render_page(
        history, thread_id=thread_id, start=start, char=char, fits=fits,
        within_range=lambda index, offset: _cursor(query, current, revision, index, offset),
        next_range=next_range,
    )
    if next_range is not None and result.next_cursor == next_range:
        next_history = await load_range(older, False)
        if (
            next_history.total_completed_groups != history.total_completed_groups
            or next_history.audit.get("boundaries") != history.audit.get("boundaries")
        ):
            raise PageChanged
        next_revision = _extend_revision(revision, next_history, older)
        return result.model_copy(update={"next_cursor": _cursor(query, older, next_revision, 0)})
    return result


def _render_page(
    history: AgentHistory, *, thread_id: UUID, start: int, char: int, fits: PageFits,
    within_range: Callable[[int, int], str], next_range: str | None,
) -> HistoryRangeRead:
    messages = history.messages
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
    if len(evidence) != total or start >= max(total, 1) or (not total and char):
        raise PageChanged

    def page(end: int, fragment: HistoryFragment | None = None) -> HistoryRangeRead:
        following, offset = end, 0
        if fragment is not None and fragment.end < fragment.total_chars:
            following, offset = start, fragment.end
        next_cursor = within_range(following, offset) if following < total else next_range
        return HistoryRangeRead(
            thread_id=thread_id, messages=[] if fragment else list(messages[start:end]),
            fragment=fragment,
            selected_turn_ids=list(dict.fromkeys(key for key, _ in evidence[start:end])),
            source_range_hash=history.source_range_hash, source_evidence=history.audit,
            omitted_groups=history.window_omitted_groups, start_message=start, end_message=end,
            total_messages=total, has_more=next_cursor is not None, next_cursor=next_cursor,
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

    # The final fragment can change the cursor size, so try it before splitting.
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
