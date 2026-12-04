"""Public argument and result shapes for the Director's read-only library tools."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.library_contracts import LibraryKind, LibraryScope
from app.assets.retrieval_embedding import configured_embedding
from app.config import get_settings
from app.director.library_citations import (
    LibraryCitation,
    LibraryReference,
    validate_library_references,
)
from app.shared.errors import AppError

if TYPE_CHECKING:
    from app.director.agent_sources import AgentSourceBasis

LIBRARY_TOOLS = frozenset({"knowledge_search", "knowledge_read_chunk", "project_reference_list"})


class KnowledgeSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)
    scope: LibraryScope | None = None
    category: str | None = Field(default=None, max_length=80)
    top_k: int = Field(default=4, ge=1, le=8)


class ChunkRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if not 0 <= self.end - self.start < 4:
            raise ValueError("The range must contain one to four passages")
        return self


class KnowledgeReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_id: UUID
    chunk_range: ChunkRange


class ReferenceListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=8, ge=1, le=16)
    offset: int = Field(default=0, ge=0, le=1000)


class LibraryExcerpt(BaseModel):
    citation: LibraryCitation
    text: str


class LibraryPassages(BaseModel):
    items: list[LibraryExcerpt]


class LibraryListing(BaseModel):
    doc_id: UUID
    revision_id: UUID
    kind: LibraryKind
    scope: LibraryScope
    title: str


class LibraryReferences(BaseModel):
    items: list[LibraryListing]
    total: int


type LibraryRequest = KnowledgeSearchInput | KnowledgeReadInput | ReferenceListInput
type LibraryRead = LibraryPassages | LibraryReferences


async def read_library(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    request: LibraryRequest, query_sources: AgentSourceBasis | None = None,
) -> tuple[LibraryRead, list[LibraryReference]]:
    from app.assets.source_retrieval import SourceRetrieval

    embedding = (
        configured_embedding(get_settings()) if isinstance(request, KnowledgeSearchInput) else None
    )
    if embedding is not None and not embedding.local_only:
        # A model may have composed its query from earlier reads. Recheck this
        # separate outbound use before a query can leave the installation.
        if query_sources is None or query_sources.origins or query_sources.asset_reads:
            embedding = None
        else:
            try:
                await validate_library_references(
                    session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
                    refs=query_sources.library_refs, require_egress_declaration=True,
                )
            except AppError:
                embedding = None
    retrieval = SourceRetrieval(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
        embedding=embedding,
    )
    if isinstance(request, ReferenceListInput):
        rows, total = await retrieval.project_reference_list(
            audience="director", limit=request.limit, offset=request.offset,
        )
        refs = [LibraryReference(
            doc_id=row.source_id, revision_id=row.revision_id, kind=row.kind, scope=row.scope,
        ) for row in rows]
        return LibraryReferences(items=[LibraryListing(
            doc_id=row.source_id, revision_id=row.revision_id, kind=row.kind, scope=row.scope,
            title=row.title,
        ) for row in rows], total=total), refs

    if isinstance(request, KnowledgeSearchInput):
        hits = await retrieval.search(
            request.query, scope=request.scope, category=request.category,
            audience="director", limit=request.top_k,
        )
    else:
        window = request.chunk_range
        hits, _ = await retrieval.list_chunks(
            request.doc_id, audience="director", limit=window.end - window.start + 1,
            offset=window.start,
        )
    return LibraryPassages(items=[LibraryExcerpt(
        citation=LibraryCitation.from_hit(hit), text=hit.text,
    ) for hit in hits]), [LibraryReference.passage(hit) for hit in hits]
