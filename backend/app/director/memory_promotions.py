"""Explicit promotion of a scoped conversation note into a project-wide rule."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.director.agent_sources import AgentSourceBasis
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.memory_intent import _root_key
from app.director.memory_records import (
    MAX_MEMORY_BYTES,
    MAX_RECORD_BYTES,
    DirectorMemoryRead,
    MemoryEntry,
    _hash,
    _json,
)
from app.director.memory_scope import MemoryFocus
from app.director.turn_models import DirectorTurn
from app.shared.errors import NotFoundError, ValidationAppError


@dataclass(frozen=True)
class _PromotionRow:
    actor_id: UUID
    entry: MemoryEntry


def filter_inherited(
    local: tuple[MemoryEntry, ...], inherited: list[MemoryEntry],
) -> tuple[list[MemoryEntry], frozenset[str]]:
    """Keep one copy of a quote and remember which local notes were promoted."""
    promoted = frozenset(
        item.promoted_item_id for item in (*local, *inherited)
        if item.stability == "promoted" and item.promoted_item_id
    )
    seen = {_root_key(root) for item in local for root in item.roots}
    kept: list[MemoryEntry] = []
    for item in inherited:
        roots = {_root_key(root) for root in item.roots}
        if roots & seen:
            continue
        kept.append(item)
        seen.update(roots)
    return kept, promoted


def _parse_promotions(raw: object) -> list[_PromotionRow]:
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return []
    rows: list[_PromotionRow] = []
    for row in raw["items"]:
        if not isinstance(row, dict) or not isinstance(row.get("entry"), dict):
            continue
        try:
            actor_id = UUID(str(row.get("actor_id")))
            entry = MemoryEntry.model_validate(row["entry"])
        except (TypeError, ValueError):
            continue
        if entry.id != _hash(entry.model_dump(mode="json", exclude={"id"})):
            continue
        if (
            entry.stability != "promoted"
            or entry.scope_type != "project"
            or entry.promoted_from is None
            or entry.promoted_item_id is None
        ):
            continue
        rows.append(_PromotionRow(actor_id=actor_id, entry=entry))
    return rows


async def read_promoted_entries(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID,
) -> list[MemoryEntry]:
    raw = await session.scalar(
        select(DirectorThread.memory_promotions).where(
            DirectorThread.project_id == project_id,
            DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == project_id,
        )
    )
    return [
        row.entry for row in _parse_promotions(raw)
        if row.actor_id == actor_id and row.entry.scope_entity_id == project_id
    ]


async def promotion_snapshot(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID,
) -> tuple[frozenset[str], str]:
    # Read only the unique, size-limited project row. Entry IDs bind the
    # validated content; the actor/project also bind an empty selection.
    entries = await read_promoted_entries(session, project_id=project_id, actor_id=actor_id)
    return (
        frozenset(item.promoted_item_id for item in entries if item.promoted_item_id),
        _hash({
            "project": str(project_id),
            "actor": str(actor_id),
            "entries": [item.id for item in entries],
        }),
    )


def _fits(entries: tuple[MemoryEntry, ...]) -> bool:
    return len(entries) <= 16 and len(_json([
        item.visible_note() for item in entries
    ]).encode()) <= MAX_MEMORY_BYTES


async def _thread_memory(
    session: AsyncSession, *, project: Project, actor_id: UUID, thread: DirectorThread,
) -> DirectorMemoryRead:
    from app.director.agent_memory import select_memory

    memory = await select_memory(
        session, project=project, actor_id=actor_id, thread_id=thread.id,
        scope_type=thread.scope_type, scope_entity_id=thread.scope_entity_id,
        model_resolution=None,
    )
    return DirectorMemoryRead(
        items=memory.public_items(),
        forgotten_in_last_update=memory.forgotten_in_last_update,
    )


async def promote_memory(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    thread_id: UUID, item_id: str,
) -> DirectorMemoryRead:
    from app.director.agent_memory import select_memory

    thread = await session.get(DirectorThread, thread_id)
    if thread is None or thread.project_id != project.id:
        raise NotFoundError("Director thread not found")
    selection = await select_memory(
        session, project=project, actor_id=actor_id, thread_id=thread.id,
        scope_type=thread.scope_type, scope_entity_id=thread.scope_entity_id,
        model_resolution=None,
    )
    item = next((entry for entry in selection.entries if entry.id == item_id), None)
    if item is None:
        raise NotFoundError(
            "Director memory note not found", details={"code": "MEMORY_NOTE_NOT_FOUND"},
        )
    if item.scope_type == "project" or item.stability == "promoted":
        return await _thread_memory(session, project=project, actor_id=actor_id, thread=thread)
    if not item.promotion_eligible or item.source_thread_id is None:
        raise ValidationAppError(
            "This note cannot be promoted to a project rule.",
            details={"code": "MEMORY_PROMOTION_UNAVAILABLE"},
        )
    for root in item.roots:
        source = await session.scalar(
            select(DirectorMessage).join(
                DirectorTurn, DirectorTurn.id == DirectorMessage.turn_id,
            ).where(
                DirectorMessage.id == root.message_id,
                DirectorMessage.turn_id == root.turn_id,
                DirectorMessage.project_id == project.id,
                DirectorMessage.thread_id == item.source_thread_id,
                DirectorMessage.role == "user",
                DirectorMessage.ordinal == 0,
                DirectorMessage.created_by == actor_id,
                DirectorTurn.project_id == project.id,
                DirectorTurn.actor_id == actor_id,
                DirectorTurn.thread_id == item.source_thread_id,
                DirectorTurn.status == "completed",
            )
        )
        if (
            source is None
            or _hash(source.content) != root.content_hash
            or source.content[root.start:root.start + len(root.quote)] != root.quote
        ):
            raise ValidationAppError(
                "This note cannot be promoted to a project rule.",
                details={"code": "MEMORY_PROMOTION_UNAVAILABLE"},
            )
    project_thread = await session.scalar(
        select(DirectorThread).where(
            DirectorThread.project_id == project.id,
            DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == project.id,
        ).with_for_update()
    )
    if project_thread is None:
        project_thread = DirectorThread(
            project_id=project.id, scope_type="project", scope_entity_id=project.id,
            created_by=actor_id, title="Director", memory_promotions={},
        )
        session.add(project_thread)
        await session.flush()
    rows = _parse_promotions(project_thread.memory_promotions)
    own_rows = [row for row in rows if row.actor_id == actor_id]
    if any(row.entry.promoted_item_id == item.id for row in own_rows):
        return await _thread_memory(session, project=project, actor_id=actor_id, thread=thread)
    project_memory = await select_memory(
        session, project=project, actor_id=actor_id, thread_id=project_thread.id,
        scope_type="project", scope_entity_id=project.id, model_resolution=None,
        focus=MemoryFocus(path={"project": project.id}),
    )
    raw = {
        "kind": item.kind,
        "roots": [root.model_dump(mode="json") for root in item.roots],
        "scope_type": "project",
        "scope_entity_id": str(project.id),
        "source_thread_id": str(item.source_thread_id),
        "producer_invocation_id": str(item.producer_invocation_id),
        "producer_turn_id": str(item.producer_turn_id),
        "observed_versions": {f"project:{project.id}": project.version},
        "profile_version": None,
        "sources": AgentSourceBasis().model_dump(mode="json"),
        "independent_of_profile": True,
        "stability": "promoted",
        "promoted_from": str(item.source_thread_id),
        "promoted_item_id": item.id,
    }
    entry = MemoryEntry.model_validate({"id": _hash(raw), **raw})
    if not _fits((*project_memory.entries, entry)):
        raise ValidationAppError(
            "The project memory is full; remove another rule before promoting this note.",
            details={"code": "MEMORY_BUDGET_EXCEEDED"},
        )
    rows.append(_PromotionRow(actor_id=actor_id, entry=entry))
    payload = {
        "version": 1,
        "items": [
            {"actor_id": str(row.actor_id), "entry": row.entry.model_dump(mode="json")}
            for row in rows
        ],
    }
    if len(_json(payload).encode()) > MAX_RECORD_BYTES:
        raise ValidationAppError(
            "The project memory is full; remove another rule before promoting this note.",
            details={"code": "MEMORY_BUDGET_EXCEEDED"},
        )
    project_thread.memory_promotions = payload
    await session.flush()
    return await _thread_memory(session, project=project, actor_id=actor_id, thread=thread)


async def withdraw_promotion(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    thread_id: UUID, item_id: str,
) -> DirectorMemoryRead:
    thread = await session.get(DirectorThread, thread_id)
    if thread is None or thread.project_id != project.id:
        raise NotFoundError("Director thread not found")
    project_thread = await session.scalar(
        select(DirectorThread).where(
            DirectorThread.project_id == project.id,
            DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == project.id,
        ).with_for_update()
    )
    if project_thread is not None:
        rows = _parse_promotions(project_thread.memory_promotions)
        kept = [
            row for row in rows
            if not (
                row.actor_id == actor_id
                and (row.entry.id == item_id or row.entry.promoted_item_id == item_id)
            )
        ]
        if len(kept) != len(rows):
            project_thread.memory_promotions = {
                "version": 1,
                "items": [
                    {"actor_id": str(row.actor_id),
                     "entry": row.entry.model_dump(mode="json")}
                    for row in kept
                ],
            }
            await session.flush()
    return await _thread_memory(session, project=project, actor_id=actor_id, thread=thread)
