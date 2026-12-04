"""The searchable projection of immutable library versions and original uploads."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, REAL
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.base import Base
from app.shared.db_types import HASH_64, JSON_DOCUMENT


class KnowledgeOriginalRecord(Base):
    __tablename__ = "knowledge_originals"

    revision_id: Mapped[UUID] = mapped_column(
        ForeignKey("knowledge_revisions.id", ondelete="RESTRICT"), primary_key=True,
    )
    filename: Mapped[str] = mapped_column(String(260), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(160), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(HASH_64, nullable=False)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    parser_version: Mapped[str] = mapped_column(String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    __table_args__ = (CheckConstraint("byte_size > 0", name="ck_knowledge_original_size"),)


class LibrarySearchChunk(Base):
    __tablename__ = "library_search_chunks"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    project_id: Mapped[UUID | None] = mapped_column(ForeignKey("projects.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    source_id: Mapped[UUID] = mapped_column(nullable=False)
    revision_id: Mapped[UUID] = mapped_column(nullable=False)
    extraction_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("source_extractions.id", ondelete="RESTRICT"),
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(260), nullable=False)
    tags: Mapped[list[str]] = mapped_column(JSON_DOCUMENT, nullable=False)
    locator: Mapped[dict[str, object]] = mapped_column(JSON_DOCUMENT, nullable=False)
    content_hash: Mapped[str] = mapped_column(HASH_64, nullable=False)
    text_content: Mapped[str] = mapped_column(Text, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint(
            "(project_id IS NULL AND kind IN ('knowledge', 'public_asset')) "
            "OR (project_id IS NOT NULL AND kind IN ('project_file', 'research'))",
            name="ck_library_search_chunk_scope",
        ),
        CheckConstraint(
            "(extraction_id IS NOT NULL) = (kind = 'project_file')",
            name="ck_library_search_chunk_extraction",
        ),
        CheckConstraint("ordinal >= 0", name="ck_library_search_chunk_ordinal"),
        Index("ix_library_search_owner_project", "owner_id", "project_id", "kind"),
        Index("ix_library_search_revision", "source_id", "revision_id", "ordinal"),
        Index(
            "ix_library_search_trgm", "search_text", postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ).ddl_if(dialect="postgresql"),
    )


class LibrarySearchEmbedding(Base):
    __tablename__ = "library_search_embeddings"

    chunk_id: Mapped[UUID] = mapped_column(
        ForeignKey("library_search_chunks.id", ondelete="CASCADE"), primary_key=True,
    )
    model_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    values: Mapped[list[float]] = mapped_column(
        JSON().with_variant(ARRAY(REAL), "postgresql"), nullable=False,
    )
    __table_args__ = (
        CheckConstraint("dimensions BETWEEN 1 AND 16000", name="ck_library_embedding_dimensions"),
        Index("ix_library_embedding_model", "model_key", "dimensions", "chunk_id"),
    )


class LibraryEmbeddingCursor(Base):
    """Progress of optional embedding work for one authorized scope and model."""

    __tablename__ = "library_embedding_cursors"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    after_chunk_id: Mapped[UUID | None] = mapped_column()
