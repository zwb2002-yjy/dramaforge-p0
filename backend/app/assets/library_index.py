"""Build versioned search passages while retaining each original locator."""

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from unicodedata import normalize
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.assets.library_contracts import LibraryKind
from app.assets.library_models import LibrarySearchChunk
from app.assets.research_bodies import research_text_projection, summary_text
from app.assets.research_models import ResearchResult, ResearchResultRevision

MIN_CHUNK = 400
MAX_CHUNK = 600
_BREAKS = "\n。！？；.!?;"


@dataclass(frozen=True)
class SourcePart:
    text: str
    locator: dict[str, object]


@dataclass(frozen=True)
class IndexedSource:
    owner_id: UUID
    kind: LibraryKind
    source_id: UUID
    revision_id: UUID
    title: str
    tags: tuple[str, ...] = ()
    project_id: UUID | None = None
    extraction_id: UUID | None = None


def search_form(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split())


def lexical_match(query: str, *, postgresql: bool) -> ColumnElement[bool]:
    needle = search_form(query)
    column = LibrarySearchChunk.search_text
    if postgresql and len(needle) >= 3:
        # Inside a long unspaced CJK word, exact substrings can score below the fuzzy threshold.
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return column.bool_op("%>")(needle) | column.like(f"%{escaped}%", escape="\\")
    contains = func.strpos if postgresql else func.instr
    return contains(column, needle) > 0


def visible_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(
            visible_text(child) for key, child in value.items()
            if not str(key).endswith(("_id", "_ids"))
        )
    if isinstance(value, list):
        return "\n".join(visible_text(child) for child in value)
    return ""


def passages(parts: Sequence[SourcePart]) -> list[SourcePart]:
    """Pack adjacent text, with half-open Unicode ranges in every original span."""
    kept = [part for part in parts if part.text.strip()]
    if not kept:
        return []
    document = "\n".join(part.text for part in kept)
    starts: list[int] = []
    ends: list[int] = []
    cursor = 0
    for part in kept:
        starts.append(cursor)
        ends.append(cursor + len(part.text))
        cursor = ends[-1] + 1

    result: list[SourcePart] = []
    start = 0
    while start < len(document):
        while start < len(document) and document[start].isspace():
            start += 1
        if start == len(document):
            break
        end = min(start + MAX_CHUNK, len(document))
        if end < len(document):
            min_end = start + MIN_CHUNK
            # When two normal-sized pieces are possible, leave room for the last one.
            if len(document) - start >= MIN_CHUNK * 2:
                end = min(end, len(document) - MIN_CHUNK)
            boundary = max(document.rfind(mark, min_end - 1, end) for mark in _BREAKS)
            if boundary >= min_end - 1:
                end = boundary + 1
        visible = document[start:end].rstrip()
        visible_end = start + len(visible)
        locations = []
        index = bisect_right(ends, start)
        while index < len(kept) and starts[index] < visible_end:
            locations.append({
                **kept[index].locator,
                "start_char": max(0, start - starts[index]),
                "end_char": min(ends[index], visible_end) - starts[index],
            })
            index += 1
        if locations:
            result.append(SourcePart(visible, {**locations[0], "spans": locations}))
        start = end
    return result


async def index_source(
    session: AsyncSession, source: IndexedSource, parts: Sequence[SourcePart],
) -> None:
    """Write passages in the same transaction as the origin version."""
    sliced = passages(parts) or [SourcePart(source.title, {"kind": "title"})]
    await _write_passages(session, source, sliced)


async def index_research_revision(
    session: AsyncSession, owner_id: UUID, result: ResearchResult, revision: ResearchResultRevision,
) -> None:
    await index_source(
        session,
        IndexedSource(
            owner_id=owner_id, kind="research", source_id=result.id, revision_id=revision.id,
            project_id=result.project_id,
            title=summary_text(result.kind, revision.body).strip()[:240] or "研究记录",
        ),
        [SourcePart(
            visible_text(research_text_projection(revision.body)),
            {"kind": "section", "section": "研究记录"},
        )],
    )


async def retain_original_index(
    session: AsyncSession, *, previous_id: UUID, source: IndexedSource,
) -> None:
    """Keep an uploaded original's frozen ranges when its library metadata is edited."""
    old = await session.scalars(
        select(LibrarySearchChunk)
        .where(
            LibrarySearchChunk.kind == "knowledge",
            LibrarySearchChunk.source_id == source.source_id,
            LibrarySearchChunk.revision_id == previous_id,
        )
        .order_by(LibrarySearchChunk.ordinal),
    )
    await _write_passages(
        session, source, [SourcePart(row.text_content, row.locator) for row in old],
    )


async def _write_passages(
    session: AsyncSession, source: IndexedSource, sliced: Sequence[SourcePart],
) -> None:
    namespace = f"dramaforge/library/{source.kind}/{source.revision_id}/{source.extraction_id}"
    session.add_all([
        LibrarySearchChunk(
            id=uuid5(NAMESPACE_URL, f"{namespace}/{ordinal}"),
            owner_id=source.owner_id,
            project_id=source.project_id,
            kind=source.kind,
            source_id=source.source_id,
            revision_id=source.revision_id,
            extraction_id=source.extraction_id,
            ordinal=ordinal,
            title=source.title,
            tags=list(source.tags),
            locator=part.locator,
            content_hash=sha256(part.text.encode()).hexdigest(),
            text_content=part.text,
            search_text=search_form(" ".join((source.title, *source.tags, part.text))),
        )
        for ordinal, part in enumerate(sliced)
    ])
    await session.flush()
