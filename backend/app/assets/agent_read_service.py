"""Authorized, bounded story reads used by the Director's read-only tools."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import ColumnElement, Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import ProjectAccessGuard
from app.access.models import Project, User
from app.assets.asset_card_service import AssetCardReadService
from app.assets.models import Asset, Episode, Scene, Shot
from app.shared.errors import NotFoundError


class AgentReadService:
    """Own project authorization and bounded queries; never write domain rows."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor_id: UUID,
        workspace_id: UUID,
        project_id: UUID,
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        self._workspace_id = workspace_id
        self._project_id = project_id

    async def project(self) -> Project:
        return await ProjectAccessGuard(self._session).project(
            self._project_id,
            self._actor_id,
            workspace_id=self._workspace_id,
        )

    async def scenes(self, *, limit: int, offset: int) -> list[Scene]:
        await self.project()
        rows = await self._session.scalars(
            select(Scene)
            .join(Episode, Episode.id == Scene.episode_id)
            .where(Episode.project_id == self._project_id)
            .order_by(Episode.episode_number, Scene.scene_number, Scene.id)
            .offset(offset)
            .limit(limit)
        )
        return list(rows)

    async def episode(self, episode_id: UUID) -> Episode:
        return await self._episode(Episode.id == episode_id)

    async def episode_by_number(self, number: int) -> Episode:
        return await self._episode(Episode.episode_number == number)

    async def _episode(self, identity: ColumnElement[bool]) -> Episode:
        await self.project()
        row = await self._session.scalar(select(Episode).where(
            identity, Episode.project_id == self._project_id,
        ))
        if row is None:
            raise NotFoundError("episode not found")
        return row

    async def scene(self, scene_id: UUID) -> Scene:
        await self.project()
        row = await self._session.scalar(
            select(Scene)
            .join(Episode, Episode.id == Scene.episode_id)
            .where(Scene.id == scene_id, Episode.project_id == self._project_id)
        )
        if row is None:
            raise NotFoundError("scene not found")
        return row

    async def shots(self, *, scene_id: UUID, limit: int, offset: int) -> list[Shot]:
        await self.scene(scene_id)
        rows = await self._session.scalars(
            select(Shot)
            .where(Shot.project_id == self._project_id, Shot.scene_id == scene_id)
            .order_by(Shot.sort_order, Shot.shot_number, Shot.id)
            .offset(offset)
            .limit(limit)
        )
        return list(rows)

    async def shot(self, shot_id: UUID) -> Shot:
        await self.project()
        row = await self._session.scalar(
            select(Shot).where(
                Shot.id == shot_id,
                Shot.project_id == self._project_id,
            )
        )
        if row is None:
            raise NotFoundError("shot not found")
        return row

    def _visible_assets(self) -> Select[tuple[Asset]]:
        return select(Asset).where(
            Asset.project_id == self._project_id, Asset.status != "recycled", Asset.allow_ai,
        )

    async def assets(self, *, limit: int, offset: int) -> list[Asset]:
        await self.project()
        rows = await self._session.scalars(
            self._visible_assets()
            .order_by(Asset.kind, Asset.name, Asset.id)
            .offset(offset)
            .limit(limit)
        )
        return list(rows)

    async def visible_asset_version(self, asset_id: UUID) -> int | None:
        await self.project()
        return await self._session.scalar(
            self._visible_assets().where(Asset.id == asset_id).with_only_columns(Asset.version),
        )

    async def asset_is_visible(self, asset_id: UUID) -> bool:
        return await self.visible_asset_version(asset_id) is not None

    async def asset(self, asset_id: UUID) -> dict[str, object]:
        if not await self.asset_is_visible(asset_id):
            raise NotFoundError("asset not found")
        actor = await self._session.get(User, self._actor_id)
        if actor is None:
            raise NotFoundError("actor not found")
        return await AssetCardReadService(self._session).read_card(
            project_id=self._project_id,
            asset_id=asset_id,
            actor=actor,
        )
