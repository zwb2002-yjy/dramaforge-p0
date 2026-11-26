"""Reauthorize the frozen sources of model-visible Director context."""

from __future__ import annotations

import re
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.from_artifact_service import read_media_origin_snapshots
from app.assets.knowledge_references import KnowledgeReferenceService
from app.assets.models import ProjectFileRevision
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.assets.source_use import vision_source_revisions
from app.assets.source_use_models import SourceUseRevision, SourceUseSubject
from app.assets.vision_media import resolve_visual_source
from app.assets.vision_public import public_media_context_source, public_visual_source
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.research_discussion import (
    KnowledgeDiscussionRef,
    ResearchDiscussionRef,
    require_discussion_source,
)
from app.director.text_transport import content_hash, director_egress_decision
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    MAX_MEDIA_CONTEXT_SOURCES,
    PLAN_SOURCE_BASIS,
    KnowledgeContextAccess,
    MediaContextSourceGrant,
)
from app.shared.vision import MAX_VISION_PARTS, SourceMediaInput

SOURCE_BASIS_VERSION: Final = "agent_source_basis_v1"
_CONTEXT_USES = {
    "provider": frozenset({"creation", "external_processing"}),
    "render": frozenset({"creation", "export"}),
}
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


async def _origin_snapshots(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID,
) -> list[tuple[AgentSourceOrigin, dict[str, object]]]:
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
    snapshots = []
    for source in basis.origins:
        turn = turns[source.turn_id]
        snapshot = turn.intent_snapshot.get(source.kind)
        if (
            not isinstance(snapshot, dict)
            or content_hash(snapshot) != source.snapshot_hash
            or source not in read_source_basis(turn.response_summary.get("source_basis")).origins
        ):
            raise _unproven()
        snapshots.append((source, snapshot))
    return snapshots


async def require_source_basis(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
) -> list[dict[str, object]]:
    """Restore origin metadata and decide current permission without sending source media."""
    admissions = []
    for source, snapshot in await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
    ):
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


def _media_source_blocked() -> ValidationAppError:
    return ValidationAppError(
        "成片要求的上下文来源未允许本次制作或交付",
        details={"code": "SOURCE_USE_BLOCKED"},
    )


def _unsupported_media_source() -> ValidationAppError:
    return ValidationAppError(
        "当前来源无法形成可验证的媒体生产谱系",
        details={"code": "MEDIA_CONTEXT_SOURCE_UNSUPPORTED"},
    )


async def _media_research_files(
    session: AsyncSession, *, project_id: UUID, snapshot: dict[str, object], uses: frozenset[str],
) -> dict[UUID, UUID]:
    raw = snapshot.get("ref")
    try:
        ref = ResearchDiscussionRef.model_validate(raw)
    except ValidationError as exc:
        raise _unproven() from exc
    revision = await session.scalar(select(ResearchResultRevision.id).join(
        ResearchResult, ResearchResult.current_revision_id == ResearchResultRevision.id,
    ).where(
        ResearchResult.id == ref.result_id,
        ResearchResult.project_id == project_id,
        ResearchResult.archived_at.is_(None),
        ResearchResultRevision.result_id == ref.result_id,
        ResearchResultRevision.project_id == project_id,
        ResearchResultRevision.id == ref.revision_id,
        ResearchResultRevision.content_hash == ref.content_hash,
    ).with_for_update(read=True, of=ResearchResult))
    if revision is None:
        raise _media_source_blocked()
    current = await research_source_permissions(
        session, project_id, {revision}, {*uses, "research"}, lock=True,
    )
    original = snapshot.get("source_grants")
    if current is None or not isinstance(original, dict) or current.keys() != original.keys():
        raise _media_source_blocked()
    if not current:
        raise _unsupported_media_source()
    return {UUID(file_id): UUID(rev) for file_id, rev in sorted(current.items())}


