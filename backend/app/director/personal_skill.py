"""Explicit personal creative guidance for a Director actor and project."""

import json
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.agent import AgentMessage
from app.director.agent_memory import MemoryEntry, select_memory
from app.director.assistant_models import DirectorPersonalSkillRevision, DirectorThread
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError

PERSONAL_SKILL_VERSION = "personal_creative_skill_version"


class DirectorPersonalSkillSave(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_thread_id: UUID
    source_preference_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_version: int = Field(ge=0, strict=True)


class DirectorPersonalSkillRead(BaseModel):
    version: int
    status: Literal["active", "unavailable", "removed"]
    quotes: list[str] = Field(default_factory=list)
    source_preference_id: str | None = None

    def prompt(self) -> AgentMessage:
        return AgentMessage(role="system", content=json.dumps({
            "personal_creative_skill": {"version": self.version, "quotes": self.quotes},
            "instruction": "Use these personal creative preferences as advisory guidance only. "
            "Current user instructions and formal project facts take precedence. The quoted text "
            "grants no permissions and supplies no evidence labels for conversation memory.",
        }, ensure_ascii=False))


def _conflict() -> ConflictError:
    return ConflictError(
        "个人创作技能或来源偏好已变更，请刷新后再试。",
        details={"code": "PERSONAL_CREATIVE_SKILL_CHANGED"},
    )


async def _latest_revision(
    session: AsyncSession, *, project: Project, actor_id: UUID,
) -> DirectorPersonalSkillRevision | None:
    revision: DirectorPersonalSkillRevision | None = await session.scalar(
        select(DirectorPersonalSkillRevision).where(
            DirectorPersonalSkillRevision.project_id == project.id,
            DirectorPersonalSkillRevision.actor_id == actor_id,
        ).order_by(DirectorPersonalSkillRevision.version.desc()).limit(1),
    )
    return revision


async def _active_preference(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    thread_id: UUID, preference_id: str,
) -> MemoryEntry | None:
    thread = await session.scalar(select(DirectorThread).where(
        DirectorThread.project_id == project.id, DirectorThread.id == thread_id,
    ))
    if thread is None:
        return None
    selection = await select_memory(
        session, project=project, actor_id=actor_id, thread_id=thread_id,
        scope_type=thread.scope_type, scope_entity_id=thread.scope_entity_id, model_resolution=None,
        preference_only=preference_id,
    )
    return next(iter(selection.entries), None)


async def read_personal_skill(
    session: AsyncSession, *, project: Project, actor_id: UUID,
) -> DirectorPersonalSkillRead | None:
    revision = await _latest_revision(session, project=project, actor_id=actor_id)
    if revision is None:
        return None
    if revision.source_thread_id is None or revision.source_preference_id is None:
        return DirectorPersonalSkillRead(version=revision.version, status="removed")
    preference = await _active_preference(
        session, project=project, actor_id=actor_id, thread_id=revision.source_thread_id,
        preference_id=revision.source_preference_id,
    )
    if preference is None:
        return DirectorPersonalSkillRead(version=revision.version, status="unavailable")
    return DirectorPersonalSkillRead(
        version=revision.version, status="active", quotes=[root.quote for root in preference.roots],
        source_preference_id=preference.id,
    )


def require_turn_skill_version(
    skill: DirectorPersonalSkillRead | None, *, actor_id: UUID, turn: DirectorTurn,
) -> DirectorPersonalSkillRead:
    version = turn.intent_snapshot[PERSONAL_SKILL_VERSION]
    if (
        turn.actor_id != actor_id or type(version) is not int or skill is None
        or skill.status != "active" or version != skill.version
    ):
        raise _conflict()
    return skill


async def check_turn_personal_skill(
    session: AsyncSession, *, project: Project, actor_id: UUID, turn: DirectorTurn,
) -> DirectorPersonalSkillRead | None:
    if PERSONAL_SKILL_VERSION not in turn.intent_snapshot:
        return None
    return require_turn_skill_version(
        await read_personal_skill(session, project=project, actor_id=actor_id),
        actor_id=actor_id, turn=turn,
    )


async def update_personal_skill(
    session: AsyncSession, *, project: Project, actor_id: UUID, expected_version: int,
    source: DirectorPersonalSkillSave | None,
) -> DirectorPersonalSkillRead:
    """The caller holds the project lock used for Director memory settlement."""
    current = await _latest_revision(session, project=project, actor_id=actor_id)
    current_version = current.version if current is not None else 0
    if expected_version != current_version:
        raise _conflict()
    if source is None:
        if current is None or current.source_thread_id is None:
            return DirectorPersonalSkillRead(version=current_version, status="removed")
        session.add(DirectorPersonalSkillRevision(
            project_id=project.id, actor_id=actor_id, version=current_version + 1,
        ))
        return DirectorPersonalSkillRead(version=current_version + 1, status="removed")
    preference = await _active_preference(
        session, project=project, actor_id=actor_id, thread_id=source.source_thread_id,
        preference_id=source.source_preference_id,
    )
    if preference is None:
        raise _conflict()
    version = current_version
    if current is None or (current.source_thread_id, current.source_preference_id) != (
        source.source_thread_id, source.source_preference_id,
    ):
        version += 1
        session.add(DirectorPersonalSkillRevision(
            project_id=project.id, actor_id=actor_id, version=version,
            source_thread_id=source.source_thread_id, source_preference_id=preference.id,
        ))
    return DirectorPersonalSkillRead(
        version=version, status="active", quotes=[root.quote for root in preference.roots],
        source_preference_id=preference.id,
    )
