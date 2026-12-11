"""Read-only application access to the versioned model catalog.

The maintenance-only catalog sync writes revisions outside the application role.
"""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.providers.catalog_loader import CATALOG_MODELS
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.catalog_publication import effective_publication_lifecycle


class ModelCatalogService:
    """Read-only queries over :class:`ModelCatalogEntry`. No upsert methods."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_entries(
        self,
        *,
        provider_type: str | None = None,
        protocol_profile: str | None = None,
        media_kind: str | None = None,
        lifecycle: str | None = None,
    ) -> list[ModelCatalogEntry]:
        # Historical database rows can still be addressed by frozen operation ID.
        # The configuration picker only offers revisions shipped by this build.
        identities = [
            (
                item["provider_type"], item["protocol_profile"],
                item["model_id"], item["model_revision"],
            )
            for item in CATALOG_MODELS
        ]
        stmt = select(ModelCatalogEntry).where(
            tuple_(
                ModelCatalogEntry.provider_type,
                ModelCatalogEntry.protocol_profile,
                ModelCatalogEntry.model_id,
                ModelCatalogEntry.model_revision,
            ).in_(identities)
        )
        if provider_type is not None:
            stmt = stmt.where(ModelCatalogEntry.provider_type == provider_type)
        if protocol_profile is not None:
            stmt = stmt.where(ModelCatalogEntry.protocol_profile == protocol_profile)
        if media_kind is not None:
            stmt = stmt.where(ModelCatalogEntry.media_kind == media_kind)
        stmt = stmt.order_by(
            ModelCatalogEntry.provider_type,
            ModelCatalogEntry.protocol_profile,
            ModelCatalogEntry.model_id,
            ModelCatalogEntry.model_revision,
        )
        rows = list((await self._session.execute(stmt)).scalars().all())
        if lifecycle is None:
            return rows
        return [
            row
            for row in rows
            if effective_publication_lifecycle(
                row.provider_type, row.protocol_profile, row.model_id, row.lifecycle
            )
            == lifecycle
        ]

    async def entry_for_model(
        self,
        *,
        provider_type: str,
        protocol_profile: str,
        model_id: str,
        model_revision: str | None = None,
    ) -> ModelCatalogEntry | None:
        """Return a specific revision row (or any row when revision is None)."""
        stmt = select(ModelCatalogEntry).where(
            ModelCatalogEntry.provider_type == provider_type,
            ModelCatalogEntry.protocol_profile == protocol_profile,
            ModelCatalogEntry.model_id == model_id,
        )
        if model_revision is not None:
            stmt = stmt.where(ModelCatalogEntry.model_revision == model_revision)
        stmt = stmt.order_by(ModelCatalogEntry.model_revision.desc()).limit(1)
        return cast(ModelCatalogEntry | None, await self._session.scalar(stmt))

    async def active_entry_for(
        self,
        *,
        provider_type: str,
        protocol_profile: str,
        model_id: str,
    ) -> ModelCatalogEntry | None:
        """Return the latest active revision when no exact contract was requested."""
        if (
            effective_publication_lifecycle(provider_type, protocol_profile, model_id, "active")
            != "active"
        ):
            return None
        return cast(
            ModelCatalogEntry | None,
            await self._session.scalar(
                select(ModelCatalogEntry)
                .where(
                    ModelCatalogEntry.provider_type == provider_type,
                    ModelCatalogEntry.protocol_profile == protocol_profile,
                    ModelCatalogEntry.model_id == model_id,
                    ModelCatalogEntry.lifecycle == "active",
                )
                .order_by(
                    ModelCatalogEntry.documented_at.desc().nullslast(),
                    ModelCatalogEntry.model_revision.desc(),
                )
                .limit(1)
            ),
        )

    async def manifest_for(self, entry_id: UUID) -> dict[str, Any] | None:
        entry = await self._session.get(ModelCatalogEntry, entry_id)
        if entry is None:
            return None
        return dict(entry.capability_manifest_json or {})
