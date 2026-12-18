"""Eligible film source pointers. A cursor never substitutes for a fresh permission read."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import ProjectAccessGuard
from app.access.models import Project, User
from app.assets.models import Asset, AssetVersionReference
from app.assets.private_edit_media import list_private_edit_media, read_private_edit_media
from app.assets.public_assets import ProjectPublicAssetLinkService, PublicAssetService
from app.assets.public_edit_media import read_public_edit_media
from app.assets.source_use import vision_source_revisions
from app.assets.vision_public import public_visual_source
from app.director.agent_paging import (
    PageChanged,
    PageCursor,
    PageFits,
    PageTooLarge,
    continuation,
    digest,
    encoded,
    position,
)
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.vision import PublicVisionInput

if TYPE_CHECKING:
    from app.director.agent_source_basis import MaterialRead


class FilmMaterialsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    limit: int = Field(default=6, ge=1, le=50, strict=True)
    cursor: PageCursor | None = None
    outfits_for_asset_id: UUID | None = None


class FilmMaterialsRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[dict[str, JsonValue]]
    start: int
    end: int
    total: int
    revision: str
    page_hash: str
    has_more: bool
    next_cursor: str | None
    outfits_for_asset_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


# Keep the declaration IDs, byte hashes and private source identities out of the tool DTO.
type _Member = tuple[dict[str, JsonValue], object]


async def _private(
    session: AsyncSession, project_id: UUID, *, external: bool,
    outfits_for_asset_id: UUID | None,
) -> AsyncIterator[_Member]:
    cursor = None
    while True:
        # The edit list applies creation permission BEFORE returning the visible rows.
        page = await list_private_edit_media(
            session, project_id, slot=None, limit=16, cursor=cursor,
        )
        candidates = page.items
        if outfits_for_asset_id is not None:
            candidates = [
                item for item in candidates
                if item.asset_id == outfits_for_asset_id and item.media_kind == "image"
            ]
            if candidates:
                wardrobe_ids = set(await session.scalars(
                    select(AssetVersionReference.id)
                    .join(Asset, Asset.current_version_id == AssetVersionReference.asset_version_id)
                    .where(
                        Asset.id == outfits_for_asset_id, Asset.project_id == project_id,
                        Asset.kind == "character", AssetVersionReference.project_id == project_id,
                        AssetVersionReference.reference_role == "outfit",
                        AssetVersionReference.id.in_(
                            {item.asset_version_reference_id for item in candidates},
                        ),
                    )
                ))
                candidates = [
                    item for item in candidates if item.asset_version_reference_id in wardrobe_ids
                ]
        if candidates:
            allowed = {row.id: (row.version, row.ai_permission_revision) for row in (
                await session.execute(select(
                    Asset.id, Asset.version, Asset.ai_permission_revision,
                ).where(
                    Asset.project_id == project_id, Asset.status != "recycled", Asset.allow_ai,
                    Asset.id.in_({item.asset_id for item in candidates}),
                ))
            )}
            for item in candidates:
                if item.asset_id not in allowed:
                    continue
                try:
                    media = await read_private_edit_media(
                        session, project_id=project_id,
                        reference_id=item.asset_version_reference_id,
                        media_kinds=("image", "video", "audio"), purpose="export",
                        asset_id=item.asset_id, version_id=item.asset_version_id,
                    )
                    if external:
                        await vision_source_revisions(
                            session, project_id=project_id, artifact_ids=[media.artifact.id],
                        )
                except ValidationAppError:
                    continue
                if media.artifact.id != item.artifact_id:
                    raise PageChanged
                yield {
                    "name": item.asset_name,
                    "media_kind": item.media_kind,
                    "duration_seconds": item.duration_seconds,
                    "version": item.version_number,
                    **({"reference_role": "outfit", "member_label": item.label}
                       if outfits_for_asset_id is not None else {}),
                    "source": {
                        "kind": "asset_version",
                        "asset_id": str(item.asset_id),
                        "asset_version_id": str(item.asset_version_id),
                        "asset_version_reference_id": str(item.asset_version_reference_id),
                    },
                }, (
                    allowed[item.asset_id], media.artifact.content_hash,
                    sorted((str(key), str(value)) for key, value in media.revisions.items()),
                )
        if page.next_cursor is None:
            return
        if cursor is not None and page.next_cursor <= cursor:
            raise PageChanged
        cursor = page.next_cursor


async def _public(
    session: AsyncSession, project_id: UUID, actor: User, *, external: bool,
) -> AsyncIterator[_Member]:
    links = ProjectPublicAssetLinkService(session, actor=actor, project_id=project_id)
    library = PublicAssetService(session, actor=actor)
    offset = 0
    while True:
        page, count = await links.list(limit=6, offset=offset)
        for link in page:
            if link.availability != "available":
                continue
            card = await library.read(link.publication_id)
            if not card.usable:
                continue
            for member in card.items:
                if (
                    not member.preview_available
                    or member.media_kind not in {"image", "video", "audio"}
                ):
                    continue
                ids = {
                    "project_id": project_id, "link_id": link.id,
                    "publication_id": card.id, "item_id": member.id,
                }
                creation = await read_public_edit_media(session, **ids, purpose="creation")
                if creation is None:
                    continue
                export = await read_public_edit_media(session, **ids, purpose="export")
                if export is None:
                    continue
                # Resolve the AI-visible member and its grant revisions only through this link.
                # No bytes, source-project lookup, remote processing or external grant here.
                try:
                    visible, stamp = await public_visual_source(
                        session, project_id, PublicVisionInput(
                            kind="public_asset", public_asset_link_id=link.id,
                            publication_item_id=member.id,
                            expected_content_hash=creation.content_hash,
                        ), preview=not external, lock=external,
                    )
                except (NotFoundError, ValidationAppError):
                    continue
                if not (
                    creation.id == export.id == visible.id
                    and creation.content_hash == export.content_hash == visible.content_hash
                    and creation.artifact_type == member.media_kind
                ):
                    raise PageChanged
                yield {
                    "name": link.local_label or card.safe_name,
                    "media_kind": member.media_kind,
                    "version": link.version,
                    "duration_seconds": member.duration_ms / 1000
                    if member.duration_ms is not None else None,
                    "source": {
                        "kind": "public_material", "publication_id": str(card.id),
                        "publication_item_id": str(member.id), "public_asset_link_id": str(link.id),
                    },
                }, (card.revision, card.publication_hash, creation.content_hash, stamp)
        offset += len(page)
        if offset >= count:
            return
        if not page:
            raise PageChanged


async def _members(
    session: AsyncSession, project: Project, actor_id: UUID, *, external: bool,
    outfits_for_asset_id: UUID | None = None,
) -> AsyncIterator[_Member]:
    actor = await session.get(User, actor_id)
    if actor is None or not actor.is_active:
        raise NotFoundError("Director actor is unavailable")
    async for member in _private(
        session, project.id, external=external, outfits_for_asset_id=outfits_for_asset_id,
    ):
        yield member
    if outfits_for_asset_id is None:
        async for member in _public(session, project.id, actor, external=external):
            yield member


async def _window(
    session: AsyncSession, project: Project, actor_id: UUID, start: int, limit: int,
    *, external: bool, outfits_for_asset_id: UUID | None = None,
) -> tuple[list[_Member], int, str]:
    # Project.version alone does not change on link, adoption or declaration changes.
    # Fold the ordered, authorized projection in batches. Retain at most one result page.
    fingerprint = hashlib.sha256(encoded([
        "film-materials-v1:private-reference-id,link-created-id,member-created-id",
        str(project.workspace_id), str(project.id), project.version,
        project.allow_external_cloud, project.external_cloud_revision,
        str(actor_id), external,
        *(["outfits", str(outfits_for_asset_id)] if outfits_for_asset_id is not None else []),
    ]))
    rows: list[_Member] = []
    total = 0
    async for member in _members(
        session, project, actor_id, external=external, outfits_for_asset_id=outfits_for_asset_id,
    ):
        fingerprint.update(encoded(member))
        if start <= total < start + limit:
            rows.append(member)
        total += 1
    return rows, total, fingerprint.hexdigest()


async def read_film_materials(
    session: AsyncSession, *, project: Project, actor_id: UUID, scope: str,
    request: FilmMaterialsInput, fits: PageFits, external: bool = False,
) -> FilmMaterialsRead:
    """Return a zero-based, half-open page of whole, currently authorized sources."""
    # The untrusted hint only controls which bounded slice is held, never a DB offset or grant.
    start = int(request.cursor.split(":")[1]) if request.cursor else 0
    rows, total, revision = await _window(
        session, project, actor_id, start, request.limit, external=external,
        outfits_for_asset_id=request.outfits_for_asset_id,
    )
    binding = digest([scope, request.limit, revision])
    if position(request.cursor, binding) != (start, 0) or (request.cursor and not rows):
        raise PageChanged
    while True:
        end = start + len(rows)
        page = FilmMaterialsRead(
            items=[item for item, _ in rows], page_hash=digest(rows),
            start=start, end=end, total=total, revision=revision, has_more=end < total,
            next_cursor=continuation(binding, end) if end < total else None,
            outfits_for_asset_id=request.outfits_for_asset_id,
        )
        if fits(page):
            return page
        if len(rows) <= 1:
            raise PageTooLarge
        rows.pop()


async def require_film_materials_page(
    session: AsyncSession, *, project: Project, actor_id: UUID, data: object,
    external: bool = False,
) -> None:
    """Recheck a journaled page before reuse. The journal owns call identity and result hash."""
    try:
        page = FilmMaterialsRead.model_validate(data)
        if page.start < 0 or len(page.items) > 50 or page.end != page.start + len(page.items):
            raise PageChanged
        authorized = await ProjectAccessGuard(session).project(
            project.id, actor_id, workspace_id=project.workspace_id,
        )
        rows, total, revision = await _window(
            session, authorized, actor_id, page.start, len(page.items), external=external,
            outfits_for_asset_id=page.outfits_for_asset_id,
        )
        if (
            ([item for item, _ in rows], total, revision) != (page.items, page.total, page.revision)
            or digest(rows) != page.page_hash
        ):
            raise PageChanged
    except (PageChanged, ValidationError) as exc:
        raise ValidationAppError(
            "素材内容或许可已变化，请重新读取。", details={"code": "CONTEXT_STALE"},
        ) from exc


async def require_material_reads(
    session: AsyncSession, *, project: Project, actor_id: UUID, reads: tuple[MaterialRead, ...],
    external: bool,
) -> tuple[FilmMaterialsRead, ...]:
    """Check only the members actually sent. A new, unrelated asset is not a revocation."""
    from app.director.agent_audit import result_fingerprint
    from app.director.assistant_models import DirectorToolCall
    from app.director.turn_models import DirectorTurn

    try:
        authorized = await ProjectAccessGuard(session).project(
            project.id, actor_id, workspace_id=project.workspace_id,
        )
        records = await session.execute(select(
            DirectorToolCall.turn_id, DirectorToolCall.call_id, DirectorToolCall.result,
        ).join(DirectorTurn, DirectorTurn.id == DirectorToolCall.turn_id).where(
            DirectorToolCall.project_id == authorized.id, DirectorTurn.project_id == authorized.id,
            DirectorTurn.workspace_id == authorized.workspace_id, DirectorTurn.actor_id == actor_id,
            DirectorTurn.turn_kind == "agent", DirectorToolCall.tool_name == "film_materials_list",
            DirectorToolCall.turn_id.in_({ref.origin_turn_id for ref in reads}),
            DirectorToolCall.call_id.in_({ref.call_id for ref in reads}),
            DirectorToolCall.status == "completed",
        ))
        receipts = {(turn_id, key): result for turn_id, key, result in records}
        pages = []
        needed: dict[UUID | None, set[str]] = {}
        for ref in reads:
            receipt = receipts.get((ref.origin_turn_id, ref.call_id))
            if (
                not isinstance(receipt, dict) or receipt.get("ok") is not True
                or receipt.get("call_id") != ref.call_id
                or receipt.get("result_hash") != ref.result_hash
                or result_fingerprint(receipt) != ref.result_hash
            ):
                raise PageChanged
            page = FilmMaterialsRead.model_validate(receipt.get("data"))
            pages.append(page)
            needed.setdefault(page.outfits_for_asset_id, set()).update(
                digest(item) for item in page.items
            )
        current: dict[UUID | None, dict[str, _Member]] = {}
        for asset_id, keys in needed.items():
            observed: dict[str, _Member] = {}
            current[asset_id] = observed
            if not keys:
                continue
            async for member in _members(
                session, authorized, actor_id, external=external, outfits_for_asset_id=asset_id,
            ):
                key = digest(member[0])
                if key in keys:
                    observed[key] = member
                    if observed.keys() == keys:
                        break
        for page in pages:
            observed = current[page.outfits_for_asset_id]
            if digest([observed[digest(item)] for item in page.items]) != page.page_hash:
                raise PageChanged
        return tuple(pages)
    except (KeyError, PageChanged, ValidationError) as exc:
        raise ValidationAppError(
            "素材内容或许可已变化，请重新读取。", details={"code": "CONTEXT_STALE"},
        ) from exc
