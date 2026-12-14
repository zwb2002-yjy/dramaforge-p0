"""Bounded Director reads with current permissions and exact page citations."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.library_contracts import LibraryKind, LibraryScope, SearchHit
from app.assets.retrieval_embedding import configured_embedding
from app.config import get_settings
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
from app.director.library_citations import (
    LibraryCitation,
    LibraryReference,
    validate_library_references,
)
from app.shared.errors import AppError

if TYPE_CHECKING:
    from app.director.agent_sources import AgentSourceBasis
    from app.director.turn_models import DirectorTurn

LIBRARY_TOOLS = frozenset({"knowledge_search", "knowledge_read_chunk", "project_reference_list"})


class KnowledgeSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=200)
    scope: LibraryScope | None = None
    category: str | None = Field(default=None, max_length=80)
    top_k: int = Field(default=4, ge=1, le=8)
    cursor: PageCursor | None = None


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
    cursor: PageCursor | None = None


class ReferenceListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=8, ge=1, le=16)
    offset: int = Field(default=0, ge=0, le=1000)
    cursor: PageCursor | None = None


class LibraryExcerpt(BaseModel):
    citation: LibraryCitation
    text: str


class LibraryFragment(LibraryExcerpt):
    start: int
    end: int
    total_chars: int
    fragment_hash: str


class _Page(BaseModel):
    start: int
    end: int
    total: int
    revision: str
    has_more: bool
    next_cursor: str | None


class LibraryPassages(_Page):
    items: list[LibraryExcerpt]
    fragment: LibraryFragment | None


class LibraryListing(BaseModel):
    doc_id: UUID
    revision_id: UUID
    kind: LibraryKind
    scope: LibraryScope
    title: str


class LibraryReferences(_Page):
    items: list[LibraryListing]


type LibraryRequest = KnowledgeSearchInput | KnowledgeReadInput | ReferenceListInput
type LibraryRead = LibraryPassages | LibraryReferences


@dataclass
class SearchWindow:
    """Keep the bounded ranking private to the receipt. Never repeat an embedding on resume."""

    chunk_ids: tuple[UUID, ...] = ()

    def restore(self, turn: DirectorTurn, cursor: str) -> None:
        records = turn.response_summary.get("tool_source_bases")
        if isinstance(records, dict):
            for record in records.values():
                if not isinstance(record, dict) or record.get("search_cursor") != cursor:
                    continue
                ids = record.get("ranked_chunks")
                if not isinstance(ids, list) or not 1 <= len(ids) <= 8:
                    raise PageChanged
                try:
                    self.chunk_ids = tuple(UUID(str(value)) for value in ids)
                except ValueError as exc:
                    raise PageChanged from exc
                return
        raise PageChanged

    def remember(self, turn: DirectorTurn, call_id: str, receipt: dict[str, object]) -> None:
        data = receipt.get("data")
        if not self.chunk_ids or not isinstance(data, dict) or not data.get("next_cursor"):
            return
        records = turn.response_summary["tool_source_bases"]
        assert isinstance(records, dict)
        record = {
            **records[call_id], "search_cursor": data["next_cursor"],
            "ranked_chunks": [str(key) for key in self.chunk_ids],
        }
        turn.response_summary = {
            **turn.response_summary, "tool_source_bases": {**records, call_id: record},
        }


async def _references(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    request: ReferenceListInput, binding: str, fits: PageFits,
) -> tuple[LibraryReferences, list[LibraryReference]]:
    from app.assets.library_page_reads import ProjectReferenceWindow

    # The hint controls only which rows to hold during the authorized count scan.
    start = int(request.cursor.split(":")[1]) if request.cursor else request.offset
    rows, total, revision = await ProjectReferenceWindow(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
    ).window(offset=start, limit=request.limit)
    key = digest([binding, revision, total])
    if request.cursor and (position(request.cursor, key) != (start, 0) or not rows):
        raise PageChanged
    items = [LibraryListing(
        doc_id=row.source_id, revision_id=row.revision_id, kind=row.kind, scope=row.scope,
        title=row.title,
    ) for row in rows]
    while True:
        end = start + len(items)
        page = LibraryReferences(
            items=items, start=start, end=end, total=total, revision=revision, has_more=end < total,
            next_cursor=continuation(key, end) if end < total else None,
        )
        if fits(page):
            return page, [LibraryReference(
                doc_id=row.doc_id, revision_id=row.revision_id, kind=row.kind, scope=row.scope,
            ) for row in items]
        if len(items) <= 1:
            raise PageTooLarge
        items.pop()


def _passages(
    hits: list[SearchHit], *, cursor: str | None, revision: str, fits: PageFits,
) -> LibraryPassages:
    # Positions are half-open within the selected range or the original top-k ranking.
    start, char = position(cursor, revision)
    total = len(hits)
    if cursor and start >= total:
        raise PageChanged
    items = [LibraryExcerpt(citation=LibraryCitation.from_hit(hit), text=hit.text) for hit in hits]

    def page(end: int, fragment: LibraryFragment | None = None) -> LibraryPassages:
        following, offset = end, 0
        if fragment and fragment.end < fragment.total_chars:
            following, offset = start, fragment.end
        more = following < total
        return LibraryPassages(
            items=[] if fragment else items[start:end], fragment=fragment,
            start=start, end=end, total=total, revision=revision, has_more=more,
            next_cursor=continuation(revision, following, offset) if more else None,
        )

    if not total:
        result = page(0)
        if fits(result):
            return result
        raise PageTooLarge
    if not char:
        for end in range(total, start, -1):
            if fits(result := page(end)):
                return result
    if not items[start].text:
        raise PageTooLarge
    item = items[start]
    if char >= len(item.text):
        raise PageChanged

    def part(end: int) -> LibraryPassages:
        text = item.text[char:end]
        return page(start + 1, LibraryFragment(
            citation=item.citation, text=text, start=char, end=end, total_chars=len(item.text),
            fragment_hash=digest(text),
        ))

    # Finishing a passage changes the next position and can remove the cursor altogether.
    if fits(result := part(len(item.text))):
        return result
    low, high = char, len(item.text) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if fits(part(middle)):
            low = middle
        else:
            high = middle - 1
    if low == char:
        raise PageTooLarge
    return part(low)


def _direct_fits(page: BaseModel) -> bool:
    # Non-agent library consumers have no journal envelope. The executor always supplies fits.
    from app.director.agent_audit import MAX_RESULT_BYTES

    return len(encoded(page.model_dump(mode="json"))) <= MAX_RESULT_BYTES


async def read_library(
    session: AsyncSession, *, actor_id: UUID, workspace_id: UUID, project_id: UUID,
    request: LibraryRequest, query_sources: AgentSourceBasis | None = None,
    scope: str = "", fits: PageFits = _direct_fits, search_window: SearchWindow | None = None,
) -> tuple[LibraryRead, list[LibraryReference]]:
    from app.assets.library_page_reads import PassageWindow

    binding = digest([
        "library-read-v1", str(actor_id), str(workspace_id), str(project_id), scope,
        type(request).__name__, request.model_dump(mode="json", exclude={"cursor"}),
    ])
    if isinstance(request, ReferenceListInput):
        return await _references(
            session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
            request=request, binding=binding, fits=fits,
        )
    embedding = (
        configured_embedding(get_settings())
        if isinstance(request, KnowledgeSearchInput) and not request.cursor else None
    )
    if embedding is not None and not embedding.local_only:
        # A model may have composed its query from earlier reads. Recheck this
        # separate outbound use before a query can leave the installation.
        if (
            query_sources is None or query_sources.origins or query_sources.asset_reads
            or query_sources.material_reads
        ):
            embedding = None
        else:
            try:
                await validate_library_references(
                    session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
                    refs=query_sources.library_refs, require_egress_declaration=True,
                )
            except AppError:
                embedding = None
    retrieval = PassageWindow(
        session, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
        embedding=embedding,
    )
    if isinstance(request, KnowledgeReadInput):
        window = request.chunk_range
        hits = await retrieval.chunk_range(request.doc_id, window.start, window.end)
    elif request.cursor:
        if not search_window or not 1 <= len(search_window.chunk_ids) <= request.top_k:
            raise PageChanged
        try:
            hits = [
                await retrieval.read_chunk(key, audience="director")
                for key in search_window.chunk_ids
            ]
        except AppError as exc:
            raise PageChanged from exc
    else:
        hits = await retrieval.search(
            request.query, scope=request.scope, category=request.category,
            audience="director", limit=request.top_k,
        )
        if search_window is not None:
            search_window.chunk_ids = tuple(hit.chunk_id for hit in hits)

    versions = await retrieval.versions(hits)
    if any(hashlib.sha256(hit.text.encode()).hexdigest() != hit.content_hash for hit in hits):
        raise PageChanged
    revision = digest([
        binding, versions, [hit.model_dump(mode="json", exclude={"score"}) for hit in hits],
    ])
    page = _passages(hits, cursor=request.cursor, revision=revision, fits=fits)
    return page, [LibraryReference.passage(hit) for hit in hits[page.start:page.end]]
