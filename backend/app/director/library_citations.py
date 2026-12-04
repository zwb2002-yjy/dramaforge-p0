"""Store and recheck the precise library passages used by the Director."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.library_contracts import LibraryKind, LibraryScope, SearchHit
from app.shared.errors import AppError, ValidationAppError

MAX_CITATIONS = 12


class LibraryReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: UUID
    revision_id: UUID
    scope: LibraryScope
    kind: LibraryKind
    chunk_id: UUID | None = None
    content_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def passage(cls, hit: SearchHit) -> LibraryReference:
        return cls(
            doc_id=hit.source_id, revision_id=hit.revision_id, chunk_id=hit.chunk_id,
            scope=hit.scope, kind=hit.kind, content_hash=hit.content_hash,
        )


class LibraryCitation(LibraryReference):
    chunk_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    title: str
    locator: str

    @classmethod
    def from_hit(cls, hit: SearchHit) -> LibraryCitation:
        location = hit.locator
        page = location.get("page")
        heading = location.get("heading")
        locator = []
        if type(page) is int:
            locator.append(f"第 {page} 页")
        if isinstance(heading, str) and heading.strip():
            locator.append(heading.strip())
        if not locator:
            locator.append(f"第 {hit.chunk_index + 1} 段")
        return cls(
            **LibraryReference.passage(hit).model_dump(),
            title=hit.title, locator=" · ".join(locator) or "正文",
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
        if hit is not None and LibraryReference.passage(hit) == ref:
            chosen.append(LibraryCitation.from_hit(hit).model_dump(mode="json"))
    return chosen


async def visible_citations(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    stored: object,
) -> list[dict[str, Any]]:
    if not isinstance(stored, list):
        return []
    refs = []
    for value in stored[:MAX_CITATIONS]:
        try:
            citation = LibraryCitation.model_validate(value)
            refs.append(LibraryReference.model_validate(
                citation.model_dump(exclude={"title", "locator"}),
            ))
        except ValidationError:
            continue
    return await select_citations(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id, refs=refs,
    )


async def validate_library_references(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    refs: Sequence[LibraryReference],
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
                lock=True, required_uses=frozenset({"research"}),
            )
            checked.add(doc_revision)
        if ref.chunk_id is None:
            continue
        hit = await retrieval.read_chunk(
            ref.chunk_id, audience="director", expected_hash=ref.content_hash,
        )
        if hit is None or LibraryReference.passage(hit) != ref:
            raise ValidationAppError(
                "资料片段已更新或不再允许 AI 引用",
                details={"code": "CONTEXT_SOURCE_UNPROVEN"},
            )
