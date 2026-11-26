"""Reauthorize the frozen sources of model-visible Director context."""

from __future__ import annotations

from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.source_use import vision_source_revisions
from app.assets.vision_media import resolve_visual_source
from app.assets.vision_public import public_visual_source
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.research_discussion import require_discussion_source
from app.director.text_transport import content_hash, director_egress_decision
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from app.shared.vision import MAX_VISION_PARTS, SourceMediaInput

SOURCE_BASIS_VERSION: Final = "agent_source_basis_v1"
SourceKind = Literal["research", "vision"]
_VISUAL_PARTS: TypeAdapter[list[SourceMediaInput]] = TypeAdapter(
    Annotated[list[SourceMediaInput], Field(min_length=1, max_length=MAX_VISION_PARTS)]
)


class AgentSourceOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: UUID
    kind: SourceKind
    snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class AgentSourceBasis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["agent_source_basis_v1"] = SOURCE_BASIS_VERSION
    origins: tuple[AgentSourceOrigin, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def canonical_origins(self) -> Self:
        identities = [(source.turn_id, source.kind) for source in self.origins]
        if identities != sorted(set(identities)):
            raise ValueError("Sources must be unique and in canonical order")
        return self


def _unproven() -> ValidationAppError:
    return ValidationAppError(
        "无法核对派生内容的完整来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
    )


def read_source_basis(raw: object) -> AgentSourceBasis:
    # An explicit empty record is a fact. A missing record cannot certify a historical reply.
    if not isinstance(raw, dict) or set(raw) != {"version", "origins"}:
        raise _unproven()
    try:
        return AgentSourceBasis.model_validate(raw)
    except ValidationError as exc:
        raise _unproven() from exc


def merge_source_bases(*bases: AgentSourceBasis) -> AgentSourceBasis:
    origins: dict[tuple[UUID, SourceKind], AgentSourceOrigin] = {}
    for basis in bases:
        for source in basis.origins:
            key = (source.turn_id, source.kind)
            if key in origins and origins[key] != source:
                raise _unproven()
            origins[key] = source
    try:
        return AgentSourceBasis(origins=tuple(origins[key] for key in sorted(origins)))
    except ValidationError as exc:
        raise _unproven() from exc


def direct_source_basis(turn: DirectorTurn, kind: SourceKind) -> AgentSourceBasis:
    snapshot = turn.intent_snapshot.get(kind)
    if not isinstance(snapshot, dict) or not snapshot:
        raise _unproven()
    return AgentSourceBasis(origins=(
        AgentSourceOrigin(turn_id=turn.id, kind=kind, snapshot_hash=content_hash(snapshot)),
    ))


async def vision_revision_basis(
    session: AsyncSession, *, project_id: UUID, parts: list[SourceMediaInput],
) -> list[str]:
    revisions = await vision_source_revisions(
        session, project_id=project_id,
        artifact_ids=[part.artifact_id for part in parts if part.kind == "artifact"],
        file_revision_ids=tuple(part.file_revision_id for part in parts if part.kind == "file"),
    )
    for part in parts:
        if part.kind == "public_asset":
            _, stamp = await public_visual_source(session, project_id, part)
            revisions.append(stamp)
    return sorted(revisions)


async def _require_vision_source(
    session: AsyncSession, *, project: Project, snapshot: dict[str, object],
    model_resolution: dict[str, object],
) -> dict[str, object]:
    try:
        parts = _VISUAL_PARTS.validate_python(snapshot.get("parts"))
    except ValidationError as exc:
        raise _unproven() from exc
    admission = await director_egress_decision(
        session, project=project, resolution=model_resolution, vision=True,
    )
    if not admission.allowed:
        raise ValidationAppError(
            "当前目的地无法使用画面派生内容", details={"code": admission.reason_code},
        )
    for part in parts:
        await resolve_visual_source(session, project.id, part, lock=True)
    revisions = await vision_revision_basis(session, project_id=project.id, parts=parts)
    if revisions != snapshot.get("source_revisions"):
        raise _unproven()
    return {"source_revisions": revisions, "egress": admission.evidence()}


async def require_source_basis(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
) -> list[dict[str, object]]:
    """Restore origin metadata and decide current permission without sending source media."""
    if not basis.origins:
        return []
    required = {source.turn_id for source in basis.origins}
    turns = {turn.id: turn for turn in await session.scalars(select(DirectorTurn).where(
        DirectorTurn.id.in_(required), DirectorTurn.project_id == project.id,
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id, DirectorTurn.turn_kind == "agent",
    ).execution_options(populate_existing=True))}
    if turns.keys() != required:
        raise _unproven()
    admissions = []
    for source in basis.origins:
        turn = turns[source.turn_id]
        snapshot = turn.intent_snapshot.get(source.kind)
        if (
            not isinstance(snapshot, dict)
            or content_hash(snapshot) != source.snapshot_hash
            or source not in read_source_basis(turn.response_summary.get("source_basis")).origins
        ):
            raise _unproven()
        if source.kind == "research":
            proof = await require_discussion_source(
                session, project=project, actor_id=actor_id,
                snapshot=snapshot, resolution=model_resolution,
            )
        else:
            proof = await _require_vision_source(
                session, project=project, snapshot=snapshot, model_resolution=model_resolution,
            )
        admissions.append({"origin": source.model_dump(mode="json"), **proof})
    return admissions


async def require_plan_sources(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
) -> AgentSourceBasis:
    from app.director.master_runs import plan_hash

    run_scope = await session.scalar(select(DirectorMasterRun.id).where(
        DirectorMasterRun.id == plan.master_run_id,
        DirectorMasterRun.project_id == project.id,
        DirectorMasterRun.workspace_id == project.workspace_id,
        DirectorMasterRun.actor_id == actor_id,
        DirectorMasterRun.source_thread_id == thread_id,
    ))
    if (
        plan.project_id != project.id or plan.created_by_actor_id != actor_id
        or run_scope is None or plan_hash(plan.schema_version, plan.plan_data) != plan.plan_hash
    ):
        raise _unproven()
    if plan.created_by_turn_id is not None:
        origin = await session.scalar(select(DirectorTurn.id).where(
            DirectorTurn.id == plan.created_by_turn_id,
            DirectorTurn.master_run_id == plan.master_run_id,
            DirectorTurn.thread_id == thread_id, DirectorTurn.actor_id == actor_id,
            DirectorTurn.project_id == project.id,
            DirectorTurn.workspace_id == project.workspace_id,
            DirectorTurn.turn_kind == "agent",
        ))
        if origin is None:
            raise _unproven()
    basis = read_source_basis(plan.plan_data.get("source_basis"))
    await require_source_basis(
        session, basis=basis, project=project, actor_id=actor_id,
        thread_id=thread_id, model_resolution=model_resolution,
    )
    return basis
