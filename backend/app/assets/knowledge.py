"""Owner-scoped cultural knowledge: explicit drafts, published snapshots and withdrawal.

Knowledge belongs to the user across Workspaces (N05). Every decision appends one
immutable revision and moves the entry pointer/version/status in the same transaction;
a replay returns the original receipt, a stale expected version is refused, and
published content is never silently replaced by a draft. Private source links are only
read through the originating project, never through cross-project read models.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.assets.domain_events import emit
from app.assets.knowledge_models import (
    KNOWLEDGE_KINDS,
    KnowledgeEntry,
    KnowledgeRevision,
    KnowledgeSourceLink,
)
from app.assets.knowledge_public import (
    KnowledgeRevisionRead,
    canonical_body,
    canonical_note,
    lock_write_scope,
    public_text,
    shared_revisions,
)
from app.assets.knowledge_sources import KnowledgeSources, SourceLinkInput
from app.assets.library_index import (
    IndexedSource,
    SourcePart,
    index_source,
    lexical_match,
    retain_original_index,
    visible_text,
)
from app.assets.library_models import KnowledgeOriginalRecord, LibrarySearchChunk
from app.assets.research_bodies import content_hash, summary_text
from app.assets.source_use_models import USE_PURPOSES
from app.shared.errors import AppError, NotFoundError, ValidationAppError

MAX_SOURCE_LINKS = 20
DEFAULT_LIBRARY_USES = [
    "research", "creation", "external_processing", "export", "library_reference",
]


class KnowledgeConflictError(AppError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code=code, message=message, status_code=409)


@dataclass(frozen=True)
class PublicSourceNote:
    label: str
    public_url: str | None = None
    locator_note: str | None = None


@dataclass(frozen=True)
class KnowledgeMutationReceipt:
    entry_id: UUID
    revision_id: UUID
    result_entry_version: int
    publication_status: str
    content_hash: str


def _hash(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _request_body(kind: str, canonical: dict[str, object]) -> dict[str, object]:
    # Existing event receipts hashed the empty research relationship defaults.
    # Preserve replay identity; these fields never enter a knowledge revision.
    if kind == "event":
        return {**canonical, "related_person_ids": [], "related_place_ids": []}
    return canonical


def _validate_uses(values: list[str]) -> list[str]:
    uses = sorted({str(value) for value in values})
    if any(value not in USE_PURPOSES for value in uses):
        raise ValidationAppError(
            "Unsupported knowledge use", details={"code": "KNOWLEDGE_USE_INVALID"}
        )
    return uses


def _validate_notes(values: list[PublicSourceNote]) -> list[dict[str, object]]:
    if len(values) > 20:
        raise ValidationAppError("Too many public source notes")
    return [canonical_note(asdict(note)) for note in values]


def _validate_tags(tags: list[str] | None) -> list[str] | None:
    if tags is None:
        return None
    if len(tags) > 30 or any(
        not 1 <= len(tag.strip()) <= 60 or not public_text(tag) for tag in tags
    ):
        raise ValidationAppError("Invalid library tags")
    return list(dict.fromkeys(tag.strip() for tag in tags))


class KnowledgeService:
    """Caller owns commit; every operation is owner-scoped, never project-scoped."""

    def __init__(self, session: AsyncSession, *, actor: User) -> None:
        self.session = session
        self.actor = actor
        self.sources = KnowledgeSources(session, actor)

    async def _entry(self, entry_id: UUID, *, lock: bool = False) -> KnowledgeEntry:
        query = select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.owner_user_id == self.actor.id,
        )
        if lock:
            query = query.with_for_update()
        entry = await self.session.scalar(query.execution_options(populate_existing=True))
        if entry is None:
            raise NotFoundError("knowledge entry not found")
        return entry

    async def _replay(self, request_key: str, request_hash: str) -> KnowledgeRevision | None:
        existing = await self.session.scalar(
            select(KnowledgeRevision).where(
                KnowledgeRevision.owner_user_id == self.actor.id,
                KnowledgeRevision.request_key == request_key,
            )
        )
        if existing is None:
            return None
        if existing.request_hash != request_hash:
            raise KnowledgeConflictError(
                "KNOWLEDGE_REQUEST_KEY_REUSED",
                "Knowledge request key already used for a different decision",
            )
        return existing

    async def _next_number(self, entry_id: UUID) -> int:
        current = await self.session.scalar(
            select(func.max(KnowledgeRevision.number)).where(
                KnowledgeRevision.owner_user_id == self.actor.id,
                KnowledgeRevision.entry_id == entry_id,
            )
        )
        return int(current or 0) + 1

    def _require_edit_workspace(self, workspace_id: UUID) -> None:
        selected = self.session.info.get("selected_workspace_id")
        if selected is not None and selected != workspace_id:
            raise NotFoundError("knowledge entry not found")

    async def _workspace(self, workspace_id: UUID) -> Workspace:
        self._require_edit_workspace(workspace_id)
        workspace = await self.session.scalar(
            select(Workspace).where(
                Workspace.id == workspace_id, Workspace.owner_user_id == self.actor.id
            )
        )
        if workspace is None:
            raise NotFoundError("workspace not found")
        return workspace

    async def _publication_sources(
        self,
        inputs: list[SourceLinkInput],
        uses: list[str],
        operation: str,
        previous: UUID | None = None,
    ) -> tuple[set[SourceLinkInput], dict[UUID, UUID]]:
        links = set(inputs)
        if len(links) != len(inputs):
            raise ValidationAppError(
                "Duplicate source link", details={"code": "KNOWLEDGE_SOURCE_DUPLICATE"}
            )
        if previous is not None:
            inherited = await self.sources.stored({previous})
            links.update(inherited.get(previous, set()))
        if len(links) > MAX_SOURCE_LINKS:
            raise ValidationAppError("Too many source links")
        scopes = await self.sources.resolve(
            links,
            uses=set(uses) if operation == "publish" else None,
            lock=True,
            explicit=inputs,
        )
        return links, scopes

    async def create_entry(
        self,
        *,
        workspace_id: UUID,
        kind: str,
        title: str,
        body: object,
        allowed_uses: list[str] | None,
        public_source_notes: list[PublicSourceNote] | None,
        source_links: list[SourceLinkInput],
        operation: str,
        request_key: str,
        tags: list[str] | None = None,
        allow_ai: bool | None = None,
        original: KnowledgeOriginalRecord | None = None,
        original_parts: tuple[SourcePart, ...] = (),
    ) -> KnowledgeMutationReceipt:
        if kind not in KNOWLEDGE_KINDS:
            raise ValidationAppError("Unknown knowledge kind")
        if operation not in {"save_draft", "publish"}:
            raise ValidationAppError("Invalid knowledge operation")
        if not 1 <= len(title) <= 240 or not public_text(title):
            raise ValidationAppError("Knowledge title is invalid")
        if not 1 <= len(request_key) <= 160:
            raise ValidationAppError("Invalid knowledge request key")
        await self._workspace(workspace_id)
        canonical = canonical_body(kind, body)
        uses = _validate_uses(
            allowed_uses if allowed_uses is not None else
            DEFAULT_LIBRARY_USES if not source_links else [],
        )
        notes = _validate_notes(public_source_notes or [])
        tags = _validate_tags(tags)
        library_fields = []
        if tags is not None or allow_ai is not None or original is not None:
            library_fields.append([tags, allow_ai, original.content_hash if original else None])
        request_hash = _hash(
            [
                "create",
                kind,
                title,
                _request_body(kind, canonical),
                uses,
                notes,
                operation,
                [(str(link.project_id), str(link.research_revision_id)) for link in source_links],
                *library_fields,
            ]
        )
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            entry = await self._entry(replay.entry_id)
            return self._receipt(entry, replay)
        links, scopes = await self._publication_sources(source_links, uses, operation)
        await lock_write_scope(self.session, self.actor.id, canonical)
        entry = KnowledgeEntry(
            owner_user_id=self.actor.id,
            workspace_id=workspace_id,
            kind=kind,
            version=1,
            publication_status="draft",
            allow_ai=True if allow_ai is None else allow_ai,
        )
        self.session.add(entry)
        await self.session.flush()
        status = "published" if operation == "publish" else "draft"
        revision = KnowledgeRevision(
            owner_user_id=self.actor.id,
            entry_id=entry.id,
            number=1,
            title=title,
            tags=tags or [],
            body=canonical,
            content_hash=content_hash(canonical),
            allowed_uses=uses,
            public_source_notes=notes,
            operation=operation,
            publication_status=status,
            expected_entry_version=1,
            result_entry_version=2,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        await self.sources.persist(revision.id, links, scopes)
        if original is not None:
            original.revision_id = revision.id
            self.session.add(original)
        await self._index_saved_entry(entry, revision, original_parts=original_parts)
        entry.current_revision_id = revision.id
        entry.version = 2
        entry.publication_status = status
        await self.session.flush()
        await self.session.refresh(entry)
        await self._emit_decision(entry, revision, operation)
        return self._receipt(entry, revision)

    async def append_revision(
        self,
        entry_id: UUID,
        *,
        expected_version: int,
        title: str,
        body: object,
        allowed_uses: list[str] | None,
        public_source_notes: list[PublicSourceNote] | None,
        source_links: list[SourceLinkInput],
        operation: str,
        request_key: str,
        tags: list[str] | None = None,
        allow_ai: bool | None = None,
    ) -> KnowledgeMutationReceipt:
        if operation not in {"save_draft", "publish"}:
            raise ValidationAppError("Invalid knowledge operation")
        if not 1 <= len(title) <= 240 or not 1 <= len(request_key) <= 160 or not public_text(title):
            raise ValidationAppError("Knowledge title or request key is invalid")
        entry = await self._entry(entry_id)
        self._require_edit_workspace(entry.workspace_id)
        canonical = canonical_body(entry.kind, body)
        requested_uses = _validate_uses(allowed_uses) if allowed_uses is not None else None
        requested_notes = (
            _validate_notes(public_source_notes) if public_source_notes is not None else None
        )
        tags = _validate_tags(tags)
        library_fields = [[tags, allow_ai]] if tags is not None or allow_ai is not None else []
        request_hash = _hash(
            [
                "append",
                str(entry_id),
                expected_version,
                title,
                _request_body(entry.kind, canonical),
                requested_uses,
                requested_notes,
                operation,
                [(str(link.project_id), str(link.research_revision_id)) for link in source_links],
                *library_fields,
            ]
        )
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(entry, replay)
        self._require_decision(entry, expected_version=expected_version)
        previous = (
            await self.session.get(KnowledgeRevision, entry.current_revision_id)
            if entry.current_revision_id is not None else None
        )
        uses = requested_uses if requested_uses is not None else [
            str(value) for value in (previous.allowed_uses if previous else [])
        ]
        notes = requested_notes if requested_notes is not None else (
            list(previous.public_source_notes) if previous else []
        )
        links, scopes = await self._publication_sources(
            source_links, uses, operation, entry.current_revision_id
        )
        await lock_write_scope(self.session, self.actor.id, canonical, entry_id)
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(entry, replay)
        self._require_decision(entry, expected_version=expected_version)
        if entry.publication_status == "published" and operation == "save_draft":
            raise KnowledgeConflictError(
                "KNOWLEDGE_PUBLISHED_REQUIRES_PUBLISH",
                "A published entry only changes through an explicit publish decision",
            )
        status = "published" if operation == "publish" else "draft"
        revision = KnowledgeRevision(
            owner_user_id=self.actor.id,
            entry_id=entry.id,
            number=await self._next_number(entry.id),
            title=title,
            tags=tags if tags is not None else list(previous.tags if previous else []),
            body=canonical,
            content_hash=content_hash(canonical),
            allowed_uses=uses,
            public_source_notes=notes,
            operation=operation,
            publication_status=status,
            expected_entry_version=entry.version,
            result_entry_version=entry.version + 1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        await self.sources.persist(revision.id, links, scopes)
        await self._index_saved_entry(entry, revision, previous=previous)
        if allow_ai is not None:
            entry.allow_ai = allow_ai
        entry.current_revision_id = revision.id
        entry.version = revision.result_entry_version
        entry.publication_status = status
        entry.withdrawn_at = None
        await self.session.flush()
        await self.session.refresh(entry)
        await self._emit_decision(entry, revision, operation)
        return self._receipt(entry, revision)

    async def _index_saved_entry(
        self, entry: KnowledgeEntry, revision: KnowledgeRevision, *,
        previous: KnowledgeRevision | None = None, original_parts: tuple[SourcePart, ...] = (),
    ) -> None:
        (view,) = await shared_revisions(self.session, self.actor.id, entry.kind, [revision])
        source = IndexedSource(
            owner_id=self.actor.id, kind="knowledge", source_id=entry.id,
            revision_id=revision.id, title=view.title, tags=tuple(revision.tags),
        )
        original = (
            await self.session.get(KnowledgeOriginalRecord, previous.id) if previous else None
        )
        if original is not None:
            self.session.add(KnowledgeOriginalRecord(
                revision_id=revision.id, filename=original.filename, mime_type=original.mime_type,
                byte_size=original.byte_size, content_hash=original.content_hash,
                object_key=original.object_key, parser_version=original.parser_version,
            ))
            await retain_original_index(
                self.session, previous_id=original.revision_id, source=source,
            )
        else:
            await index_source(self.session, source, original_parts or (
                SourcePart(visible_text(view.body), {"kind": "section", "section": "正文"}),
            ))

    async def withdraw(
        self, entry_id: UUID, *, expected_version: int, request_key: str
    ) -> KnowledgeMutationReceipt:
        if not 1 <= len(request_key) <= 160:
            raise ValidationAppError("Invalid knowledge request key")
        entry = await self._entry(entry_id, lock=True)
        self._require_edit_workspace(entry.workspace_id)
        current = (
            await self.session.get(KnowledgeRevision, entry.current_revision_id)
            if entry.current_revision_id is not None
            else None
        )
        if current is None:
            raise KnowledgeConflictError(
                "KNOWLEDGE_WITHDRAW_WITHOUT_CONTENT", "Nothing to withdraw"
            )
        request_hash = _hash(["withdraw", str(entry_id), expected_version])
        replay = await self._replay(request_key, request_hash)
        if replay is not None:
            return self._receipt(entry, replay)
        self._require_decision(entry, expected_version=expected_version)
        if entry.publication_status == "withdrawn":
            raise KnowledgeConflictError(
                "KNOWLEDGE_ALREADY_WITHDRAWN", "The entry is already withdrawn"
            )
        shared = (await shared_revisions(self.session, self.actor.id, entry.kind, [current]))[0]
        revision = KnowledgeRevision(
            owner_user_id=self.actor.id,
            entry_id=entry.id,
            number=await self._next_number(entry.id),
            title=shared.title,
            body=shared.body,
            content_hash=content_hash(shared.body),
            allowed_uses=shared.allowed_uses,
            public_source_notes=shared.public_source_notes,
            operation="withdraw",
            publication_status="withdrawn",
            expected_entry_version=entry.version,
            result_entry_version=entry.version + 1,
            request_key=request_key,
            request_hash=request_hash,
        )
        self.session.add(revision)
        await self.session.flush()
        # Withdrawal remains possible after permission loss and retains private provenance.
        inherited = (await self.sources.stored({current.id})).get(current.id, set())
        scopes = await self.sources.resolve(inherited, uses=None, lock=False)
        await self.sources.persist(revision.id, inherited, scopes)
        entry.current_revision_id = revision.id
        entry.version = revision.result_entry_version
        entry.publication_status = "withdrawn"
        entry.withdrawn_at = datetime.now(UTC)
        await self.session.flush()
        await self.session.refresh(entry)
        await self._emit_decision(entry, revision, "withdraw")
        return self._receipt(entry, revision)

    async def _emit_decision(
        self, entry: KnowledgeEntry, revision: KnowledgeRevision, operation: str
    ) -> None:
        event_type = {
            "save_draft": "knowledge.entry.drafted",
            "publish": "knowledge.entry.published",
            "withdraw": "knowledge.entry.withdrawn",
        }[operation]
        await emit(
            self.session,
            project_id=None,
            aggregate_type="KnowledgeEntry",
            aggregate_id=entry.id,
            event_type=event_type,
            payload={
                "entry_id": str(entry.id),
                "revision_id": str(revision.id),
                "kind": entry.kind,
                "operation": operation,
                "publication_status": entry.publication_status,
                "version": entry.version,
                "content_hash": revision.content_hash,
            },
            actor_id=self.actor.id,
        )

    def _require_decision(self, entry: KnowledgeEntry, *, expected_version: int) -> None:
        if entry.version != expected_version:
            raise KnowledgeConflictError(
                "KNOWLEDGE_STALE_VERSION", "Knowledge entry version changed; reload first"
            )

    def _receipt(
        self, entry: KnowledgeEntry, revision: KnowledgeRevision
    ) -> KnowledgeMutationReceipt:
        return KnowledgeMutationReceipt(
            entry_id=entry.id,
            revision_id=revision.id,
            result_entry_version=revision.result_entry_version,
            publication_status=revision.publication_status,
            content_hash=revision.content_hash,
        )

    async def read_entry(self, entry_id: UUID) -> KnowledgeEntry:
        return await self._entry(entry_id)

    async def read_revision(self, revision_id: UUID) -> KnowledgeRevisionRead:
        revision = await self.session.scalar(
            select(KnowledgeRevision).where(
                KnowledgeRevision.id == revision_id,
                KnowledgeRevision.owner_user_id == self.actor.id,
            )
        )
        if revision is None:
            raise NotFoundError("knowledge revision not found")
        entry = await self._entry(revision.entry_id)
        return (await shared_revisions(self.session, self.actor.id, entry.kind, [revision]))[0]

    async def list_revisions(
        self, entry_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> tuple[list[KnowledgeRevisionRead], int]:
        entry = await self._entry(entry_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid knowledge revision page")
        condition = [
            KnowledgeRevision.owner_user_id == self.actor.id,
            KnowledgeRevision.entry_id == entry_id,
        ]
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(KnowledgeRevision).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(KnowledgeRevision)
                .where(*condition)
                .order_by(KnowledgeRevision.number.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        return await shared_revisions(self.session, self.actor.id, entry.kind, rows), total

    async def list_entries(
        self,
        *,
        kind: str | None = None,
        status: str = "published",
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[KnowledgeEntry], int]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid knowledge page")
        if kind is not None and kind not in KNOWLEDGE_KINDS:
            raise ValidationAppError("Unknown knowledge kind")
        if status not in {"published", "draft", "withdrawn"}:
            raise ValidationAppError("Unknown knowledge status")
        condition = [
            KnowledgeEntry.owner_user_id == self.actor.id,
            KnowledgeEntry.publication_status == status,
        ]
        if kind is not None:
            condition.append(KnowledgeEntry.kind == kind)
        if query:
            if len(query) > 200:
                raise ValidationAppError("Knowledge query is too long")
            condition.append(exists().where(
                LibrarySearchChunk.kind == "knowledge",
                LibrarySearchChunk.owner_id == self.actor.id,
                LibrarySearchChunk.source_id == KnowledgeEntry.id,
                LibrarySearchChunk.revision_id == KnowledgeEntry.current_revision_id,
                lexical_match(
                    query, postgresql=self.session.get_bind().dialect.name == "postgresql",
                ),
            ))
        total = int(
            await self.session.scalar(
                select(func.count()).select_from(KnowledgeEntry).where(*condition)
            )
            or 0
        )
        rows = list(
            await self.session.scalars(
                select(KnowledgeEntry)
                .where(*condition)
                .order_by(KnowledgeEntry.created_at, KnowledgeEntry.id)
                .offset(offset)
                .limit(limit)
            )
        )
        return rows, total

    async def source_links(
        self, revision_id: UUID, *, project_id: UUID
    ) -> list[KnowledgeSourceLink]:
        """Private provenance is only readable through the originating project."""
        await self.read_revision(revision_id)
        project = await self.session.scalar(
            select(Project).where(
                Project.id == project_id,
                Project.deleted_at.is_(None),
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
            raise NotFoundError("source project not found")
        return list(
            await self.session.scalars(
                select(KnowledgeSourceLink).where(
                    KnowledgeSourceLink.owner_user_id == self.actor.id,
                    KnowledgeSourceLink.knowledge_revision_id == revision_id,
                    KnowledgeSourceLink.project_id == project.id,
                )
            )
        )


__all__ = [
    "KnowledgeConflictError",
    "KnowledgeMutationReceipt",
    "KnowledgeService",
    "PublicSourceNote",
    "SourceLinkInput",
    "summary_text",
]
