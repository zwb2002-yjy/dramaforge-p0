"""Durable user instructions admitted to a single running Director turn."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.agent import AgentMessage
from app.director.assistant_models import DirectorInterjection, DirectorMessage
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError

MAX_INTERJECTIONS = 8
MAX_INTERJECTION_BYTES = 12_000
ACCEPTING_STATUSES = frozenset({"queued", "thinking"})


class DirectorInterjectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    thread_id: UUID
    request_key: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=4000)


class DirectorInterjectionRead(BaseModel):
    turn_id: UUID
    message_id: UUID
    sequence: int
    consumed: bool


def require_interjection_scope(
    turn: DirectorTurn, *, workspace_id: UUID, actor_id: UUID, thread_id: UUID,
) -> None:
    if (
        turn.thread_id != thread_id or turn.workspace_id != workspace_id
        or turn.actor_id != actor_id
    ):
        raise NotFoundError("Director Agent turn not found")


async def _rows(
    session: AsyncSession, turn: DirectorTurn, *, after: int = 0,
) -> list[tuple[DirectorInterjection, DirectorMessage]]:
    rows = await session.execute(
        select(DirectorInterjection, DirectorMessage)
        .join(DirectorMessage, DirectorInterjection.message_id == DirectorMessage.id)
        .where(
            DirectorInterjection.project_id == turn.project_id,
            DirectorInterjection.turn_id == turn.id,
            DirectorInterjection.sequence > after,
            DirectorMessage.project_id == turn.project_id,
            DirectorMessage.turn_id == turn.id,
            DirectorMessage.thread_id == turn.thread_id,
            DirectorMessage.role == "user",
        )
        .order_by(DirectorInterjection.sequence)
    )
    return list(rows.tuples())


async def enqueue_interjection(
    session: AsyncSession, turn: DirectorTurn, body: DirectorInterjectionBody,
) -> DirectorInterjectionRead:
    """The caller owns the turn row lock and its write authorization."""
    rows = await _rows(session, turn)
    for command, message in rows:
        if command.request_key == body.request_key:
            if message.content != body.content:
                raise ConflictError(
                    "Interjection request key was reused with different content",
                    details={"code": "DIRECTOR_INTERJECTION_KEY_REUSED"},
                )
            return DirectorInterjectionRead(
                turn_id=turn.id, message_id=message.id, sequence=command.sequence,
                consumed=command.consumed_at is not None,
            )
    if (
        turn.status not in ACCEPTING_STATUSES or turn.stop_requested_at is not None
        or turn.interjections_closed_at is not None
    ):
        raise ConflictError(
            "This Director turn has closed to new instructions",
            details={"code": "DIRECTOR_INTERJECTION_CLOSED"},
        )
    total_bytes = sum(len(message.content.encode()) for _, message in rows)
    if (
        len(rows) >= MAX_INTERJECTIONS
        or total_bytes + len(body.content.encode()) > MAX_INTERJECTION_BYTES
    ):
        raise ConflictError(
            "This Director turn has reached its interjection capacity",
            details={"code": "DIRECTOR_INTERJECTION_LIMIT"},
        )

    assert turn.thread_id is not None
    sequence = len(rows) + 1
    message = DirectorMessage(
        id=uuid4(), thread_id=turn.thread_id, project_id=turn.project_id, turn_id=turn.id,
        ordinal=sequence + 1, role="user", content=body.content, created_by=turn.actor_id,
        created_at=datetime.now(UTC),
    )
    session.add(message)
    await session.flush()
    session.add(DirectorInterjection(
        turn_id=turn.id, project_id=turn.project_id, message_id=message.id,
        request_key=body.request_key, sequence=sequence,
    ))
    return DirectorInterjectionRead(
        turn_id=turn.id, message_id=message.id, sequence=sequence, consumed=False,
    )


async def consume_interjections(
    session: AsyncSession, turn: DirectorTurn, *, after: int, close_if_empty: bool,
) -> tuple[int, list[AgentMessage]]:
    """Consume the next FIFO prefix under the same turn lock used by enqueue.

    The graph checkpoint's sequence is the acknowledgement. A crash after the
    database transaction may leave consumption recorded ahead of the checkpoint.
    A worker rebuilt from that checkpoint receives those commands again.
    """
    rows = await _rows(session, turn, after=after)
    now = datetime.now(UTC)
    if not rows and close_if_empty and turn.interjections_closed_at is None:
        turn.interjections_closed_at = now
    messages = []
    for command, message in rows:
        if command.consumed_at is None:
            command.consumed_at = now
        after = command.sequence
        messages.append(AgentMessage(role="user", content=message.content))
    return after, messages
