"""Resolve a discussion's focus against the project before choosing any memory."""

from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.agent_read_service import AgentReadService
from app.director.agent_contracts import AgentUIContext
from app.director.assistant_models import DirectorThread
from app.shared.errors import ValidationAppError

Scope = Literal["project", "episode", "scene", "shot"]
LEVELS: tuple[Scope, ...] = ("project", "episode", "scene", "shot")
_MARKERS: dict[Scope, str] = {
    "project": r"全片|整部|全剧|所有[场镜集]|整个项目|全项目|throughout the film|project.wide",
    "episode": r"本集|这[一]?集|当前集|this episode",
    "scene": r"本场|这[一]?场|当前场|this scene",
    "shot": r"本镜|这[一]?镜|此镜|这个镜头|当前镜头|this shot",
}


class MemoryFocus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: dict[Scope, UUID]
    numbers: dict[Scope, int] = Field(default_factory=dict)
    requested: Scope | None = None
    ambiguous: bool = False

    @property
    def leaf(self) -> Scope:
        return next(level for level in reversed(LEVELS) if level in self.path)

    def target(self, text: str, *, explicit_only: bool = False) -> Scope | None:
        if self.requested:
            return self.requested
        named = {key for key, pattern in _MARKERS.items() if re.search(pattern, text, re.I)}
        units: dict[str, Scope] = {"集": "episode", "场": "scene", "镜": "shot"}
        for number, unit in re.findall(r"第\s*(\d+)\s*([集场镜])", text):
            level = units[unit]
            if self.numbers.get(level) != int(number):
                return None
            named.add(level)
        if len(named) > 1:
            return None
        if named:
            return next(iter(named))
        if self.ambiguous or explicit_only:
            return None
        return self.leaf

    async def ancestor_threads(
        self, session: AsyncSession, *, thread_scope: str,
    ) -> list[DirectorThread]:
        if thread_scope == "project":
            return []
        kinds = ("project", "scene") if thread_scope == "shot" else ("project",)
        rows = await session.scalars(select(DirectorThread).where(
            DirectorThread.project_id == self.path["project"],
            DirectorThread.scope_type.in_(kinds),
            DirectorThread.scope_entity_id.in_(list(self.path.values())),
        ).order_by(DirectorThread.scope_type))
        allowed = {(kind, self.path[kind]) for kind in self.path if kind in kinds}
        return [row for row in rows if (row.scope_type, row.scope_entity_id) in allowed]


async def resolve_focus(
    reader: AgentReadService, *, project_id: UUID, scope_type: str, scope_entity_id: UUID,
    ui: AgentUIContext | None = None, requested: Scope | None = None,
) -> MemoryFocus:
    path: dict[Scope, UUID] = {"project": project_id}
    numbers: dict[Scope, int] = {}
    refs = ui.selected_refs if ui else []
    shots = {ref.id for ref in refs if ref.kind == "shot"}
    scenes = {ref.id for ref in refs if ref.kind == "scene"}
    if scope_type == "shot":
        shots.add(scope_entity_id)
    if scope_type == "scene":
        scenes.add(scope_entity_id)
    episode_id = ui.episode_id if ui else None
    if len(shots) == 1:
        shot = await reader.shot(next(iter(shots)))
        path["shot"], numbers["shot"] = shot.id, shot.shot_number
        if scenes and shot.scene_id not in scenes:
            raise ValidationAppError("镜头不属于当前场次，请重新选择。")
        scenes.add(shot.scene_id)
    if len(scenes) == 1:
        scene = await reader.scene(next(iter(scenes)))
        path["scene"], numbers["scene"] = scene.id, scene.scene_number
        if episode_id and episode_id != scene.episode_id:
            raise ValidationAppError("场次不属于当前集，请重新选择。")
        episode_id = scene.episode_id
    if episode_id:
        episode = await reader.episode(episode_id)
        path["episode"], numbers["episode"] = episode.id, episode.episode_number
    ambiguous = len(shots) > 1 or len(scenes) > 1
    if ambiguous:
        path.pop("shot", None)
        numbers.pop("shot", None)
    if requested and (requested not in path or LEVELS.index(requested) < LEVELS.index(scope_type)):
        raise ValidationAppError("请在对应对话中选择唯一的记忆对象。")
    return MemoryFocus(path=path, numbers=numbers, requested=requested, ambiguous=ambiguous)
