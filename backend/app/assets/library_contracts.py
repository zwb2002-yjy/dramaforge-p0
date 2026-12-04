"""Stable, versioned reads shared by the two library views and Director tools."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, Field

type LibraryScope = Literal["institution", "project"]
type LibraryKind = Literal["knowledge", "public_asset", "project_file", "research"]
type LibraryAudience = Literal["library", "director"]
type LibraryPermission = Literal["ai_reference", "internal_only"]


class SearchHit(BaseModel):
    chunk_id: UUID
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
    status: str
    version: int
    media_type: str | None = None
    preview_item_id: UUID | None = None
    has_original: bool = False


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
