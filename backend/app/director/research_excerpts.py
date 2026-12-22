"""Exact user-picked project excerpts for one explicitly previewed research discussion."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project
from app.assets.library_contracts import SearchHit
from app.assets.library_index import MAX_CHUNK
from app.assets.library_page_reads import PassageWindow
from app.assets.research_bodies import PRIVATE_COMPARISON_CLAIMS
from app.assets.research_models import ResearchCitation
from app.director.library_citations import (
    LibraryCitation,
    LibraryReference,
    validate_library_references,
)
from app.shared.errors import ValidationAppError

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PURPOSES = frozenset({"research_text", "director_text"})


class ResearchExcerptRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: UUID
    revision_id: UUID
    chunk_id: UUID
    content_hash: Digest

    def library_reference(self, *, origin_turn_id: UUID | None = None) -> LibraryReference:
        return LibraryReference(
            doc_id=self.doc_id, revision_id=self.revision_id, chunk_id=self.chunk_id,
            content_hash=self.content_hash, scope="project", kind="project_file",
            origin_turn_id=origin_turn_id,
        )


class ResearchExcerptRefs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passages: tuple[ResearchExcerptRef, ...] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def distinct_originals(self) -> Self:
        if (
            len({part.chunk_id for part in self.passages}) != len(self.passages)
            or len({part.doc_id for part in self.passages}) < 2
        ):
            raise ValueError("请选择至少两份不同原件，不能重复选择同一段")
        return self


class ResearchExcerptSelection(ResearchExcerptRefs):
    preview_fingerprint: Digest

    def library_references(self, turn_id: UUID) -> tuple[LibraryReference, ...]:
        parts = sorted(self.passages, key=lambda p: (p.doc_id, p.revision_id, str(p.chunk_id)))
        return tuple(part.library_reference(origin_turn_id=turn_id) for part in parts)


class ResearchExcerptPreviewItem(BaseModel):
    citation: LibraryCitation
    text: str


class ResearchExcerptPreview(BaseModel):
    preview_fingerprint: Digest
    destination_host: str
    destination_revision_id: UUID
    processing_location: Literal["local", "external"]
    model_id: str
    passages: list[ResearchExcerptPreviewItem]


@dataclass(frozen=True)
class ReadExcerpts:
    items: tuple[ResearchExcerptPreviewItem, ...]
    generations: tuple[str, ...]


def _unavailable() -> ValidationAppError:
    return ValidationAppError(
        "有原文选段不属于当前研究的固定引文、已更新或无权使用，请重新选择。",
        details={"code": "RESEARCH_EXCERPT_UNAVAILABLE"},
    )


def _unverified_destination() -> ValidationAppError:
    return ValidationAppError(
        "无法核对模型的处理位置及研究用途，原文未发送。",
        details={"code": "RESEARCH_EXCERPT_DESTINATION_UNVERIFIED"},
    )


async def excerpt_destination(
    session: AsyncSession, *, project: Project, identity: dict[str, object],
) -> tuple[UUID, Literal["local", "external"], str]:
    revision_id = identity.get("destination_revision_id")
    location = identity.get("processing_location")
    if not isinstance(revision_id, str) or location not in ("local", "external"):
        raise _unverified_destination()
    destination_id = UUID(revision_id)
    destination = await session.scalar(select(ProviderDestinationRevision).where(
        ProviderDestinationRevision.id == destination_id,
        ProviderDestinationRevision.workspace_id == project.workspace_id,
    ))
    if (
        destination is None or destination.processing_location != location
        or not PURPOSES.issubset(destination.purposes)
    ):
        raise _unverified_destination()
    origin = (destination.route_manifest or {}).get("primary_origin")
    if not isinstance(origin, str) or origin != destination.upstream_origin:
        raise _unverified_destination()
    try:
        address = urlsplit(origin)
        port = address.port
    except ValueError as exc:
        raise _unverified_destination() from exc
    hostname = address.hostname
    if (
        address.scheme not in ("http", "https") or not hostname
        or address.username is not None or address.password is not None
    ):
        raise _unverified_destination()
    host = address.netloc if port is not None else hostname
    return destination_id, "local" if location == "local" else "external", host


def _cited_original(hit: SearchHit, cited: set[tuple[str, str]]) -> bool:
    spans = hit.locator.get("spans")
    return isinstance(spans, list) and bool(spans) and all(
        isinstance(span, dict)
        and span.get("file_revision_id") == str(hit.revision_id)
        and (str(span.get("fragment_id")), str(hit.revision_id)) in cited
        for span in spans
    )


async def read_project_excerpts(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    research_revision_id: UUID,
    refs: ResearchExcerptRefs,
) -> ReadExcerpts:
    """Resolve only whole, user-previewed chunks inside this research's existing citations."""
    cited = {
        (str(fragment_id), str(file_id))
        for fragment_id, file_id in (await session.execute(select(
            ResearchCitation.source_fragment_id, ResearchCitation.file_revision_id,
        ).where(
            ResearchCitation.project_id == project.id,
            ResearchCitation.research_revision_id == research_revision_id,
            ResearchCitation.claim_key.not_in(PRIVATE_COMPARISON_CLAIMS),
        ))).tuples()
    }
    retrieval = PassageWindow(
        session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
    )
    library_refs = [item.library_reference() for item in refs.passages]
    hits = []
    for selected, ref in zip(refs.passages, library_refs, strict=True):
        hit = await retrieval.read_chunk(
            selected.chunk_id, audience="director", expected_hash=selected.content_hash,
        )
        if (
            not ref.matches_passage(hit) or not _cited_original(hit, cited)
            or not 0 < len(hit.text) <= MAX_CHUNK
            or hashlib.sha256(hit.text.encode("utf-8")).hexdigest() != ref.content_hash
        ):
            raise _unavailable()
        hits.append(hit)
    await validate_library_references(
        session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
        refs=library_refs, require_egress_declaration=True,
    )
    return ReadExcerpts(
        items=tuple(
            ResearchExcerptPreviewItem(citation=LibraryCitation.from_hit(hit), text=hit.text)
            for hit in hits
        ),
        generations=tuple(await retrieval.versions(hits)),
    )
