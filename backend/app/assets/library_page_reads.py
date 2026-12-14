"""Revision evidence for the Director's bounded views of SourceRetrieval."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import User
from app.assets.knowledge_sources import KnowledgeSources
from app.assets.library_contracts import LibraryItem, SearchHit
from app.assets.library_models import LibrarySearchChunk
from app.assets.research_source_access import research_source_permissions
from app.assets.source_retrieval import SourceRetrieval, _hit
from app.assets.source_use_models import SourceUseSubject
from app.shared.errors import ValidationAppError


async def _generation(session: AsyncSession, project: UUID | None, row: RowMapping) -> str:
    """An allowed use can survive a declaration change. Bind its revision as well."""
    revision = row["revision_id"]
    grants: dict[str, str] = {}
    if row["kind"] == "project_file":
        declaration = await session.scalar(select(SourceUseSubject.current_revision_id).where(
            SourceUseSubject.project_id == project, SourceUseSubject.file_revision_id == revision,
        ))
        if declaration is None:
            raise _changed()
        grants[str(revision)] = str(declaration)
    elif row["kind"] == "research":
        if project is None:
            raise _changed()
        current = await research_source_permissions(
            session, project, {revision}, {"research"}, lock=False,
        )
        if current is None:
            raise _changed()
        grants.update(current)
    elif row["kind"] == "knowledge":
        owner = await session.get(User, row["owner_id"])
        if owner is None or not owner.is_active:
            raise _changed()
        sources = KnowledgeSources(session, owner)
        stored = await sources.stored({revision})
        await sources.resolve(
            stored[revision], uses={"research"}, lock=False, grant_revisions=grants,
        )
    return hashlib.sha256(json.dumps([
        row["kind"], str(row["source_id"]), str(revision), row["title"], str(row["extraction_id"]),
        row["version"], row["permission_revision"], grants,
    ], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _changed() -> ValidationAppError:
    return ValidationAppError("Library source changed", details={"code": "CONTEXT_STALE"})


class ProjectReferenceWindow(SourceRetrieval):
    """Observe the existing filtered count scan, including rows outside this page."""

    async def window(self, *, offset: int, limit: int) -> tuple[list[LibraryItem], int, str]:
        self._revision = hashlib.sha256(b"project-references:title,source_id:v1")
        self._count = 0
        rows, total = await self.project_reference_list(
            audience="director", offset=offset, limit=limit,
        )
        if self._count != total:
            raise _changed()
        return rows, total, self._revision.hexdigest()

    async def _director_allows(
        self, row: RowMapping, *, lock: bool = False, external: bool = False,
        session: AsyncSession | None = None,
    ) -> bool:
        if not await super()._director_allows(row, lock=lock, external=external, session=session):
            return False
        # Only eligible rows, in the order used to apply the public offset. A detach,
        # re-extraction or permission reset need not change Project.version.
        revision = await _generation(self._session, self._project_id, row)
        self._revision.update(revision.encode())
        self._count += 1
        return True


class PassageWindow(SourceRetrieval):
    async def chunk_range(self, source_id: UUID, start: int, end: int) -> list[SearchHit]:
        """Keep director list_chunks ordering and filtering without loading the whole file."""
        await self._authorize(None)
        chunk = LibrarySearchChunk
        query = self._chunks(None, current=True).where(
            chunk.source_id == source_id,
        ).order_by(chunk.ordinal, chunk.id)
        stream = await self._session.stream(query.execution_options(yield_per=32))
        hits: list[SearchHit] = []
        index = 0
        try:
            async for row in stream.mappings():
                if not await self._director_allows(row):
                    continue
                if index >= start:
                    hits.append(_hit(row))
                if index == end:
                    break
                index += 1
        finally:
            await stream.close()
        return hits

    async def versions(self, hits: Sequence[SearchHit]) -> list[str]:
        """Get permission generations only for the exact, already authorized selection."""
        if not hits:
            return []
        sources = self._sources(None, current=True)
        rows = await self._session.execute(select(sources).where(
            sources.c.allow_ai.is_(True), sources.c.source_id.in_({hit.source_id for hit in hits}),
        ))
        selected = {(hit.kind, hit.source_id, hit.revision_id) for hit in hits}
        versions = {}
        for row in rows.mappings():
            identity = row["kind"], row["source_id"], row["revision_id"]
            if identity in selected:
                versions[identity] = await _generation(self._session, self._project_id, row)
        if versions.keys() != selected:
            raise _changed()
        return [versions[hit.kind, hit.source_id, hit.revision_id] for hit in hits]
