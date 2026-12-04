"""Institution originals and the two library views over the versioned write services."""

from collections.abc import AsyncIterator
from mimetypes import guess_type
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import ProjectAccessGuard
from app.access.models import User
from app.assets.knowledge import KnowledgeService
from app.assets.knowledge_models import KnowledgeEntry, KnowledgeRevision
from app.assets.library_contracts import (
    KnowledgeOriginal,
    LibraryItem,
    LibraryPermission,
    LibraryScope,
)
from app.assets.library_index import SourcePart
from app.assets.library_models import KnowledgeOriginalRecord
from app.assets.source_blocks import BlockSource, parse_original
from app.assets.source_parser import (
    SourceParseError,
    processor_profile_revision,
    source_upload_limit,
)
from app.assets.source_retrieval import SourceRetrieval
from app.shared.errors import AppError, NotFoundError, ValidationAppError
from app.storage.materialized import MediaTransferError, MediaTransferLimitError, materialize_stream
from app.storage.minio_store import ObjectStore, get_object_store


class LibraryService:
    def __init__(
        self, session: AsyncSession, *, actor: User, workspace_id: UUID,
        project_id: UUID | None = None, store: ObjectStore | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._workspace_id = workspace_id
        self._project_id = project_id
        self._store = store

    async def list_items(
        self, *, scope: LibraryScope | None = None, category: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> tuple[list[LibraryItem], int]:
        retrieval = SourceRetrieval(
            self._session, actor_id=self._actor.id, workspace_id=self._workspace_id,
            project_id=self._project_id,
        )
        return await retrieval.list_items(
            scope=scope, category=category, limit=limit, offset=offset,
        )

    async def save_knowledge(
        self, *, title: str, text: str, request_key: str, tags: list[str] | None = None,
        permission: LibraryPermission | None = None, entry_id: UUID | None = None,
        expected_version: int | None = None,
    ) -> LibraryItem:
        await ProjectAccessGuard(self._session).workspace(
            self._workspace_id, self._actor.id, action="write",
        )
        if (entry_id is None) != (expected_version is None):
            raise ValidationAppError("Library updates require the current visible version")
        knowledge = KnowledgeService(self._session, actor=self._actor)
        flags = None if permission is None else permission == "ai_reference"
        if entry_id is None:
            receipt = await knowledge.create_entry(
                workspace_id=self._workspace_id, kind="summary", title=title,
                body={"text": text}, allowed_uses=None, public_source_notes=None,
                source_links=[], operation="publish", request_key=request_key,
                tags=tags, allow_ai=flags,
            )
        else:
            assert expected_version is not None
            receipt = await knowledge.append_revision(
                entry_id, expected_version=expected_version, title=title, body={"text": text},
                allowed_uses=None, public_source_notes=None, source_links=[],
                operation="publish", request_key=request_key, tags=tags,
            )
        return await self._knowledge_item(receipt.revision_id)

    async def upload_knowledge(
        self, *, filename: str, data: AsyncIterator[bytes], request_key: str,
        title: str | None = None, tags: list[str] | None = None,
        permission: LibraryPermission = "ai_reference",
    ) -> LibraryItem:
        guard = ProjectAccessGuard(self._session)

        async def check_scope() -> None:
            await guard.workspace(self._workspace_id, self._actor.id, action="write")

        await check_scope()
        if not filename.strip() or len(filename) > 260 or any(c in filename for c in "\x00/\\"):
            raise ValidationAppError("Invalid library original filename")
        store = self._store or get_object_store()
        with TemporaryDirectory(prefix="df-knowledge-") as directory:
            try:
                original = await materialize_stream(
                    data, destination=Path(directory) / "original",
                    max_bytes=source_upload_limit(filename),
                )
            except MediaTransferLimitError as exc:
                raise AppError(
                    code="SOURCE_TOO_LARGE", message="Source exceeds upload limit", status_code=413,
                ) from exc
            except MediaTransferError as exc:
                raise ValidationAppError("Library original could not be read") from exc
            source = BlockSource(
                None, uuid5(NAMESPACE_URL, f"{self._actor.id}/{filename}/{original.content_hash}"),
                1, original.content_hash, processor_profile_revision(), owner_id=self._actor.id,
            )
            try:
                parsed = await parse_original(
                    original.path, filename=filename, store=store, source=source,
                    check_source=check_scope,
                )
            except SourceParseError as exc:
                raise ValidationAppError(
                    "Library original could not be parsed", details={"code": exc.code},
                ) from exc
            if parsed is None:
                raise ValidationAppError("Library original processing did not finish")
            object_key = f"knowledge/{self._actor.id}/originals/{original.content_hash}"
            stored = await store.put_file(
                object_key=object_key, path=original.path, mime_type="application/octet-stream",
            )
            if (stored.content_hash, stored.byte_size, stored.object_key) != (
                original.content_hash, original.byte_size, object_key,
            ):
                raise ValidationAppError("Library storage integrity mismatch")

        source_parts = tuple(SourcePart(fragment.text, {
            **fragment.locator, "ordinal": fragment.ordinal,
            **({"section": fragment.evidence_meta["section"]}
               if "section" in fragment.evidence_meta else {}),
        }) for fragment in parsed.fragments)
        await check_scope()
        receipt = await KnowledgeService(self._session, actor=self._actor).create_entry(
            workspace_id=self._workspace_id, kind="summary", title=title or filename[:240],
            body={"text": "机构资料原件"}, allowed_uses=None, public_source_notes=None,
            source_links=[], operation="publish", request_key=request_key,
            tags=tags, allow_ai=permission == "ai_reference", original_parts=source_parts,
            original=KnowledgeOriginalRecord(
                filename=filename, mime_type=guess_type(filename)[0] or "application/octet-stream",
                byte_size=stored.byte_size, content_hash=stored.content_hash,
                object_key=stored.object_key, parser_version=parsed.parser_version,
            ),
        )
        return await self._knowledge_item(receipt.revision_id)

    async def knowledge_original(self, revision_id: UUID) -> KnowledgeOriginal:
        await ProjectAccessGuard(self._session).workspace(self._workspace_id, self._actor.id)
        row = await self._session.scalar(
            select(KnowledgeOriginalRecord)
            .join(KnowledgeRevision, KnowledgeRevision.id == KnowledgeOriginalRecord.revision_id)
            .join(KnowledgeEntry, and_(
                KnowledgeEntry.id == KnowledgeRevision.entry_id,
                KnowledgeEntry.owner_user_id == KnowledgeRevision.owner_user_id,
            ))
            .join(User, User.id == KnowledgeEntry.owner_user_id)
            .where(
                KnowledgeOriginalRecord.revision_id == revision_id,
                User.is_active.is_(True),
                or_(
                    KnowledgeEntry.owner_user_id == self._actor.id,
                    and_(
                        KnowledgeEntry.publication_status == "published",
                        KnowledgeRevision.publication_status == "published",
                    ),
                ),
            )
        )
        if row is None:
            raise NotFoundError("library original not found")
        return KnowledgeOriginal(row.filename, row.mime_type, row.byte_size, row.content_hash,
                                 row.object_key)

    async def _knowledge_item(self, revision_id: UUID) -> LibraryItem:
        entry, revision, original = (await self._session.execute(
            select(KnowledgeEntry, KnowledgeRevision, KnowledgeOriginalRecord)
            .join(KnowledgeRevision, KnowledgeRevision.entry_id == KnowledgeEntry.id)
            .outerjoin(
                KnowledgeOriginalRecord,
                KnowledgeOriginalRecord.revision_id == KnowledgeRevision.id,
            )
            .where(
                KnowledgeRevision.id == revision_id, KnowledgeEntry.owner_user_id == self._actor.id,
            )
        )).one()
        return LibraryItem(
            source_id=entry.id, revision_id=revision.id, scope="institution", kind="knowledge",
            title=revision.title, tags=revision.tags,
            permission="ai_reference" if entry.allow_ai else "internal_only",
            permission_revision=entry.ai_permission_revision,
            status=revision.publication_status, version=revision.result_entry_version,
            media_type=original.mime_type if original is not None else None,
            has_original=original is not None, can_edit=entry.workspace_id == self._workspace_id,
        )
