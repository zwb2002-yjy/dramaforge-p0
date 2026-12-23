"""Store and recheck the precise library passages used by the Director."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.library_contracts import LibraryKind, LibraryScope, SearchHit
from app.assets.library_locators import library_locator_label
from app.shared.errors import AppError, ValidationAppError
from app.shared.production_source_evidence import LibraryContextAccess

MAX_CITATIONS = 12


class LibraryReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: UUID
    revision_id: UUID
    scope: LibraryScope
    kind: LibraryKind
    chunk_id: UUID | None = None
    content_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    origin_turn_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

    @classmethod
    def passage(cls, hit: SearchHit) -> LibraryReference:
        return cls(
            doc_id=hit.source_id, revision_id=hit.revision_id, chunk_id=hit.chunk_id,
            scope=hit.scope, kind=hit.kind, content_hash=hit.content_hash,
        )

    def matches_passage(self, hit: SearchHit) -> bool:
        return self.same_source(LibraryReference.passage(hit))

    def same_source(self, other: LibraryReference) -> bool:
        return self.model_dump(exclude={"origin_turn_id"}) == other.model_dump(
            exclude={"origin_turn_id"},
        )

    def production_access(self) -> LibraryContextAccess:
        return LibraryContextAccess(
            doc_id=self.doc_id, revision_id=self.revision_id, source_kind=self.kind,
            scope=self.scope, chunk_id=self.chunk_id, content_hash=self.content_hash,
        )


class LibraryCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: UUID
    revision_id: UUID
    scope: LibraryScope
    kind: LibraryKind
    chunk_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    title: str
    locator: str

    @classmethod
    def from_hit(cls, hit: SearchHit) -> LibraryCitation:
        locator = library_locator_label(hit.locator) or f"第 {hit.chunk_index + 1} 段"
        return cls(
            **LibraryReference.passage(hit).model_dump(),
            title=hit.title, locator=locator,
        )


async def select_citations(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    refs: Sequence[LibraryReference], requested: Sequence[UUID] | None = None,
) -> list[dict[str, Any]]:
    from app.assets.source_retrieval import SourceRetrieval

    chosen: list[dict[str, Any]] = []
    if not refs or (requested is not None and not requested):
        return chosen
    by_chunk = {ref.chunk_id: ref for ref in refs if ref.chunk_id is not None}
    identities = requested if requested is not None else tuple(by_chunk)
    retrieval = SourceRetrieval(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
    )
    for chunk_id in list(dict.fromkeys(identities))[:MAX_CITATIONS]:
        ref = by_chunk.get(chunk_id)
        if ref is None or ref.content_hash is None:
            continue
        try:
            hit = await retrieval.read_chunk(
                chunk_id, audience="director", expected_hash=ref.content_hash,
            )
        except AppError:
            continue
        if ref.matches_passage(hit):
            chosen.append(LibraryCitation.from_hit(hit).model_dump(mode="json"))
    return chosen


async def visible_citations(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    stored: object,
) -> list[dict[str, Any]]:
    from app.assets.source_retrieval import SourceRetrieval

    if not isinstance(stored, list):
        return []
    retrieval = SourceRetrieval(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
    )
    chosen = []
    seen = set()
    for value in stored[:MAX_CITATIONS]:
        try:
            citation = LibraryCitation.model_validate(value)
            if citation.chunk_id in seen:
                continue
            ref = LibraryReference.model_validate(
                citation.model_dump(exclude={"title", "locator"}),
            )
            hit = await retrieval.read_cited_chunk(
                citation.chunk_id, expected_hash=citation.content_hash,
            )
        except (AppError, ValidationError):
            continue
        if ref.matches_passage(hit):
            chosen.append(LibraryCitation.from_hit(hit).model_dump(mode="json"))
            seen.add(citation.chunk_id)
    return chosen


async def validate_library_references(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    refs: Sequence[LibraryReference],
    required_uses: frozenset[str] = frozenset({"research"}),
    frozen_render: bool = False,
    require_egress_declaration: bool = False,
) -> None:
    from app.assets.source_permissions import require_source_ai
    from app.assets.source_retrieval import SourceRetrieval

    retrieval = SourceRetrieval(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
    )
    checked = set()
    for ref in refs:
        doc_revision = (ref.kind, ref.doc_id, ref.revision_id)
        if doc_revision not in checked:
            await require_source_ai(
                session, kind=ref.kind, source_id=ref.doc_id, revision_id=ref.revision_id,
                lock=True, required_uses=required_uses,
                require_egress_declaration=require_egress_declaration,
            )
            checked.add(doc_revision)
        if (
            frozen_render and ref.kind == "knowledge" and ref.chunk_id is not None
            and session.get_bind().dialect.name == "postgresql"
        ):
            selection: dict[str, object] = {
                "content_hash": ref.content_hash, "source_revisions": {},
                "access": ref.production_access().model_dump(mode="json"),
            }
            valid = await session.scalar(text("""
                SELECT app.context_library_matches(
                    :project, CAST(:selection AS jsonb), true, CAST(:purposes AS text[])
                )
            """), {
                "project": project_id, "selection": json.dumps(selection),
                "purposes": sorted(required_uses - {"research"}),
            })
        elif ref.chunk_id is None:
            hits, _ = await retrieval.list_chunks(
                ref.doc_id, ref.revision_id, audience="director", limit=1,
            )
            valid = bool(hits) and (
                hits[0].scope, hits[0].kind, hits[0].source_id, hits[0].revision_id,
            ) == (ref.scope, ref.kind, ref.doc_id, ref.revision_id)
        else:
            hit = await retrieval.read_chunk(
                ref.chunk_id, audience="director", expected_hash=ref.content_hash,
            )
            valid = ref.matches_passage(hit)
        if not valid:
            raise ValidationAppError(
                "资料片段已更新或不再允许 AI 引用",
                details={"code": "CONTEXT_SOURCE_UNPROVEN"},
            )
