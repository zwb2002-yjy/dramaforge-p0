"""Stable, versioned reads shared by the two library views and Director tools."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.access.models import Project

type LibraryScope = Literal["institution", "project"]
type LibraryKind = Literal["knowledge", "public_asset", "project_file", "research"]
type LibraryAudience = Literal["library", "director"]
type LibraryPermission = Literal["ai_reference", "internal_only"]


class SearchHit(BaseModel):
    chunk_id: UUID
    chunk_index: int = 0
    scope: LibraryScope
    kind: LibraryKind
    source_id: UUID
    revision_id: UUID
    title: str
    locator: dict[str, object]
    content_hash: str
    text: str
    score: float = 0
    tags: list[str] = Field(default_factory=list)
    permission: LibraryPermission = "ai_reference"


class LibraryItem(BaseModel):
    source_id: UUID
    revision_id: UUID
    scope: LibraryScope
    kind: LibraryKind
    title: str
    tags: list[str] = Field(default_factory=list)
    permission: LibraryPermission
    permission_revision: int
    status: str
    version: int
    media_type: str | None = None
    preview_item_id: UUID | None = None
    has_original: bool = False
    can_edit: bool = False


@dataclass(frozen=True)
class KnowledgeOriginal:
    filename: str
    mime_type: str
    byte_size: int
    content_hash: str
    object_key: str


class EmbeddingPort(Protocol):
    @property
    def model_key(self) -> str: ...

    @property
    def local_only(self) -> bool: ...

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


@runtime_checkable
class ExternalEmbeddingPort(EmbeddingPort, Protocol):
    async def authorize_destination(self, session: AsyncSession, project: Project) -> bool: ...
