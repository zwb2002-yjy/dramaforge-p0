"""Shared initial Asset/AssetVersion creation after caller-held project admission."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.assets.models import Asset, AssetVersion


@dataclass(frozen=True, kw_only=True)
class InitialAssetRegistration:
    kind: str
    name: str
    description: str
    status: str
    metadata: dict[str, object] = field(default_factory=dict)
    key: str | None = None
    request_hash: str | None = None
    publication_id: UUID | None = None
    public_link_id: UUID | None = None


async def insert_initial_asset(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID,
    registration: InitialAssetRegistration,
) -> tuple[Asset, AssetVersion]:
    """Use the same initial version lifecycle for an approved private role and normal asset form."""
    require_project_scope(session, project_id)
    asset = Asset(
        project_id=project_id,
        kind=registration.kind,
        name=registration.name,
        description=registration.description,
        metadata_json=dict(registration.metadata),
        status="draft" if registration.public_link_id else registration.status,
        creation_request_key=registration.key,
        creation_request_hash=registration.request_hash,
        version=1,
    )
    session.add(asset)
    await session.flush()
    version = AssetVersion(
        project_id=project_id,
        asset_id=asset.id,
        version_number=1,
        kind=registration.kind,
        name=registration.name,
        description=registration.description,
        metadata_json=dict(registration.metadata),
        status=(
            "candidate" if registration.public_link_id or registration.status == "draft"
            else "formal"
        ),
        base_public_asset_link_id=registration.public_link_id,
        base_publication_id=registration.publication_id,
        created_by=actor_id,
    )
    session.add(version)
    await session.flush()
    if version.status == "formal":
        asset.current_version_id = version.id
    return asset, version
