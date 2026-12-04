"""Optional pgvector ranking on the already-authorized passage candidates."""

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Select, String, cast, literal, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession
from sqlalchemy.types import UserDefinedType

from app.access.guard import ProjectAccessGuard
from app.access.models import Project
from app.assets.knowledge_public import public_text
from app.assets.library_contracts import (
    EmbeddingPort,
    ExternalEmbeddingPort,
    LibraryScope,
    SearchHit,
)
from app.assets.library_models import (
    LibraryEmbeddingCursor,
    LibrarySearchChunk,
    LibrarySearchEmbedding,
)
from app.config import get_settings
from app.shared.errors import AppError

_INDEX_PAGE_SIZE = 64
_INDEX_PAGES_PER_REQUEST = 4
_INDEX_BATCH_SIZE = 15
_RRF_RANK_CONSTANT = 60


class _Vector(UserDefinedType[Any]):
    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "public.vector"


@dataclass(frozen=True)
class VectorScope:
    actor_id: UUID
    workspace_id: UUID
    project_id: UUID | None
    layer: LibraryScope | None

    def cursor_id(self, model_key: str) -> UUID:
        return uuid5(
            NAMESPACE_URL,
            f"dramaforge/library-vector/{self.actor_id}/{self.workspace_id}/"
            f"{self.project_id}/{self.layer}/{model_key}",
        )


type PassagePermission = Callable[[AsyncSession, RowMapping, bool], Awaitable[bool]]


async def rank_vectors(
    session: AsyncSession,
    *,
    embedding: EmbeddingPort,
    scope: VectorScope,
    indexable: Select[Any],
    eligible: Select[Any],
    query: str,
    authorizes: PassagePermission,
    limit: int,
) -> list[RowMapping]:
    if (
        get_settings().runtime_admission_mode != "normal"
        or not public_text(query)
        or not 1 <= len(embedding.model_key) <= 200
    ):
        return []
    external = not embedding.local_only
    if external and (
        scope.layer == "institution" or scope.project_id is None
        or not isinstance(embedding, ExternalEmbeddingPort)
    ):
        return []
    if not await session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector' AND n.nspname = 'public'
        )
    """)):
        return []
    bound = session.bind
    engine = bound.engine if isinstance(bound, AsyncConnection) else bound
    if not isinstance(engine, AsyncEngine):
        return []
    vector = await _prepare_vector(
        engine, embedding=embedding, scope=scope, indexable=indexable,
        query=query, authorizes=authorizes, external=external,
    )
    if vector is None:
        return []

    # Scope and current-revision filters are applied in SQL before distance ordering.
    # Scan the ordered result until enough current permissions have been confirmed.
    record = LibrarySearchEmbedding
    distance = cast(record.values, _Vector()).op("<=>")(
        cast(literal(json.dumps(list(vector)), type_=String), _Vector()),
    )
    ranked = (
        eligible.join(record, record.chunk_id == LibrarySearchChunk.id)
        .where(
            record.model_key == embedding.model_key,
            record.dimensions == len(vector),
            distance < 0.9,
        )
        .order_by(distance, record.chunk_id)
    )
    result: list[RowMapping] = []
    stream = await session.stream(ranked.execution_options(yield_per=_INDEX_PAGE_SIZE))
    try:
        async for row in stream.mappings():
            if await authorizes(session, row, external):
                result.append(row)
                if len(result) == limit:
                    break
    finally:
        await stream.close()
    return result


async def _prepare_vector(
    engine: AsyncEngine,
    *,
    embedding: EmbeddingPort,
    scope: VectorScope,
    indexable: Select[Any],
    query: str,
    authorizes: PassagePermission,
    external: bool,
) -> Sequence[float] | None:
    """Commit derived index progress independently of the caller's read transaction."""
    cursor_id = scope.cursor_id(embedding.model_key)
    async with AsyncSession(engine, expire_on_commit=False) as writer:
        # Committing creation before locking progress keeps concurrent first searches
        # from waiting on a possibly slow model request to make the cursor visible.
        async with writer.begin():
            cursor = insert(LibraryEmbeddingCursor).values(id=cursor_id).on_conflict_do_nothing()
            await writer.execute(cursor)
        async with writer.begin():
            guard = ProjectAccessGuard(writer)
            try:
                if scope.project_id is None:
                    await guard.workspace(scope.workspace_id, scope.actor_id)
                else:
                    await guard.project(
                        scope.project_id, scope.actor_id, workspace_id=scope.workspace_id,
                    )
            except AppError:
                return None
            if external:
                assert isinstance(embedding, ExternalEmbeddingPort)
                project = await writer.scalar(
                    select(Project).where(Project.id == scope.project_id)
                    .with_for_update(read=True).execution_options(populate_existing=True),
                )
                if project is None or not project.allow_external_cloud:
                    return None
                try:
                    if not await embedding.authorize_destination(writer, project):
                        return None
                except (AppError, RuntimeError):
                    return None
            progress = await writer.scalar(
                select(LibraryEmbeddingCursor).where(LibraryEmbeddingCursor.id == cursor_id)
                .with_for_update(skip_locked=True),
            )
            pending = (
                await _index_batch(
                    writer, progress=progress, indexable=indexable, model_key=embedding.model_key,
                    authorizes=authorizes, external=external,
                ) if progress is not None else []
            )
            try:
                vectors = await embedding.embed([query, *(row["text"] for row in pending)])
            except (AppError, RuntimeError, ValueError):
                return None
            if len(vectors) != 1 + len(pending) or not _valid_vector(vectors[0]):
                return None
            dimensions = len(vectors[0])
            inserts = [
                {
                    "chunk_id": row["chunk_id"], "model_key": embedding.model_key,
                    "dimensions": dimensions, "values": list(vector),
                }
                for row, vector in zip(pending, vectors[1:], strict=True)
                if len(vector) == dimensions and _valid_vector(vector)
            ]
            if inserts:
                batch = insert(LibrarySearchEmbedding).values(inserts).on_conflict_do_nothing()
                await writer.execute(batch)
            return vectors[0]


