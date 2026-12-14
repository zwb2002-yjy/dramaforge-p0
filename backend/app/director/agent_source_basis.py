"""The frozen source-basis contract shared by every Director source reauthorization."""

from __future__ import annotations

from typing import Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.director.asset_sources import AssetSourceRead, asset_source_key
from app.director.library_citations import LibraryReference
from app.director.text_transport import content_hash
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from app.shared.story_provenance import (
    FormalSourceReadRef,
)

SOURCE_BASIS_VERSION: Final = "agent_source_basis_v1"
SourceKind = Literal["research", "vision"]


class MaterialRead(BaseModel):
    """A reference to a journaled page, never another copy of its contents."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    origin_turn_id: UUID
    call_id: str = Field(min_length=1, max_length=200)
    result_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


def _material_key(ref: MaterialRead) -> tuple[UUID, str]:
    return ref.origin_turn_id, ref.call_id


class AgentSourceOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: UUID
    kind: SourceKind
    snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    formal_read: FormalSourceReadRef | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


def _source_key(origin: AgentSourceOrigin) -> tuple[UUID, SourceKind, str]:
    formal = origin.formal_read
    return (
        origin.turn_id, origin.kind, content_hash(formal.model_dump(mode="json")) if formal else "",
    )


def _library_key(ref: LibraryReference) -> tuple[str, str, UUID, UUID, str]:
    return (ref.scope, ref.kind, ref.doc_id, ref.revision_id, str(ref.chunk_id or ""))


class AgentSourceBasis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["agent_source_basis_v1"] = SOURCE_BASIS_VERSION
    origins: tuple[AgentSourceOrigin, ...] = Field(default=(), max_length=128)
    library_refs: tuple[LibraryReference, ...] = Field(
        default=(), max_length=128, exclude_if=lambda refs: not refs,
    )
    asset_reads: tuple[AssetSourceRead, ...] = Field(
        default=(), max_length=128, exclude_if=lambda ids: not ids,
    )
    material_reads: tuple[MaterialRead, ...] = Field(
        default=(), max_length=128, exclude_if=lambda refs: not refs,
    )

    @property
    def has_sources(self) -> bool:
        return bool(self.origins or self.library_refs or self.asset_reads or self.material_reads)

    def includes_library_reference(self, ref: LibraryReference) -> bool:
        return any(current.same_source(ref) for current in self.library_refs)

    @model_validator(mode="after")
    def canonical_origins(self) -> Self:
        identities = [_source_key(source) for source in self.origins]
        if identities != sorted(set(identities)):
            raise ValueError("Sources must be unique and in canonical order")
        library_ids = [_library_key(ref) for ref in self.library_refs]
        if library_ids != sorted(set(library_ids)):
            raise ValueError("Library references must be unique and in canonical order")
        if self.asset_reads != tuple(sorted(set(self.asset_reads), key=asset_source_key)):
            raise ValueError("Asset reads must be unique and in canonical order")
        pages = [_material_key(ref) for ref in self.material_reads]
        if pages != sorted(set(pages)):
            raise ValueError("Material reads must be unique and in canonical order")
        hashes: dict[tuple[UUID, SourceKind], str] = {}
        for source in self.origins:
            if hashes.setdefault((source.turn_id, source.kind), source.snapshot_hash) != (
                source.snapshot_hash
            ):
                raise ValueError("A source origin must have one frozen content hash")
        return self


def _unproven() -> ValidationAppError:
    return ValidationAppError(
        "无法核对派生内容的完整来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
    )


def read_source_basis(raw: object) -> AgentSourceBasis:
    # An explicit empty record is a fact. A missing record cannot certify a historical reply.
    if not isinstance(raw, dict) or not {"version", "origins"} <= raw.keys():
        raise _unproven()
    try:
        return AgentSourceBasis.model_validate(raw)
    except ValidationError as exc:
        raise _unproven() from exc


def merge_source_bases(*bases: AgentSourceBasis) -> AgentSourceBasis:
    origins: dict[tuple[UUID, SourceKind, str], AgentSourceOrigin] = {}
    library: dict[tuple[str, str, UUID, UUID, str], LibraryReference] = {}
    assets: set[AssetSourceRead] = set()
    materials: set[MaterialRead] = set()
    for basis in bases:
        assets.update(basis.asset_reads)
        materials.update(basis.material_reads)
        for source in basis.origins:
            key = _source_key(source)
            if key in origins and origins[key] != source:
                raise _unproven()
            origins[key] = source
        for ref in basis.library_refs:
            ref_key = _library_key(ref)
            prior = library.get(ref_key)
            if prior is not None and prior.content_hash != ref.content_hash:
                raise _unproven()
            if prior is None or prior.origin_turn_id is None:
                library[ref_key] = ref
    try:
        return AgentSourceBasis(
            origins=tuple(origins[key] for key in sorted(origins)),
            library_refs=tuple(library[ref_key] for ref_key in sorted(library)),
            asset_reads=tuple(sorted(assets, key=asset_source_key)),
            material_reads=tuple(sorted(materials, key=_material_key)),
        )
    except ValidationError as exc:
        raise _unproven() from exc


def direct_source_basis(turn: DirectorTurn, kind: SourceKind) -> AgentSourceBasis:
    snapshot = turn.intent_snapshot.get(kind)
    if not isinstance(snapshot, dict) or not snapshot:
        raise _unproven()
    return AgentSourceBasis(origins=(
        AgentSourceOrigin(turn_id=turn.id, kind=kind, snapshot_hash=content_hash(snapshot)),
    ))