async def _media_knowledge_inputs(
    session: AsyncSession, *, project: Project, actor_id: UUID, origin: AgentSourceOrigin,
    snapshot: dict[str, object], offset: int, purpose: Literal["provider", "render"],
) -> list[MediaContextSourceGrant]:
    try:
        ref = KnowledgeDiscussionRef.model_validate(snapshot.get("ref"))
    except ValidationError as exc:
        raise _unproven() from exc
    actor = await session.get(User, actor_id)
    if actor is None:
        raise _unproven()
    admission = await KnowledgeReferenceService(
        session, actor=actor, project_id=project.id, workspace_id=project.workspace_id,
    ).media_context_snapshot(ref.reference_id, ref.revision_id, ref.content_hash, purpose=purpose)

    def access(
        kind: Literal["file", "knowledge_only"], source_projects: dict[UUID, UUID],
    ) -> KnowledgeContextAccess:
        return KnowledgeContextAccess(
            source_kind=kind, source_projects=source_projects,
            knowledge_entry_id=admission.entry_id, knowledge_revision_id=admission.revision_id,
            knowledge_head_revision_id=admission.head_revision_id,
            knowledge_content_hash=admission.content_hash, pins=admission.pins,
        )

    if not admission.has_source_links:
        return [MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            content_hash=admission.content_hash, input_role=f"context:{offset}",
            source_revisions={}, access=access("knowledge_only", {}),
        )]
    if not admission.files:
        raise _unsupported_media_source()
    if offset + len(admission.files) > MAX_MEDIA_CONTEXT_SOURCES:
        raise _unproven()
    return [
        MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            file_revision_id=file.file_revision_id, content_hash=file.content_hash,
            input_role=f"context:{index}", source_revisions={file.subject_id: file.revision_id},
            access=access("file", {file.subject_id: file.project_id}),
        ) for index, file in enumerate(admission.files, offset)
    ]


async def _media_revision_subjects(
    session: AsyncSession, *, project_id: UUID, revisions: set[UUID], current: bool = False,
) -> dict[UUID, tuple[UUID, UUID | None]]:
    query = select(
        SourceUseRevision.id, SourceUseRevision.subject_id, SourceUseSubject.file_revision_id,
    ).join(
        SourceUseSubject, SourceUseSubject.id == SourceUseRevision.subject_id,
    ).where(
        SourceUseRevision.project_id == project_id, SourceUseSubject.project_id == project_id,
        SourceUseRevision.id.in_(revisions),
    )
    if current:
        query = query.where(
            SourceUseSubject.current_revision_id == SourceUseRevision.id,
        ).with_for_update(read=True, of=SourceUseSubject)
    found = {revision: (subject, file) for revision, subject, file in await session.execute(query)}
    if found.keys() != revisions:
        raise _media_source_blocked()
    return found


