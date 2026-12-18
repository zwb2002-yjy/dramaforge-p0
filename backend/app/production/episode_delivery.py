"""Per-episode delivery orchestration (I9-02).

A serial project delivers one film per episode. This service reports, per episode,
whether a delivery can start (an episode-scoped edit session must exist) and then
freezes an export plus its render run for each ready episode. It never creates an
implicit session: an episode without one is reported as blocked instead of being
silently shipped as a project-wide film.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import Episode
from app.contracts.render_context import ManualRenderContextResolver
from app.delivery.models import Export
from app.editing.models import EditSession
from app.execution.models import NodeRun
from app.production.edit_session_render import create_edit_session_render
from app.production.session_exports import SessionExports
from app.shared.errors import AppError

DeliveryStatus = Literal["planned", "blocked", "started", "completed"]


def _rejection_code(exc: AppError) -> str:
    """Surface the rejection code, never a stack message, in a blocked item."""
    code = exc.details.get("code") if isinstance(exc.details, dict) else None
    return str(code or exc.code)


@dataclass(frozen=True)
class EpisodeDeliveryItem:
    episode_id: UUID
    episode_number: int
    session_id: UUID | None
    session_version: int | None
    export_id: UUID | None
    node_run_id: UUID | None
    status: DeliveryStatus
    blockers: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "episode_id": str(self.episode_id),
            "episode_number": self.episode_number,
            "session_id": str(self.session_id) if self.session_id else None,
            "session_version": self.session_version,
            "export_id": str(self.export_id) if self.export_id else None,
            "node_run_id": str(self.node_run_id) if self.node_run_id else None,
            "status": self.status,
            "blockers": list(self.blockers),
        }


def _episode_key(item: EpisodeDeliveryItem) -> str:
    return f"episode-delivery:{item.episode_id}:{item.session_id}:{item.session_version}"


def _with_run(item: EpisodeDeliveryItem, export: Export, run: NodeRun) -> EpisodeDeliveryItem:
    if run.status in {"failed", "cancelled", "cancel_requested"}:
        return replace(
            item,
            export_id=export.id,
            node_run_id=run.id,
            status="blocked",
            blockers=(run.error_code or "DELIVERY_RENDER_UNAVAILABLE",),
        )
    delivered = export.status == "completed" and export.result_artifact_id is not None
    if run.status in {"completed", "cached", "completed_after_cancel"} and not delivered:
        return replace(
            item,
            export_id=export.id,
            node_run_id=run.id,
            status="blocked",
            blockers=("DELIVERY_RESULT_MISMATCH",),
        )
    return replace(
        item,
        export_id=export.id,
        node_run_id=run.id,
        status="completed" if delivered else "started",
    )


class EpisodeDeliveryService:
    """Caller owns the transaction and has already verified project ownership."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _episodes(self, project_id: UUID) -> list[Episode]:
        return list(
            (
                await self._session.scalars(
                    select(Episode)
                    .where(Episode.project_id == project_id)
                    .order_by(Episode.episode_number, Episode.id)
                )
            ).all()
        )

    async def _session_for_episode(
        self, *, project_id: UUID, episode_id: UUID
    ) -> EditSession | None:
        session_row = await self._session.scalar(
            select(EditSession)
            .where(
                EditSession.project_id == project_id,
                EditSession.episode_id == episode_id,
            )
            .order_by(EditSession.updated_at.desc(), EditSession.id.desc())
            .limit(1)
        )
        return session_row if isinstance(session_row, EditSession) else None

    async def plan(self, *, project_id: UUID, format: str = "mp4") -> list[EpisodeDeliveryItem]:
        """Report what can be delivered per episode, without writing anything."""
        items: list[EpisodeDeliveryItem] = []
        for episode in await self._episodes(project_id):
            session_row = await self._session_for_episode(
                project_id=project_id, episode_id=episode.id
            )
            if session_row is None:
                items.append(
                    EpisodeDeliveryItem(
                        episode_id=episode.id,
                        episode_number=episode.episode_number,
                        session_id=None,
                        session_version=None,
                        export_id=None,
                        node_run_id=None,
                        status="blocked",
                        blockers=("DELIVERY_SESSION_MISSING",),
                    )
                )
                continue
            items.append(
                EpisodeDeliveryItem(
                    episode_id=episode.id,
                    episode_number=episode.episode_number,
                    session_id=session_row.id,
                    session_version=session_row.version,
                    export_id=None,
                    node_run_id=None,
                    status="planned",
                    blockers=(),
                )
            )
        return await self.with_render_progress(items, project_id=project_id, format=format)

    async def with_render_progress(
        self, items: list[EpisodeDeliveryItem], *, project_id: UUID, format: str = "mp4"
    ) -> list[EpisodeDeliveryItem]:
        keys = [_episode_key(item) for item in items if item.session_id is not None]
        receipts = {
            receipt.idempotency_key: (receipt, run)
            for receipt, run in await self._session.execute(
                select(Export, NodeRun)
                .join(NodeRun, NodeRun.id == Export.render_node_run_id)
                .where(
                    Export.idempotency_key.in_(keys),
                    Export.project_id == project_id,
                    NodeRun.project_id == project_id,
                    Export.format == format,
                )
            )
        }
        return [
            _with_run(item, *receipts[_episode_key(item)])
            if item.status != "completed" and _episode_key(item) in receipts
            else item
            for item in items
        ]

    async def start(
        self,
        *,
        project: Project,
        actor_id: UUID,
        resolve_context: ManualRenderContextResolver,
        format: str = "mp4",
    ) -> list[EpisodeDeliveryItem]:
        """Freeze one export and one render run for every ready episode.

        A failing episode must not abort the batch: it is reported as blocked with
        the rejection code while the remaining episodes are still started.
        """
        exports = SessionExports(self._session)
        started: list[EpisodeDeliveryItem] = []
        for item in await self.plan(project_id=project.id, format=format):
            if item.session_id is None:
                started.append(item)
                continue
            try:
                async with self._session.begin_nested():
                    result = await self._start_one(
                        project=project,
                        item=item,
                        exports=exports,
                        actor_id=actor_id,
                        resolve_context=resolve_context,
                        format=format,
                    )
                started.append(result)
            except AppError as exc:
                started.append(
                    EpisodeDeliveryItem(
                        episode_id=item.episode_id,
                        episode_number=item.episode_number,
                        session_id=item.session_id,
                        session_version=item.session_version,
                        export_id=item.export_id,
                        node_run_id=item.node_run_id,
                        status="blocked",
                        blockers=(_rejection_code(exc),),
                    )
                )
        return started

    async def _start_one(
        self,
        *,
        project: Project,
        item: EpisodeDeliveryItem,
        exports: SessionExports,
        actor_id: UUID,
        resolve_context: ManualRenderContextResolver,
        format: str,
    ) -> EpisodeDeliveryItem:
        assert item.session_id is not None
        export, _created = await exports.create_session_export(
            project_id=project.id,
            session_id=item.session_id,
            requested_by=actor_id,
            format=format,
            # One receipt per (episode, session version): a rerun after an
            # already-started delivery returns the same export.
            idempotency_key=_episode_key(item),
        )
        if export.timeline_version != item.session_version:
            return EpisodeDeliveryItem(
                episode_id=item.episode_id,
                episode_number=item.episode_number,
                session_id=item.session_id,
                session_version=item.session_version,
                export_id=export.id,
                node_run_id=None,
                status="blocked",
                blockers=("DELIVERY_RECEIPT_STALE",),
            )
        run = await create_edit_session_render(
            self._session,
            project_id=project.id,
            session_id=item.session_id,
            export_id=export.id,
            actor_id=actor_id,
            resolve_context=resolve_context,
        )
        return _with_run(item, export, run)


__all__ = ["EpisodeDeliveryItem", "EpisodeDeliveryService"]
