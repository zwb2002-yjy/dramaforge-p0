"""Bounded parent-conversation search that returns advisory hits with exact origins."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.agent_read_service import AgentReadService
from app.director.agent_history import (
    AgentHistory,
    AgentHistoryInvalid,
    HistorySearchHit,
    HistorySearchInput,
    ancestor_search_threads,
)
from app.director.assistant_models import DirectorThread
from app.director.memory_records import MemorySelection
from app.director.memory_scope import resolve_focus
from app.shared.errors import AppError

AncestorLoader = Callable[[DirectorThread, MemorySelection], Awaitable[AgentHistory]]


async def include_ancestor_hits(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    current_thread_id: UUID, search: HistorySearchInput, history: AgentHistory,
    load_history: AncestorLoader,
) -> AgentHistory:
    """Search parent project/scene threads after the current conversation."""
    from app.director.agent_memory import select_memory

    current = await session.get(DirectorThread, current_thread_id)
    if current is None or current.project_id != project.id:
        return history
    ancestor_hits: list[HistorySearchHit] = []
    reader = AgentReadService(
        session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
    )
    for ancestor in await ancestor_search_threads(
        session, project_id=project.id, thread=current,
    ):
        try:
            focus = await resolve_focus(
                reader, project_id=project.id, scope_type=ancestor.scope_type,
                scope_entity_id=ancestor.scope_entity_id,
            )
            ancestor_memory = await select_memory(
                session, project=project, actor_id=actor_id, thread_id=ancestor.id,
                scope_type=ancestor.scope_type, scope_entity_id=ancestor.scope_entity_id,
                model_resolution=None, focus=focus,
            )
        except AppError:
            continue
        if (ancestor_memory.history_closed
                or ancestor_memory.invalidated_reasons.get("record")):
            continue
        try:
            ancestor_history = await load_history(ancestor, ancestor_memory)
        except AgentHistoryInvalid:
            continue
        ancestor_hits.extend(ancestor_history.search_hits)
    if not ancestor_hits:
        return history
    seen = {hit.message_id for hit in history.search_hits}
    merged = list(history.search_hits)
    for hit in sorted(ancestor_hits, key=lambda item: item.at, reverse=True):
        if len(merged) >= search.limit:
            break
        if hit.message_id in seen:
            continue
        merged.append(hit)
        seen.add(hit.message_id)
    return replace(history, search_hits=tuple(merged))