async def _media_vision_inputs(
    session: AsyncSession, *, project_id: UUID, origin: AgentSourceOrigin,
    snapshot: dict[str, object], offset: int, uses: frozenset[str],
) -> list[MediaContextSourceGrant]:
    try:
        parts = _VISUAL_PARTS.validate_python(snapshot.get("parts"))
        raw_revisions = snapshot.get("source_revisions")
        if not isinstance(raw_revisions, list):
            raise _unproven()
        prior_revisions: set[UUID] = set()
        public_stamps = 0
        for value in raw_revisions:
            if not isinstance(value, str):
                raise _unproven()
            if re.fullmatch(r"[0-9a-f]{64}", value):
                public_stamps += 1
            else:
                prior_revisions.add(UUID(value))
        if public_stamps != sum(part.kind == "public_asset" for part in parts):
            raise _unproven()
    except (ValidationError, TypeError, ValueError) as exc:
        raise _unproven() from exc

    result: list[MediaContextSourceGrant] = []
    admitted_subjects: set[UUID] = set()
    for part in parts:
        if part.kind == "public_asset":
            artifact_id, access, public_revisions = await public_media_context_source(
                session, project_id, part, uses=uses,
            )
            result.append(MediaContextSourceGrant(
                origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
                artifact_id=artifact_id, content_hash=part.expected_content_hash,
                input_role=f"context:{offset + len(result)}", source_revisions=public_revisions,
                access=access,
            ))
            continue
        await resolve_visual_source(session, project_id, part, lock=True)
        revisions = await vision_source_revisions(
            session, project_id=project_id,
            artifact_ids=[part.artifact_id] if part.kind == "artifact" else [],
            file_revision_ids=(part.file_revision_id,) if part.kind == "file" else (),
            required_uses=uses,
        )
        lookup = await _media_revision_subjects(
            session, project_id=project_id, revisions={UUID(key) for key in revisions},
            current=True,
        )
        by_subject = {subject: revision for revision, (subject, _) in lookup.items()}
        admitted_subjects.update(by_subject)
        native_producer_run_id = None
        if not by_subject and part.kind == "artifact":
            originals = await read_media_origin_snapshots(session, project_id, {part.artifact_id})
            native_producer_run_id = originals.get(part.artifact_id, (None, None))[0]
            if native_producer_run_id is None:
                raise _media_source_blocked()
        result.append(MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            artifact_id=part.artifact_id if part.kind == "artifact" else None,
            file_revision_id=part.file_revision_id if part.kind == "file" else None,
            native_producer_run_id=native_producer_run_id,
            content_hash=part.expected_content_hash,
            input_role=f"context:{offset + len(result)}", source_revisions=by_subject,
        ))
    prior = await _media_revision_subjects(
        session, project_id=project_id, revisions=prior_revisions,
    )
    if {subject for subject, _ in prior.values()} != admitted_subjects:
        raise _media_source_blocked()
    return result


async def freeze_media_context_sources(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, purpose: Literal["provider", "render"] = "provider",
) -> tuple[MediaContextSourceGrant, ...]:
    """Check media uses under the Project fence without reading bodies or sending images."""
    grants: list[MediaContextSourceGrant] = []
    uses = _CONTEXT_USES[purpose]
    for origin, snapshot in await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
    ):
        raw_ref = snapshot.get("ref")
        if origin.kind == "vision":
            grants.extend(await _media_vision_inputs(
                session, project_id=project.id, origin=origin, snapshot=snapshot,
                offset=len(grants), uses=uses,
            ))
        elif isinstance(raw_ref, dict) and "reference_id" in raw_ref:
            grants.extend(await _media_knowledge_inputs(
                session, project=project, actor_id=actor_id, origin=origin, snapshot=snapshot,
                offset=len(grants), purpose=purpose,
            ))
        else:
            files = await _media_research_files(
                session, project_id=project.id, snapshot=snapshot, uses=uses,
            )
            if len(grants) + len(files) > MAX_MEDIA_CONTEXT_SOURCES:
                raise _unproven()
            subjects = await _media_revision_subjects(
                session, project_id=project.id, revisions=set(files.values()), current=True,
            )
            documents = dict((await session.execute(select(
                ProjectFileRevision.id, ProjectFileRevision.content_hash,
            ).where(
                ProjectFileRevision.project_id == project.id, ProjectFileRevision.id.in_(files),
            ))).tuples().all())
            if documents.keys() != files.keys():
                raise _media_source_blocked()
            for file_id, revision in files.items():
                subject_id, subject_file = subjects[revision]
                digest = documents[file_id]
                if subject_file != file_id or not digest:
                    raise _media_source_blocked()
                grants.append(MediaContextSourceGrant(
                    origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
                    file_revision_id=file_id, content_hash=digest,
                    input_role=f"context:{len(grants)}",
                    source_revisions={subject_id: revision},
                ))
        if (
            len(grants) > MAX_MEDIA_CONTEXT_SOURCES
            or sum(len(grant.source_revisions) for grant in grants) > 1024
        ):
            raise _unproven()
    return tuple(grants)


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
    basis = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
    await require_source_basis(
        session, basis=basis, project=project, actor_id=actor_id,
        thread_id=thread_id, model_resolution=model_resolution,
    )
    return basis
