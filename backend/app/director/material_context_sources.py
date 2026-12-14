"""Freeze the actual media behind a journaled, permission-checked inventory read."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.from_artifact_service import read_media_origin_snapshots
from app.assets.private_edit_media import read_private_edit_media
from app.assets.public_edit_media import read_public_edit_media
from app.assets.source_use import vision_source_revisions
from app.assets.source_use_models import SourceUseSubject
from app.assets.vision_public import public_media_context_source
from app.director.agent_source_basis import MaterialRead, _unproven
from app.director.film_materials import require_material_reads
from app.shared.production_source_evidence import (
    MAX_MEDIA_CONTEXT_SOURCES,
    MediaContextSourceGrant,
    PublicContextAccess,
)
from app.shared.vision import PublicVisionInput


async def freeze_material_context_sources(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    reads: tuple[MaterialRead, ...], uses: frozenset[str], offset: int,
) -> list[MediaContextSourceGrant]:
    if not reads:
        return []
    pages = await require_material_reads(
        session, project=project, actor_id=actor_id, reads=reads,
        external="external_processing" in uses,
    )
    if offset + sum(len(page.items) for page in pages) > MAX_MEDIA_CONTEXT_SOURCES:
        raise _unproven()
    grants: list[MediaContextSourceGrant] = []
    for read, page in zip(reads, pages, strict=True):
        for item in page.items:
            source = item["source"]
            if not isinstance(source, dict):
                raise _unproven()
            access: PublicContextAccess | None = None
            producer: UUID | None = None
            if source["kind"] == "asset_version":
                media = await read_private_edit_media(
                    session, project_id=project.id,
                    reference_id=UUID(str(source["asset_version_reference_id"])),
                    asset_id=UUID(str(source["asset_id"])),
                    version_id=UUID(str(source["asset_version_id"])),
                    media_kinds=("image", "video", "audio"), purpose="export",
                )
                artifact_id, digest, revisions = (
                    media.artifact.id, media.artifact.content_hash, media.revisions,
                )
                if "external_processing" in uses:
                    await vision_source_revisions(
                        session, project_id=project.id, artifact_ids=[artifact_id],
                        required_uses=uses,
                    )
                current = dict((await session.execute(select(
                    SourceUseSubject.id, SourceUseSubject.current_revision_id,
                ).where(
                    SourceUseSubject.project_id == project.id, SourceUseSubject.id.in_(revisions),
                ).with_for_update(read=True))).tuples().all())
                if current != revisions:
                    raise _unproven()
                if not revisions:
                    originals = await read_media_origin_snapshots(
                        session, project.id, {artifact_id},
                    )
                    producer = originals.get(artifact_id, (None, None))[0]
                    if producer is None:
                        raise _unproven()
            elif source["kind"] == "public_material":
                media_source = await read_public_edit_media(
                    session, project_id=project.id,
                    link_id=UUID(str(source["public_asset_link_id"])),
                    publication_id=UUID(str(source["publication_id"])),
                    item_id=UUID(str(source["publication_item_id"])), purpose="export",
                )
                if media_source is None:
                    raise _unproven()
                digest = media_source.content_hash
                artifact_id, access, revisions = await public_media_context_source(
                    session, project.id, PublicVisionInput(
                        kind="public_asset",
                        public_asset_link_id=UUID(str(source["public_asset_link_id"])),
                        publication_item_id=UUID(str(source["publication_item_id"])),
                        expected_content_hash=digest,
                    ), uses=uses,
                )
                if artifact_id != media_source.id:
                    raise _unproven()
            else:
                raise _unproven()
            grants.append(MediaContextSourceGrant(
                origin_turn_id=read.origin_turn_id, origin_snapshot_hash=read.result_hash,
                artifact_id=artifact_id, content_hash=digest,
                input_role=f"context:{offset + len(grants)}", source_revisions=revisions,
                native_producer_run_id=producer, access=access,
            ))
    if sum(len(grant.source_revisions) for grant in grants) > 1024:
        raise _unproven()
    return grants
