"""Public asset library: publications, fixed items and project links (I5-01).

A publication freezes one adopted AssetVersion's safe display facts and its real media
references. Reads are owner-scoped across Workspaces; the cross-project DTO never
carries source project/asset identities, object keys, private research or prompts.
Availability is recomputed from the source version facts on every read.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal, cast
from unicodedata import normalize
from uuid import UUID

from sqlalchemy import ColumnElement, TextClause, exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import AccessScope, current_access_scope
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.domain_events import emit
from app.assets.from_artifact_service import generated_asset_artifacts, read_media_source
from app.assets.library_index import IndexedSource, SourcePart, index_source, lexical_match
from app.assets.library_models import LibrarySearchChunk
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.public_asset_models import (
    ProjectPublicAssetLink,
    PublicAssetPublication,
    PublicAssetPublicationItem,
)
from app.assets.render_lineage import (
    production_origins_available,
    project_source_scope,
    source_scope_parameters,
    sqlite_production_lineage,
    sqlite_render_lineage,
)
from app.shared.errors import AppError, NotFoundError, ValidationAppError


class PublicAssetConflictError(AppError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code=code, message=message, status_code=409)


@dataclass(frozen=True)
class PublicDisplay:
    name: str
    description: str
    style_labels: list[str]


@dataclass(frozen=True)
class GeneratedAdoptionMember:
    media_kind: str
    reference_role: str | None
    available: bool


@dataclass(frozen=True)
class AssetAdoptionEligibility:
    status: Literal["private", "available", "restricted"]
    generated_member_count: int
    generated_members: list[GeneratedAdoptionMember]
    eligibility_fingerprint: str


@dataclass(frozen=True)
class PublicContent:
    object_key: str
    mime_type: str
    byte_size: int
    content_hash: str


def _library_scope(session: AsyncSession, actor: User) -> AccessScope:
    scope = current_access_scope(session)
    if scope is not None and scope.user_id == actor.id and scope.workspace_id is not None:
        return scope
    if scope is not None or session.info.get("authenticated_user_id") is not None:
        raise NotFoundError("Public asset scope not found")
    return AccessScope(actor.id, session.info.get("selected_workspace_id"))


@lru_cache(maxsize=2)
def _sqlite_public_item_sql(
    publication: str = ":publication", item: str = ":item",
    workspace: str = "coalesce(:workspace, p.workspace_id)",
) -> str:
    return (
        (Path(__file__).with_name("sql") / "public_item_content_v1.sql")
        .read_text(encoding="utf-8")
        .format(
            schema="",
            actor=":actor",
            workspace=workspace,
            active_project=":active",
            project=":project",
            link=":link",
            publication=publication,
            item=item,
            permits_library=("EXISTS (SELECT 1 FROM json_each(r.allowed_uses) "
                             "WHERE value='library_reference')"),
        )
        + " AND (" + sqlite_render_lineage("(SELECT id FROM candidate)") + ")"
        + " AND ("
        + sqlite_production_lineage("(SELECT id FROM candidate)", "json_array('library_reference')")
        + ")"
    )


@lru_cache(maxsize=4)
def _summary_query(dialect: str, publication: str) -> str:
    if dialect == "postgresql":
        return f"SELECT * FROM app.public_item_summaries({publication},:actor,:workspace,:active)"
    workspace = "coalesce(:workspace, pub.workspace_id)"
    content = _sqlite_public_item_sql("pub.id", "member.id", workspace)
    template = Path(__file__).with_name("sql") / "public_item_summaries_v1.sql"
    return template.read_text(encoding="utf-8").format(
        content_query=content, schema="", publication=publication,
        actor=":actor", workspace=workspace,
    )


async def _read_public_content(
    session: AsyncSession,
    actor: User,
    item_id: UUID,
    *,
    publication_id: UUID | None = None,
    project_id: UUID | None = None,
    link_id: UUID | None = None,
) -> PublicContent:
    identities = {
        "publication": publication_id,
        "item": item_id,
        "project": project_id,
        "link": link_id,
    }
    scope = (
        await project_source_scope(session, project_id)
        if project_id is not None else _library_scope(session, actor)
    )
    if scope.user_id != actor.id:
        raise NotFoundError("public asset content not found")
    if session.get_bind().dialect.name == "postgresql":
        row = (
            (
                await session.execute(
                    text(
                        "SELECT object_key, mime_type, byte_size, content_hash "
                        "FROM app.public_item_content(:publication,:item,:project,:link,"
                        ":actor,:workspace,:active)"
                    ),
                    {**identities, **source_scope_parameters(scope)},
                )
            )
            .mappings()
            .one_or_none()
        )
    else:
        params: dict[str, object] = {
            key: value.hex if value else None for key, value in identities.items()
        }
        params.update(source_scope_parameters(scope, sqlite=True))
        row = (
            (await session.execute(text(_sqlite_public_item_sql()), params))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFoundError("public asset content not found")
    return PublicContent(**row)


@dataclass(frozen=True)
class PublicItemSummary:
    id: UUID
    media_kind: str
    role: str
    mime_type: str | None
    width: int | None
    height: int | None
    duration_ms: int | None
    preview_available: bool


@dataclass(frozen=True)
class PublicAssetRead:
    id: UUID
    kind: str
    safe_name: str
    safe_description: str
    style_labels: list[str]
    publication_hash: str
    revision: int
    status: str
    usable: bool
    reason_codes: list[str]
    items: list[PublicItemSummary]
    created_at: datetime


@dataclass(frozen=True)
class ProjectPublicLinkRead:
    id: UUID
    project_id: UUID
    publication_id: UUID
    local_label: str
    version: int
    detached_at: datetime | None
    availability: str


def _hash(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_display(display: PublicDisplay) -> dict[str, object]:
    name = normalize("NFC", display.name.strip())
    description = normalize("NFC", display.description.strip())
    labels = [normalize("NFC", label.strip()) for label in display.style_labels]
    if not 1 <= len(name) <= 160:
        raise ValidationAppError(
            "Public display name is invalid", details={"code": "PUBLIC_DISPLAY_INVALID"}
        )
    if len(description) > 2_000:
        raise ValidationAppError(
            "Public display description is too long",
            details={"code": "PUBLIC_DISPLAY_INVALID"},
        )
    if len(labels) > 20 or any(not 1 <= len(label) <= 80 for label in labels):
        raise ValidationAppError(
            "Public display labels are invalid", details={"code": "PUBLIC_DISPLAY_INVALID"}
        )
    return {
        "name": name,
        "description": description,
        "style_labels": sorted(set(labels)),
    }


def require_adoption_display(
    eligibility: AssetAdoptionEligibility, display: PublicDisplay | None,
    *, eligibility_fingerprint: str | None = None,
) -> None:
    if eligibility.generated_member_count and display is None:
        raise ValidationAppError(
            "请确认本次采用的公共展示内容",
            details={"code": "PUBLIC_DISPLAY_REQUIRED"},
        )
    if not eligibility.generated_member_count and display is not None:
        raise ValidationAppError(
            "当前素材没有可核验的生成成员",
            details={"code": "PUBLIC_DISPLAY_NOT_APPLICABLE"},
        )
    if eligibility.generated_member_count and eligibility_fingerprint is None:
        raise ValidationAppError(
            "请先核对本次采用的生成成员",
            details={"code": "ASSET_ADOPTION_ELIGIBILITY_REQUIRED"},
        )
    if (
        eligibility_fingerprint is not None
        and eligibility_fingerprint != eligibility.eligibility_fingerprint
    ):
        raise PublicAssetConflictError(
            "ASSET_ADOPTION_ELIGIBILITY_CHANGED",
            "素材公开资格已变化，请重新预览",
        )


async def _library_source_available(
    session: AsyncSession, project_id: UUID, artifact_id: UUID,
) -> bool:
    """Use the same library-reference use and bounded lineage checks for preview."""
    sqlite = session.get_bind().dialect.name == "sqlite"
    root = ":artifact" if sqlite else "CAST(:artifact AS uuid)"
    permits_library = (
        "EXISTS (SELECT 1 FROM json_each(r.allowed_uses) WHERE value='library_reference')"
        if sqlite else """r.allowed_uses @> '["library_reference"]'::jsonb"""
    )
    eligible = await session.scalar(text(f"""
        WITH RECURSIVE media(id, depth) AS (
            SELECT {root}, 0
            UNION
            SELECT s.artifact_id, m.depth + 1
            FROM media m
            JOIN artifact_source_uses u ON u.artifact_id = m.id
            JOIN source_use_subjects s ON s.id = u.source_subject_id
            WHERE s.artifact_id IS NOT NULL AND m.depth < 33
        ), bounded AS (SELECT id, depth FROM media LIMIT 1025),
        required(id) AS (
            SELECT s.id FROM bounded m JOIN source_use_subjects s ON s.artifact_id = m.id
            UNION
            SELECT u.source_subject_id FROM bounded m
            JOIN artifact_source_uses u ON u.artifact_id = m.id LIMIT 1025
        )
        SELECT EXISTS (SELECT 1 FROM required)
          AND NOT EXISTS (SELECT 1 FROM bounded WHERE depth > 32)
          AND (SELECT count(*) FROM bounded) <= 1024
          AND (SELECT count(*) FROM required) <= 1024
          AND NOT EXISTS (
            SELECT 1 FROM required q
            LEFT JOIN source_use_subjects s ON s.id = q.id
            LEFT JOIN source_use_revisions r
              ON r.id = s.current_revision_id AND r.subject_id = s.id
              AND r.project_id = s.project_id
            WHERE r.state IS NULL OR r.state <> 'declared' OR NOT ({permits_library})
          )
        """), {"artifact": artifact_id.hex if sqlite else artifact_id})
    return (
        bool(eligible)
        and await production_origins_available(
            session, project_id, artifact_id, purpose="library_reference",
        )
    )


class PublicAssetService:
    """Caller owns commit; reads and writes are owner-scoped, never source-project scoped."""

    def __init__(self, session: AsyncSession, *, actor: User) -> None:
        self.session = session
        self.actor = actor

    async def _references(
        self, project_id: UUID, version_id: UUID,
    ) -> list[AssetVersionReference]:
        return list(await self.session.scalars(
            select(AssetVersionReference).where(
                AssetVersionReference.project_id == project_id,
                AssetVersionReference.asset_version_id == version_id,
            ).order_by(AssetVersionReference.sort_order, AssetVersionReference.id)
            .execution_options(populate_existing=True)
        ))

    async def adoption_eligibility(
        self, project_id: UUID, *, artifact_id: UUID | None = None,
        asset_version_id: UUID | None = None,
    ) -> AssetAdoptionEligibility:
        await ProjectService(self.session).get_project_for_owner(
            project_id=project_id, actor=self.actor,
        )
        if (artifact_id is None) == (asset_version_id is None):
            raise ValidationAppError("请选择单个产物或素材版本")
        if artifact_id is not None:
            source = await read_media_source(self.session, artifact_id=artifact_id)
            if source is None or source.project_id != project_id:
                raise NotFoundError("artifact not found")
            origins: list[tuple[UUID, str | None, UUID | None]] = [(artifact_id, None, None)]
        else:
            assert asset_version_id is not None
            version = await self.session.scalar(select(AssetVersion).where(
                AssetVersion.project_id == project_id, AssetVersion.id == asset_version_id,
            ))
            if version is None:
                raise NotFoundError("asset version not found")
            origins = [
                (item.artifact_id, item.reference_role, item.id)
                for item in await self._references(project_id, asset_version_id)
            ]
        generated = await generated_asset_artifacts(
            self.session, project_id=project_id,
            artifact_ids=[identity for identity, _, _ in origins],
        )
        lineage_complete = all(item.library_lineage_complete for item in generated.values())
        members: list[GeneratedAdoptionMember] = []
        evidence: list[object] = []
        for identity, role, reference_id in origins:
            media = generated.get(identity)
            if media is None:
                continue
            artifact = media.artifact
            available = (
                lineage_complete and artifact.storage_state == "available"
                and artifact.deleted_at is None
                and await _library_source_available(self.session, project_id, identity)
            )
            members.append(GeneratedAdoptionMember(artifact.artifact_type, role, available))
            evidence.append([
                str(reference_id) if reference_id is not None else None,
                str(identity), artifact.content_hash, artifact.artifact_type, role, available,
            ])
        fingerprint = _hash([str(project_id), str(artifact_id), str(asset_version_id), evidence])
        status: Literal["private", "available", "restricted"] = "private"
        if members:
            status = "available" if all(member.available for member in members) else "restricted"
        return AssetAdoptionEligibility(status, len(members), members, fingerprint)

    async def publish(
        self, asset_version_id: UUID, *, display: PublicDisplay
    ) -> PublicAssetRead:
        canonical = validate_display(display)
        version = await self.session.scalar(
            select(AssetVersion)
            .join(Asset, Asset.id == AssetVersion.asset_id)
            .where(AssetVersion.id == asset_version_id)
        )
        if version is None:
            raise NotFoundError("asset version not found")
        project = await self.session.scalar(
            select(Project).where(
                Project.id == version.project_id, Project.deleted_at.is_(None)
            )
        )
        if project is None:
            raise NotFoundError("source project not found")
        workspace = await self.session.scalar(
            select(Workspace).where(
                Workspace.id == project.workspace_id,
                Workspace.owner_user_id == self.actor.id,
            )
        )
        if workspace is None:
            raise NotFoundError("asset version not found")
        if version.status != "formal":
            raise PublicAssetConflictError(
                "PUBLIC_ASSET_SOURCE_NOT_FORMAL",
                "Only a formal asset version can be published",
            )
        existing = await self.session.scalar(
            select(PublicAssetPublication).where(
                PublicAssetPublication.source_asset_version_id == version.id
            )
        )
        if existing is not None:
            return await self.read(existing.id)
        references = await self._references(project.id, version.id)
        generated = await generated_asset_artifacts(
            self.session, project_id=project.id,
            artifact_ids=[reference.artifact_id for reference in references],
        )
        references = [reference for reference in references if reference.artifact_id in generated]
        if not references:
            raise PublicAssetConflictError(
                "PUBLIC_DISPLAY_NOT_APPLICABLE", "A publication needs verified generated media"
            )
        publication_hash = _hash(
            [str(version.id), version.kind, canonical, [str(ref.id) for ref in references]]
        )
        complete = all(media.library_lineage_complete for media in generated.values())
        if complete:
            for artifact_id in generated:
                if not await production_origins_available(
                    self.session, project.id, artifact_id, purpose=None,
                ):
                    complete = False
                    break
        status = "available" if complete else "restricted"
        publication = PublicAssetPublication(
            owner_user_id=self.actor.id,
            workspace_id=workspace.id,
            source_project_id=project.id,
            source_asset_id=version.asset_id,
            source_asset_version_id=version.id,
            kind=version.kind,
            safe_name=str(canonical["name"]),
            safe_description=str(canonical["description"]),
            safe_metadata={
                "style_labels": canonical["style_labels"],
                **({"incomplete_origin_lineage": True} if status == "restricted" else {}),
            },
            publication_hash=publication_hash,
            status=status,
            revision=1,
        )
        self.session.add(publication)
        await self.session.flush()
        for reference in references:
            self.session.add(
                PublicAssetPublicationItem(
                    publication_id=publication.id,
                    owner_user_id=self.actor.id,
                    workspace_id=workspace.id,
                    source_project_id=project.id,
                    source_asset_version_id=version.id,
                    source_reference_id=reference.id,
                    artifact_id=reference.artifact_id,
                )
            )
        await self.session.flush()
        await index_source(
            self.session,
            IndexedSource(
                owner_id=self.actor.id, kind="public_asset", source_id=publication.id,
                revision_id=publication.source_asset_version_id, title=publication.safe_name,
                tags=tuple(cast(list[str], canonical["style_labels"])),
            ),
            [SourcePart(publication.safe_description, {"kind": "media"})],
        )
        await emit(
            self.session,
            project_id=project.id,
            aggregate_type="PublicAssetPublication",
            aggregate_id=publication.id,
            event_type="public_asset.publication.created",
            payload={
                "publication_id": str(publication.id),
                "source_asset_version_id": str(version.id),
                "publication_hash": publication_hash,
                "item_count": len(references),
            },
            actor_id=self.actor.id,
        )
        return await self.read(publication.id)

    async def _publication(self, publication_id: UUID) -> PublicAssetPublication:
        publication = await self.session.scalar(
            select(PublicAssetPublication).where(
                PublicAssetPublication.id == publication_id,
                PublicAssetPublication.owner_user_id == self.actor.id,
            )
        )
        if publication is None:
            raise NotFoundError("public asset not found")
        return publication

    def _summary_params(self) -> dict[str, object]:
        sqlite = self.session.get_bind().dialect.name == "sqlite"
        params = source_scope_parameters(_library_scope(self.session, self.actor), sqlite=sqlite)
        if sqlite:
            params.update(project=None, link=None)
        return params

    async def _items(self, publication: PublicAssetPublication) -> list[PublicItemSummary]:
        dialect = self.session.get_bind().dialect.name
        params = self._summary_params()
        params["publication"] = publication.id if dialect == "postgresql" else publication.id.hex
        rows = await self.session.execute(text(_summary_query(dialect, ":publication")), params)
        return [
            PublicItemSummary(
                id=UUID(str(row.id)), media_kind=row.media_kind, role=row.role,
                mime_type=row.mime_type, width=row.width, height=row.height,
                duration_ms=(
                    int(row.duration_seconds * 1000) if row.duration_seconds is not None else None
                ),
                preview_available=bool(row.preview_available),
            )
            for row in rows
        ]

    async def read(self, publication_id: UUID) -> PublicAssetRead:
        publication = await self._publication(publication_id)
        return await self._read(publication)

    async def _read(self, publication: PublicAssetPublication) -> PublicAssetRead:
        items = await self._items(publication)
        if publication.status == "withdrawn" or publication.withdrawn_at is not None:
            status, usable, reasons = "withdrawn", False, ["withdrawn"]
        elif items and all(item.preview_available for item in items):
            status, usable, reasons = "available", True, []
        else:
            status, usable, reasons = "restricted", False, ["public_media_unavailable"]
        labels = publication.safe_metadata.get("style_labels")
        style_labels = [str(value) for value in labels] if isinstance(labels, list) else []
        return PublicAssetRead(
            id=publication.id,
            kind=publication.kind,
            safe_name=publication.safe_name,
            safe_description=publication.safe_description,
            style_labels=style_labels,
            publication_hash=publication.publication_hash,
            revision=publication.revision,
            status=status,
            usable=usable,
            reason_codes=reasons,
            items=items,
            created_at=publication.created_at,
        )

    async def read_content(self, publication_id: UUID, item_id: UUID) -> PublicContent:
        """Narrow owner-preview read: available publication + fixed item + real artifact."""
        return await _read_public_content(
            self.session, self.actor, item_id, publication_id=publication_id
        )

    async def list(
        self,
        *,
        query: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[PublicAssetRead], int]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid public asset page")
        condition: list[ColumnElement[bool] | TextClause] = [
            PublicAssetPublication.owner_user_id == self.actor.id
        ]
        if kind:
            condition.append(PublicAssetPublication.kind == kind)
        if status:
            dialect = self.session.get_bind().dialect.name
            summaries = _summary_query(dialect, "public_asset_publications.id")
            # Apply the same effective status before counting or slicing a page.
            status_filter = text(
                "CASE WHEN public_asset_publications.status='withdrawn' THEN 'withdrawn' "
                "WHEN (SELECT count(*) > 0 AND count(*) = "
                f"count(CASE WHEN preview_available THEN 1 END) FROM ({summaries}) AS members) "
                "THEN 'available' ELSE 'restricted' END = :wanted"
            ).bindparams(wanted=status, **self._summary_params())
            condition.append(status_filter)
        if query:
            if len(query) > 200:
                raise ValidationAppError("Public asset query is too long")
            condition.append(exists().where(
                LibrarySearchChunk.kind == "public_asset",
                LibrarySearchChunk.owner_id == self.actor.id,
                LibrarySearchChunk.source_id == PublicAssetPublication.id,
                LibrarySearchChunk.revision_id == PublicAssetPublication.source_asset_version_id,
                lexical_match(
                    query, postgresql=self.session.get_bind().dialect.name == "postgresql",
                ),
            ))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(PublicAssetPublication).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(PublicAssetPublication)
                .where(*condition)
                .order_by(PublicAssetPublication.created_at.desc(), PublicAssetPublication.id)
                .offset(offset)
                .limit(limit)
            )
        )
        return [await self._read(row) for row in rows], total

    async def set_withdrawn(
        self, publication_id: UUID, *, expected_revision: int, withdrawn: bool
    ) -> PublicAssetRead:
        publication = await self.session.scalar(
            select(PublicAssetPublication)
            .where(
                PublicAssetPublication.id == publication_id,
                PublicAssetPublication.owner_user_id == self.actor.id,
            )
            .with_for_update()
        )
        if publication is None:
            raise NotFoundError("public asset not found")
        selected = self.session.info.get("selected_workspace_id")
        if selected is not None and selected != publication.workspace_id:
            raise NotFoundError("public asset not found")
        if publication.revision != expected_revision:
            raise PublicAssetConflictError(
                "PUBLIC_ASSET_STALE_REVISION", "Publication changed; reload before deciding"
            )
        if withdrawn:
            publication.status = "withdrawn"
            publication.withdrawn_at = datetime.now(UTC)
        else:
            version = await self.session.get(
                AssetVersion, publication.source_asset_version_id
            )
            if version is None or version.status != "formal":
                raise PublicAssetConflictError(
                    "PUBLIC_ASSET_SOURCE_UNAVAILABLE",
                    "The source version is no longer eligible",
                )
            publication.status = (
                "restricted" if publication.safe_metadata.get("incomplete_origin_lineage") is True
                else "available"
            )
            publication.withdrawn_at = None
        publication.revision += 1
        await self.session.flush()
        await emit(
            self.session,
            project_id=publication.source_project_id,
            aggregate_type="PublicAssetPublication",
            aggregate_id=publication.id,
            event_type="public_asset.publication.withdrawn"
            if withdrawn
            else "public_asset.publication.restored",
            payload={
                "publication_id": str(publication.id),
                "withdrawn": withdrawn,
                "revision": publication.revision,
            },
            actor_id=self.actor.id,
        )
        return await self.read(publication.id)


class ProjectPublicAssetLinkService:
    def __init__(self, session: AsyncSession, *, actor: User, project_id: UUID) -> None:
        self.session = session
        self.actor = actor
        self.project_id = project_id

    async def _project(self) -> Project:
        return await ProjectService(self.session).get_project_for_owner(
            project_id=self.project_id, actor=self.actor
        )

    async def _publication(self, publication_id: UUID) -> PublicAssetPublication:
        publication = await self.session.scalar(
            select(PublicAssetPublication).where(
                PublicAssetPublication.id == publication_id,
                PublicAssetPublication.owner_user_id == self.actor.id,
            )
        )
        if publication is None:
            raise NotFoundError("public asset not found")
        return publication

    async def _availability(self, publication: PublicAssetPublication) -> str:
        asset = await PublicAssetService(self.session, actor=self.actor).read(publication.id)
        return asset.status

    async def _read(self, link: ProjectPublicAssetLink) -> ProjectPublicLinkRead:
        publication = await self._publication(link.publication_id)
        return ProjectPublicLinkRead(
            id=link.id,
            project_id=link.project_id,
            publication_id=link.publication_id,
            local_label=link.local_label,
            version=link.version,
            detached_at=link.detached_at,
            availability=await self._availability(publication),
        )

    async def create(
        self, *, publication_id: UUID, local_label: str, request_key: str
    ) -> tuple[ProjectPublicLinkRead, bool]:
        if not 1 <= len(request_key) <= 160 or len(local_label) > 160:
            raise ValidationAppError("Invalid public link request")
        project = await self._project()
        publication = await self._publication(publication_id)
        request_hash = _hash(["link", str(project.id), str(publication.id), local_label])
        existing = await self.session.scalar(
            select(ProjectPublicAssetLink).where(
                ProjectPublicAssetLink.project_id == project.id,
                ProjectPublicAssetLink.request_key == request_key,
            )
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise PublicAssetConflictError(
                    "PUBLIC_LINK_KEY_REUSED", "Request key already used for a different link"
                )
            return await self._read(existing), False
        natural = await self.session.scalar(
            select(ProjectPublicAssetLink).where(
                ProjectPublicAssetLink.project_id == project.id,
                ProjectPublicAssetLink.publication_id == publication.id,
            )
        )
        if natural is not None:
            raise PublicAssetConflictError(
                "PUBLIC_LINK_EXISTS", "This publication is already linked to the project"
            )
        availability = await self._availability(publication)
        if availability != "available":
            raise PublicAssetConflictError(
                "PUBLIC_ASSET_NOT_AVAILABLE", "Only available publications can be linked"
            )
        link = ProjectPublicAssetLink(
            project_id=project.id,
            workspace_id=project.workspace_id,
            owner_user_id=self.actor.id,
            publication_id=publication.id,
            source_asset_version_id=publication.source_asset_version_id,
            local_label=local_label,
            version=1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(link)
        await self.session.flush()
        await emit(
            self.session,
            project_id=project.id,
            aggregate_type="ProjectPublicAssetLink",
            aggregate_id=link.id,
            event_type="public_asset.link.attached",
            payload={
                "link_id": str(link.id),
                "publication_id": str(publication.id),
                "version": link.version,
            },
            actor_id=self.actor.id,
        )
        return await self._read(link), True

    async def read_content(self, link_id: UUID, item_id: UUID) -> PublicContent:
        """Second narrow input: the consuming project reads through its own link."""
        project = await self._project()
        return await _read_public_content(
            self.session, self.actor, item_id, project_id=project.id, link_id=link_id
        )

    async def list(
        self, *, active: bool = True, limit: int = 50, offset: int = 0
    ) -> tuple[list[ProjectPublicLinkRead], int]:
        project = await self._project()
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid public link page")
        condition = [ProjectPublicAssetLink.project_id == project.id]
        if active:
            condition.append(ProjectPublicAssetLink.detached_at.is_(None))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(ProjectPublicAssetLink).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(ProjectPublicAssetLink)
                .where(*condition)
                .order_by(ProjectPublicAssetLink.created_at, ProjectPublicAssetLink.id)
                .offset(offset)
                .limit(limit)
            )
        )
        return [await self._read(row) for row in rows], total

    async def patch(
        self,
        link_id: UUID,
        *,
        expected_version: int,
        local_label: str | None,
        attached: bool | None,
    ) -> ProjectPublicLinkRead:
        project = await self._project()
        link = await self.session.scalar(
            select(ProjectPublicAssetLink)
            .where(
                ProjectPublicAssetLink.id == link_id,
                ProjectPublicAssetLink.project_id == project.id,
            )
            .with_for_update()
        )
        if link is None:
            raise NotFoundError("public asset link not found")
        if link.version != expected_version:
            raise PublicAssetConflictError(
                "PUBLIC_LINK_STALE_VERSION", "Link changed; reload before deciding"
            )
        if local_label is not None:
            if len(local_label) > 160:
                raise ValidationAppError("Local label is too long")
            link.local_label = local_label
        if attached is not None:
            if attached:
                publication = await self._publication(link.publication_id)
                if await self._availability(publication) != "available":
                    raise PublicAssetConflictError(
                        "PUBLIC_ASSET_NOT_AVAILABLE",
                        "Only available publications can be re-attached",
                    )
                link.detached_at = None
            else:
                link.detached_at = datetime.now(UTC)
        link.version += 1
        await self.session.flush()
        await emit(
            self.session,
            project_id=project.id,
            aggregate_type="ProjectPublicAssetLink",
            aggregate_id=link.id,
            event_type="public_asset.link.updated",
            payload={
                "link_id": str(link.id),
                "version": link.version,
                "detached": link.detached_at is not None,
            },
            actor_id=self.actor.id,
        )
        return await self._read(link)


__all__ = [
    "ProjectPublicAssetLinkService",
    "ProjectPublicLinkRead",
    "PublicAssetRead",
    "PublicAssetService",
    "PublicDisplay",
    "PublicItemSummary",
    "validate_display",
]
