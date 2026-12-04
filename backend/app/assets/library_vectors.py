"""Optional pgvector ranking on the already-authorized passage candidates."""

import json
from collections.abc import Awaitable, Callable, Sequence
from math import isfinite
from typing import Any
from uuid import UUID

from sqlalchemy import Select, String, cast, literal, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import UserDefinedType

from app.access.models import Project
from app.assets.knowledge_public import public_text
from app.assets.library_contracts import EmbeddingPort, ExternalEmbeddingPort, SearchHit
from app.assets.library_models import LibrarySearchChunk, LibrarySearchEmbedding
from app.config import get_settings
from app.shared.errors import AppError

_CANDIDATE_LIMIT = 128
_MISSING_LIMIT = 15
_RRF_RANK_CONSTANT = 60


class _Vector(UserDefinedType[Any]):
    cache_ok = True

    def get_col_spec(self, **_kw: Any) -> str:
        return "public.vector"


async def rank_vectors(
    session: AsyncSession,
    *,
    embedding: EmbeddingPort,
    eligible: Select[Any],
    query: str,
    project_id: UUID | None,
    authorizes: Callable[[RowMapping, bool], Awaitable[bool]],
    limit: int,
) -> list[RowMapping]:
    if (
        get_settings().runtime_admission_mode != "normal"
        or not public_text(query)
        or not 1 <= len(embedding.model_key) <= 200
    ):
        return []
    enabled = await session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
            WHERE e.extname = 'vector' AND n.nspname = 'public'
        )
    """))
    if not enabled:
        return []
    external = not embedding.local_only
    if external and (project_id is None or not isinstance(embedding, ExternalEmbeddingPort)):
        return []
    rows = (await session.execute(
        eligible.order_by(LibrarySearchChunk.id).limit(_CANDIDATE_LIMIT),
    )).mappings().all()
    project: Project | None = None
    if external:
        project = await session.scalar(
            select(Project).where(Project.id == project_id).with_for_update(read=True),
        )
        if project is None or not project.allow_external_cloud:
            return []
        # Do not send query text or an institutional candidate to a cloud provider.
        rows = [row for row in rows if row["scope"] == "project"]
    permitted = {
        row["chunk_id"]: row for row in rows if await authorizes(row, external)
    }
    if not permitted:
        return []
    if external:
        assert isinstance(embedding, ExternalEmbeddingPort)
        assert project is not None
        try:
            if not await embedding.authorize_destination(session, project):
                return []
        except (AppError, RuntimeError):
            return []

    indexed = set(await session.scalars(select(LibrarySearchEmbedding.chunk_id).where(
        LibrarySearchEmbedding.chunk_id.in_(permitted),
        LibrarySearchEmbedding.model_key == embedding.model_key,
    )))
    missing = [identity for identity in permitted if identity not in indexed][:_MISSING_LIMIT]
    try:
        vectors = await embedding.embed([query, *(permitted[key]["text"] for key in missing)])
    except (AppError, RuntimeError, ValueError):
        return []
    if len(vectors) != 1 + len(missing) or not _valid_vector(vectors[0]):
        return []
    dimensions = len(vectors[0])
    inserts = [
        {
            "chunk_id": key, "model_key": embedding.model_key, "dimensions": dimensions,
            "values": list(vector),
        }
        for key, vector in zip(missing, vectors[1:], strict=True)
        if len(vector) == dimensions and _valid_vector(vector)
    ]
    if inserts:
        batch = insert(LibrarySearchEmbedding).values(inserts).on_conflict_do_nothing()
        await session.execute(batch)
    record = LibrarySearchEmbedding
    distance = cast(record.values, _Vector()).op("<=>")(
        cast(literal(json.dumps(list(vectors[0])), type_=String), _Vector()),
    )
    ordered = await session.scalars(select(record.chunk_id).where(
        record.chunk_id.in_(permitted), record.model_key == embedding.model_key,
        record.dimensions == dimensions, distance < 0.9,
    ).order_by(distance, record.chunk_id).limit(limit))
    return [permitted[key] for key in ordered]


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