async def _index_batch(
    session: AsyncSession,
    *,
    progress: LibraryEmbeddingCursor,
    indexable: Select[Any],
    model_key: str,
    authorizes: PassagePermission,
    external: bool,
) -> list[RowMapping]:
    chunk = LibrarySearchChunk
    cached = select(LibrarySearchEmbedding.chunk_id).where(
        LibrarySearchEmbedding.chunk_id == chunk.id,
        LibrarySearchEmbedding.model_key == model_key,
    ).exists()
    missing = indexable.where(~cached).order_by(chunk.id).limit(_INDEX_PAGE_SIZE)
    batch: list[RowMapping] = []
    for _page in range(_INDEX_PAGES_PER_REQUEST):
        after = progress.after_chunk_id
        page = missing.where(chunk.id > after) if after is not None else missing
        rows = (await session.execute(page)).mappings().all()
        for row in rows:
            progress.after_chunk_id = row["chunk_id"]
            if await authorizes(session, row, external):
                batch.append(row)
                if len(batch) == _INDEX_BATCH_SIZE:
                    return batch
        if len(rows) < _INDEX_PAGE_SIZE:
            # Restart next time to pick up newly eligible and newly inserted passages.
            progress.after_chunk_id = None
            break
    return batch


def _valid_vector(values: Sequence[float]) -> bool:
    return 1 <= len(values) <= 16000 and all(isfinite(value) for value in values) and any(values)


def fuse_ranks(lexical: list[SearchHit], semantic: list[SearchHit]) -> list[SearchHit]:
    if not semantic:
        return lexical
    hits: dict[UUID, SearchHit] = {}
    totals: dict[UUID, float] = {}
    for results in (lexical, semantic):
        for rank, hit in enumerate(results, 1):
            hits.setdefault(hit.chunk_id, hit)
            totals[hit.chunk_id] = totals.get(hit.chunk_id, 0.0) + 1 / (_RRF_RANK_CONSTANT + rank)
    order = sorted(hits, key=lambda key: (-totals[key], key))
    return [hits[key].model_copy(update={"score": totals[key]}) for key in order]
