"""One permission-scoped retrieval query for project and institution material."""

from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    Integer,
    Select,
    String,
    Text,
    Uuid,
    and_,
    func,
    literal,
    null,
    select,
    union_all,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Subquery

from app.access.guard import ProjectAccessGuard
from app.access.models import User
from app.assets.knowledge_models import KnowledgeEntry, KnowledgeRevision
from app.assets.knowledge_public import public_text
from app.assets.library_contracts import (
    EmbeddingPort,
    LibraryAudience,
    LibraryItem,
    LibraryKind,
    LibraryPermission,
    LibraryScope,
    SearchHit,
)
from app.assets.library_index import lexical_match, search_form
from app.assets.library_locators import library_locator_label
from app.assets.library_models import KnowledgeOriginalRecord, LibrarySearchChunk
from app.assets.library_vectors import VectorScope, fuse_ranks, rank_vectors
from app.assets.models import Asset, ProjectFile, ProjectFileRevision
from app.assets.public_asset_models import PublicAssetPublication
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.source_permissions import require_source_ai
from app.shared.db_types import JSON_DOCUMENT
from app.shared.errors import NotFoundError, ValidationAppError


class SourceRetrieval:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor_id: UUID,
        workspace_id: UUID,
        project_id: UUID | None = None,
        embedding: EmbeddingPort | None = None,
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        self._workspace_id = workspace_id
        self._project_id = project_id
        self._embedding = embedding

    async def _authorize(self, scope: LibraryScope | None) -> None:
        guard = ProjectAccessGuard(self._session)
        if scope == "project" and self._project_id is None:
            raise NotFoundError("project context required")
        if self._project_id is not None:
            await guard.project(self._project_id, self._actor_id, workspace_id=self._workspace_id)
        else:
            await guard.workspace(self._workspace_id, self._actor_id)

    @property
    def _postgres(self) -> bool:
        return self._session.get_bind().dialect.name == "postgresql"

    def _sources(
        self, scope: LibraryScope | None, *, current: bool, manage_own: bool = False,
    ) -> Subquery:
        none_id = sql_cast(null(), Uuid)
        none_text = sql_cast(null(), String)
        empty_tags = literal([], type_=JSON_DOCUMENT)
        sources: list[Select[Any]] = []
        if scope != "project":
            knowledge = (
                select(
                    KnowledgeEntry.id.label("source_id"), KnowledgeRevision.id.label("revision_id"),
                    literal("institution").label("scope"), literal("knowledge").label("kind"),
                    KnowledgeRevision.title.label("title"), KnowledgeRevision.tags.label("tags"),
                    KnowledgeEntry.allow_ai.label("allow_ai"),
                    KnowledgeEntry.ai_permission_revision.label("permission_revision"),
                    KnowledgeEntry.publication_status.label("status"),
                    KnowledgeEntry.version.label("version"),
                    KnowledgeOriginalRecord.mime_type.label("media_type"),
                    KnowledgeOriginalRecord.revision_id.is_not(None).label("has_original"),
                    none_id.label("preview_item_id"), none_id.label("extraction_id"),
                    (
                        (KnowledgeEntry.owner_user_id == self._actor_id)
                        & (KnowledgeEntry.workspace_id == self._workspace_id)
                    ).label("can_edit"),
                    KnowledgeEntry.owner_user_id.label("owner_id"),
                )
                .select_from(KnowledgeEntry)
                .join(User, User.id == KnowledgeEntry.owner_user_id)
                .join(KnowledgeRevision, and_(
                    KnowledgeRevision.entry_id == KnowledgeEntry.id,
                    KnowledgeRevision.owner_user_id == KnowledgeEntry.owner_user_id,
                ))
                .outerjoin(
                    KnowledgeOriginalRecord,
                    KnowledgeOriginalRecord.revision_id == KnowledgeRevision.id,
                )
                .where(User.is_active.is_(True))
            )
            published = (
                (KnowledgeEntry.publication_status == "published")
                & (KnowledgeRevision.publication_status == "published")
            )
            shared_projection = select(literal(1)).select_from(LibrarySearchChunk).where(
                LibrarySearchChunk.kind == "knowledge",
                LibrarySearchChunk.source_id == KnowledgeEntry.id,
                LibrarySearchChunk.revision_id == KnowledgeRevision.id,
                LibrarySearchChunk.owner_id == KnowledgeEntry.owner_user_id,
            ).exists()
            knowledge = knowledge.where(
                (KnowledgeEntry.owner_user_id == self._actor_id) | (published & shared_projection)
            )
            if current:
                knowledge = knowledge.where(
                    KnowledgeEntry.current_revision_id == KnowledgeRevision.id,
                    (published | (
                        (KnowledgeEntry.owner_user_id == self._actor_id)
                        & (KnowledgeEntry.workspace_id == self._workspace_id)
                    )) if manage_own else published,
                )
            shared_media = select(literal(1)).select_from(LibrarySearchChunk).where(
                LibrarySearchChunk.kind == "public_asset",
                LibrarySearchChunk.source_id == PublicAssetPublication.id,
                LibrarySearchChunk.revision_id == PublicAssetPublication.source_asset_version_id,
                LibrarySearchChunk.owner_id == PublicAssetPublication.owner_user_id,
            ).exists()
            publication = (
                select(
                    PublicAssetPublication.id, PublicAssetPublication.source_asset_version_id,
                    literal("institution"), literal("public_asset"),
                    PublicAssetPublication.safe_name,
                    func.coalesce(
                        PublicAssetPublication.safe_metadata["style_labels"], empty_tags,
                    ),
                    Asset.allow_ai,
                    Asset.ai_permission_revision,
                    PublicAssetPublication.status, PublicAssetPublication.revision,
                    none_text, literal(False), none_id, none_id,
                    ((PublicAssetPublication.owner_user_id == self._actor_id)
                     & (PublicAssetPublication.workspace_id == self._workspace_id)),
                    PublicAssetPublication.owner_user_id,
                )
                .select_from(PublicAssetPublication)
                .join(User, User.id == PublicAssetPublication.owner_user_id)
                .join(Asset, and_(
                    Asset.id == PublicAssetPublication.source_asset_id,
                    Asset.project_id == PublicAssetPublication.source_project_id,
                ))
                .where(
                    User.is_active.is_(True),
                    (PublicAssetPublication.owner_user_id == self._actor_id)
                    | ((PublicAssetPublication.status == "available") & shared_media),
                )
            )
            if current:
                publication = publication.where(PublicAssetPublication.status != "withdrawn")
            sources.extend((knowledge, publication))
        if self._project_id is not None and scope != "institution":
            owner_id = sql_cast(literal(self._actor_id), Uuid)
            files = (
                select(
                    ProjectFile.id.label("source_id"),
                    ProjectFileRevision.id.label("revision_id"),
                    literal("project").label("scope"), literal("project_file").label("kind"),
                    ProjectFileRevision.filename.label("title"), empty_tags.label("tags"),
                    ProjectFile.allow_ai.label("allow_ai"),
                    ProjectFile.ai_permission_revision.label("permission_revision"),
                    ProjectFileRevision.status.label("status"),
                    ProjectFile.version.label("version"),
                    ProjectFileRevision.mime_type.label("media_type"),
                    literal(True).label("has_original"), none_id.label("preview_item_id"),
                    ProjectFileRevision.current_extraction_id.label("extraction_id"),
                    literal(True).label("can_edit"),
                    owner_id.label("owner_id"),
                )
                .select_from(ProjectFile)
                .join(ProjectFileRevision, and_(
                    ProjectFileRevision.file_id == ProjectFile.id,
                    ProjectFileRevision.project_id == ProjectFile.project_id,
                ))
                .where(ProjectFile.project_id == self._project_id)
            )
            if current:
                files = files.where(
                    ProjectFile.detached_at.is_(None),
                    ProjectFileRevision.number == ProjectFile.content_version,
                )
            research = (
                select(
                    ResearchResult.id, ResearchResultRevision.id,
                    literal("project"), literal("research"),
                    func.coalesce(ResearchResultRevision.body["title"].as_string(),
                                  ResearchResultRevision.body["name"].as_string(), "研究记录"),
                    empty_tags, ResearchResult.allow_ai,
                    ResearchResult.ai_permission_revision,
                    ResearchResultRevision.verification, ResearchResult.version,
                    none_text, literal(False), none_id, none_id, literal(True),
                    owner_id,
                )
                .select_from(ResearchResult)
                .join(ResearchResultRevision, and_(
                    ResearchResultRevision.result_id == ResearchResult.id,
                    ResearchResultRevision.project_id == ResearchResult.project_id,
                ))
                .where(ResearchResult.project_id == self._project_id)
            )
            if current:
                research = research.where(
                    ResearchResult.current_revision_id == ResearchResultRevision.id,
                    ResearchResult.archived_at.is_(None),
                )
            sources.extend((files, research))
        return union_all(*sources).subquery()

    async def list_items(
        self, *, scope: LibraryScope | None = None, audience: LibraryAudience = "library",
        category: str | None = None, limit: int = 50, offset: int = 0,
    ) -> tuple[list[LibraryItem], int]:
        _validate_page(limit, offset, maximum=100)
        await self._authorize(scope)
        source = self._sources(scope, current=True, manage_own=audience == "library")
        select_items = select(source)
        if category is not None:
            select_items = select_items.where(self._category(source.c.tags, category))
        if audience == "director":
            chunk = LibrarySearchChunk
            ready = select(literal(1)).select_from(chunk).where(
                chunk.kind == source.c.kind,
                chunk.source_id == source.c.source_id,
                chunk.revision_id == source.c.revision_id,
                chunk.extraction_id.is_(None) | (chunk.extraction_id == source.c.extraction_id),
            ).exists()
            select_items = select_items.where(source.c.allow_ai.is_(True), ready)
        select_items = select_items.order_by(source.c.title, source.c.source_id)
        if audience == "library":
            count = await self._session.scalar(select(func.count()).select_from(
                select_items.order_by(None).subquery(),
            ))
            page = await self._session.execute(select_items.limit(limit).offset(offset))
            rows = page.mappings()
            return [await self._view_item(row) for row in rows], int(count or 0)

        # Permission inheritance can deny a SQL candidate. Never count denied rows.
        items: list[LibraryItem] = []
        matches = 0
        stream = await self._session.stream(select_items.execution_options(yield_per=64))
        async for batch in stream.mappings().partitions(64):
            for row in batch:
                if await self._director_allows(row):
                    if offset <= matches < offset + limit:
                        items.append(await self._view_item(row))
                    matches += 1
        return items, matches

    async def _view_item(self, row: RowMapping) -> LibraryItem:
        item = _item(row)
        if item.kind != "public_asset" or row["owner_id"] != self._actor_id:
            return item

        from app.assets.public_assets import PublicAssetService

        actor = await self._session.get(User, self._actor_id)
        if actor is None:
            raise NotFoundError("library owner not found")
        media = await PublicAssetService(self._session, actor=actor).read(item.source_id)
        preview = next((part for part in media.items if part.preview_available), None)
        return item.model_copy(update={
            "status": media.status,
            "media_type": preview.mime_type if preview else None,
            "preview_item_id": preview.id if preview else None,
        })

    async def project_reference_list(
        self, *, audience: LibraryAudience = "library", limit: int = 50, offset: int = 0,
    ) -> tuple[list[LibraryItem], int]:
        return await self.list_items(scope="project", audience=audience, limit=limit, offset=offset)

    def _category(self, column: Any, category: str) -> Any:
        if self._postgres:
            return column.op("@>")(literal([category], type_=JSON_DOCUMENT))
        tag = func.json_each(column).table_valued("value").alias("candidate_tag")
        return select(literal(1)).select_from(tag).where(tag.c.value == category).exists()

    def _chunks(self, scope: LibraryScope | None, *, current: bool) -> Select[Any]:
        source = self._sources(scope, current=current)
        return (
            select(
                LibrarySearchChunk.id.label("chunk_id"), source.c.scope, source.c.kind,
                LibrarySearchChunk.ordinal.label("chunk_index"),
                source.c.source_id, source.c.revision_id, LibrarySearchChunk.locator,
                LibrarySearchChunk.title, LibrarySearchChunk.tags, LibrarySearchChunk.content_hash,
                LibrarySearchChunk.text_content.label("text"), source.c.allow_ai, source.c.status,
            )
            .select_from(LibrarySearchChunk)
            .join(source, and_(
                source.c.kind == LibrarySearchChunk.kind,
                source.c.source_id == LibrarySearchChunk.source_id,
                source.c.revision_id == LibrarySearchChunk.revision_id,
                source.c.owner_id == LibrarySearchChunk.owner_id,
            ))
            .where(
                (LibrarySearchChunk.extraction_id.is_(None))
                | (LibrarySearchChunk.extraction_id == source.c.extraction_id)
                if current else literal(True)
            )
        )

    async def _director_allows(
        self, row: RowMapping, *, lock: bool = False, external: bool = False,
        session: AsyncSession | None = None,
    ) -> bool:
        if not row["allow_ai"] or ("text" in row and not public_text(row["text"])):
            return False
        try:
            await require_source_ai(
                self._session if session is None else session,
                kind=row["kind"], source_id=row["source_id"],
                revision_id=row["revision_id"], lock=lock,
                require_egress_declaration=external,
            )
        except (NotFoundError, ValidationAppError):
            return False
        return True

    async def search(
        self, query: str, *, scope: LibraryScope | None = None, category: str | None = None,
        audience: LibraryAudience = "library", limit: int = 12,
    ) -> list[SearchHit]:
        _validate_page(limit, 0, maximum=50)
        query = search_form(query)
        if not 1 <= len(query) <= 200:
            raise ValidationAppError("Invalid search query")
        await self._authorize(scope)
        chunk = LibrarySearchChunk
        indexable = self._chunks(scope, current=True)
        eligible = indexable
        if category is not None:
            eligible = eligible.where(self._category(chunk.tags, category))
        if audience == "director":
            eligible = eligible.where(self._sources_allow_ai(eligible))
        if self._postgres and len(query) >= 3:
            score = (
                func.word_similarity(query, chunk.search_text)
                + 0.7 * func.word_similarity(query, func.lower(chunk.title))
                + 0.4 * func.word_similarity(query, sql_cast(chunk.tags, Text))
            )
        else:
            contains = func.strpos if self._postgres else func.instr
            score = (
                sql_cast(contains(func.lower(chunk.title), query) > 0, Integer) * 1.7
                + sql_cast(contains(sql_cast(chunk.tags, Text), query) > 0, Integer) * 0.4
            )
        lexical = eligible.where(lexical_match(query, postgresql=self._postgres))
        rows = (await self._session.execute(
            lexical.add_columns(score.label("score"))
            .order_by(score.desc(), chunk.id).limit(max(64, limit * 4)),
        )).mappings().all()
        hits = [
            _hit(row) for row in rows if audience == "library" or await self._director_allows(row)
        ]
        if self._postgres and self._embedding is not None:
            async def authorizes(session: AsyncSession, row: RowMapping, external: bool) -> bool:
                return await self._director_allows(
                    row, lock=external, external=external, session=session,
                )

            semantic = await rank_vectors(
                self._session, embedding=self._embedding,
                scope=VectorScope(self._actor_id, self._workspace_id, self._project_id, scope),
                indexable=indexable.where(self._sources_allow_ai(indexable)),
                eligible=eligible.where(self._sources_allow_ai(eligible)), query=query,
                authorizes=authorizes, limit=limit * 4,
            )
            hits = fuse_ranks(hits, [_hit(row) for row in semantic])
        return hits[:limit]

    @staticmethod
    def _sources_allow_ai(statement: Select[Any]) -> Any:
        return statement.selected_columns.allow_ai.is_(True)

    async def read_chunk(
        self, chunk_id: UUID, *, audience: LibraryAudience = "library",
        expected_hash: str | None = None,
    ) -> SearchHit:
        row = await self._chunk_row(
            chunk_id, current=audience == "director", expected_hash=expected_hash,
        )
        if audience == "director" and not await self._director_allows(row, lock=True):
            raise NotFoundError("library chunk not found")
        return _hit(row)

    async def read_cited_chunk(self, chunk_id: UUID, *, expected_hash: str) -> SearchHit:
        """Read a preserved passage under the AI permissions that apply today."""
        row = await self._chunk_row(chunk_id, current=False, expected_hash=expected_hash)
        if (
            (row["kind"] == "knowledge" and row["status"] != "published")
            or not await self._director_allows(row, lock=True)
        ):
            raise NotFoundError("library chunk not found")
        return _hit(row)

    async def _chunk_row(
        self, chunk_id: UUID, *, current: bool, expected_hash: str | None,
    ) -> RowMapping:
        await self._authorize(None)
        row = (await self._session.execute(
            self._chunks(None, current=current).where(
                LibrarySearchChunk.id == chunk_id,
            )
        )).mappings().one_or_none()
        if row is None or expected_hash is not None and row["content_hash"] != expected_hash:
            raise NotFoundError("library chunk not found")
        return row

    async def list_chunks(
        self, source_id: UUID, revision_id: UUID | None = None, *,
        audience: LibraryAudience = "library",
        limit: int = 100, offset: int = 0,
    ) -> tuple[list[SearchHit], int]:
        _validate_page(limit, offset, maximum=200)
        await self._authorize(None)
        chunk = LibrarySearchChunk
        query = self._chunks(None, current=revision_id is None or audience == "director").where(
            chunk.source_id == source_id,
        ).order_by(chunk.ordinal, chunk.id)
        if revision_id is not None:
            query = query.where(chunk.revision_id == revision_id)
        if audience == "library":
            total = await self._session.scalar(select(func.count()).select_from(
                query.order_by(None).subquery(),
            ))
            rows = (await self._session.execute(query.limit(limit).offset(offset))).mappings()
            return [_hit(row) for row in rows], int(total or 0)
        candidates = (await self._session.execute(query)).mappings().all()
        hits = [_hit(row) for row in candidates if await self._director_allows(row)]
        return hits[offset:offset + limit], len(hits)


def _validate_page(limit: int, offset: int, *, maximum: int) -> None:
    if not 1 <= limit <= maximum or offset < 0:
        raise ValidationAppError("Invalid library page")


def _permission(row: RowMapping) -> LibraryPermission:
    return "ai_reference" if row["allow_ai"] else "internal_only"


def _item(row: RowMapping) -> LibraryItem:
    values = dict(row)
    del values["extraction_id"]
    del values["allow_ai"]
    del values["owner_id"]
    values["tags"] = values["tags"] or []
    return LibraryItem.model_validate({**values, "permission": _permission(row)})


def _hit(row: RowMapping) -> SearchHit:
    locator = dict(row["locator"])
    label = library_locator_label(locator)
    if label:
        locator["label"] = label
    return SearchHit(
        chunk_id=row["chunk_id"], chunk_index=row["chunk_index"],
        scope=cast(LibraryScope, row["scope"]),
        kind=cast(LibraryKind, row["kind"]), source_id=row["source_id"],
        revision_id=row["revision_id"], title=row["title"], locator=locator,
        content_hash=row["content_hash"], text=row["text"], score=float(row.get("score", 0)),
        tags=row["tags"], permission=_permission(row),
    )
