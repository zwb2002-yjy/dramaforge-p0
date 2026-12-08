"""Worker-side adoption of one durably accepted Agent Turn.

The HTTP acceptance owns only durable facts. This module is the single
execution owner: it resolves the persisted project scope, opens the scoped
checkpoint store and asks the Agent service to adopt (compare-and-set) the
queued Turn. It never resumes an interrupted execution and never submits a
second text request for the same Turn.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AsyncExitStack
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.work_scopes import resolve_agent_turn_scope
from app.config import Settings, get_settings
from app.contracts.director_model_tools import ModelToolsPort
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import ProductionFilmPort
from app.director.agent_service import DirectorAgentService
from app.director.runtime.checkpoint import scoped_checkpointer
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope

ACCEPTED_STATUSES = frozenset({"queued"})


async def execute_accepted_agent_turn(
    factory: Callable[[], AsyncSession],
    *,
    turn_id: UUID,
    settings: Settings | None = None,
    model_tools: ModelToolsPort | None = None,
    film_production_factory: Callable[[AsyncSession], ProductionFilmPort] | None = None,
    run_production_factory: Callable[[AsyncSession], ProductionRunPort] | None = None,
) -> dict[str, object]:
    """Execute one accepted Turn, or report why it is not this worker's to run."""

    async with factory() as session:
        scope = await resolve_agent_turn_scope(session, turn_id=turn_id)
    if scope is None:
        return {"status": "missing", "turn_id": str(turn_id)}
    service = DirectorAgentService(
        factory,
        actor_id=scope.user_id,
        workspace_id=scope.workspace_id,
        project_id=scope.project_id,
        model_tools=model_tools,
        film_production_factory=film_production_factory,
        run_production_factory=run_production_factory,
    )
    current = await service.read_turn(turn_id)
    if current.status not in ACCEPTED_STATUSES:
        # A terminal Turn is a receipt; a thinking Turn belongs to another owner.
        return {"status": current.status, "turn_id": str(turn_id)}
    resolved = settings or get_settings()
    async with AsyncExitStack() as stack:
        checkpointer = await stack.enter_async_context(
            scoped_checkpointer(resolved, project_id=scope.project_id),
        )
        stream = None
        if resolved.app_env != "test":
            redis = await stack.enter_async_context(Redis.from_url(
                resolved.redis_url, decode_responses=True, socket_connect_timeout=1,
            ))
            stream = TurnStreamEmitter(
                redis,
                TurnStreamScope(scope.workspace_id, scope.project_id, scope.user_id, turn_id),
            )
        try:
            result = await service.execute_queued(
                turn_id, checkpointer=checkpointer, settings=resolved, stream=stream,
            )
        finally:
            if stream is not None:
                await stream.notify_changed()
    return {
        "status": result.status,
        "turn_id": str(result.turn_id),
        "transport_status": result.transport_status,
        "stop_reason": result.stop_reason,
    }


__all__ = ["execute_accepted_agent_turn"]
