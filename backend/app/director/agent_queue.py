"""Release a durably deferred Agent Turn after its same-thread predecessor."""

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.director.assistant_models import DirectorMessage
from app.director.turn_models import DirectorTurn
from app.events.service import EventService

ACCEPTED_EVENT_TOPIC = "director.turn.accepted"
WAITING_PREDECESSOR = "waiting_predecessor"
READY_DEFERRED = "director_worker_deferred"


async def enqueue_agent_turn(
    session: AsyncSession,
    turn: DirectorTurn,
    message: DirectorMessage,
) -> None:
    await EventService(session).append_with_outbox(
        project_id=turn.project_id,
        actor_id=turn.actor_id,
        aggregate_type="director_turn",
        aggregate_id=turn.id,
        event_type=ACCEPTED_EVENT_TOPIC,
        topic=ACCEPTED_EVENT_TOPIC,
        payload={
            "turn_id": str(turn.id),
            "thread_id": str(turn.thread_id),
            "user_message_id": str(message.id),
            "project_id": str(turn.project_id),
            "request_key": turn.request_key,
            "accepted_revision": 1,
        },
    )


async def release_agent_successor(session: AsyncSession, predecessor: DirectorTurn) -> bool:
    """Idempotently append the original accepted event when its prerequisite is terminal."""
    if predecessor.status not in {"completed", "failed", "cancelled", "stale"}:
        return False
    await session.flush()
    scope = (
        DirectorTurn.project_id == predecessor.project_id,
        DirectorTurn.workspace_id == predecessor.workspace_id,
        DirectorTurn.actor_id == predecessor.actor_id,
        DirectorTurn.thread_id == predecessor.thread_id,
        DirectorTurn.turn_kind == "agent",
    )
    active = await session.scalar(
        select(DirectorTurn.id)
        .where(
            *scope,
            DirectorTurn.status.in_(("queued", "thinking")),
            or_(
                DirectorTurn.wait_reason.is_(None), DirectorTurn.wait_reason != WAITING_PREDECESSOR
            ),
        )
        .limit(1)
    )
    if active is not None:
        return False

    # The queue can contain a cancelled middle Turn. Select an eligible
    # successor by its own persisted prerequisite, even on a later wake-up.
    # UUIDs render with hyphens in PostgreSQL and without them in SQLite.
    prerequisite = aliased(DirectorTurn)
    recorded = DirectorTurn.intent_snapshot["predecessor_turn_id"].as_string()
    prerequisite_finished = (
        select(prerequisite.id)
        .where(
            func.replace(cast(prerequisite.id, String), "-", "")
            == func.replace(recorded, "-", ""),
            prerequisite.project_id == predecessor.project_id,
            prerequisite.workspace_id == predecessor.workspace_id,
            prerequisite.actor_id == predecessor.actor_id,
            prerequisite.thread_id == predecessor.thread_id,
            prerequisite.turn_kind == "agent",
            prerequisite.status.in_(("completed", "failed", "cancelled", "stale")),
        )
        .correlate(DirectorTurn)
        .exists()
    )
    successor = await session.scalar(
        select(DirectorTurn)
        .where(
            *scope,
            DirectorTurn.status == "queued",
            DirectorTurn.wait_reason == WAITING_PREDECESSOR,
            prerequisite_finished,
        )
        .order_by(DirectorTurn.created_at, DirectorTurn.id)
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if successor is None:
        return False
    message = await session.scalar(
        select(DirectorMessage).where(
            DirectorMessage.project_id == successor.project_id,
            DirectorMessage.thread_id == successor.thread_id,
            DirectorMessage.turn_id == successor.id,
            DirectorMessage.role == "user",
            DirectorMessage.ordinal == 0,
        )
    )
    if message is None:
        raise RuntimeError("Deferred Agent Turn has no accepted user message")
    successor.wait_reason = READY_DEFERRED
    successor.revision += 1
    await enqueue_agent_turn(session, successor, message)
    return True
