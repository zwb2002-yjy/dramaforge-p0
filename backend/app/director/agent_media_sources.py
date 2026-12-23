"""Authorize and freeze the media and plan sources visible to model context."""

from __future__ import annotations

import re
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.from_artifact_service import MediaSource, read_media_origin_snapshots
from app.assets.knowledge_references import KnowledgeReferenceService
from app.assets.models import ProjectFileRevision
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.assets.source_use import vision_source_revisions
from app.assets.source_use_models import SourceUseRevision, SourceUseSubject
from app.assets.vision_files import FileVisualSource
from app.assets.vision_media import resolve_visual_source
from app.assets.vision_public import public_media_context_source
from app.director.agent_formal_sources import (
    _plan_origin_basis,
    _story_basis_key,
    _story_ref_origin,
    require_formal_story_refs,
    vision_revision_basis,
)
from app.director.agent_source_basis import (
    AgentSourceBasis,
    AgentSourceOrigin,
    SourceKind,
    _unproven,
    read_source_basis,
)
from app.director.asset_sources import require_asset_reads
from app.director.film_materials import require_material_reads
from app.director.library_citations import validate_library_references
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.material_context_sources import freeze_material_context_sources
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
    KnowledgeContextAccess,
    LibraryContextAccess,
    MediaContextSourceGrant,
)
from app.shared.story_provenance import (
    MAX_STORY_DERIVATION_DEPTH,
    FormalEditReadRef,
    FormalSourceReadRef,
)
from app.shared.vision import MAX_VISION_PARTS, SourceMediaInput

_CONTEXT_USES = {
    "provider": frozenset({"creation", "external_processing"}),
    "render": frozenset({"creation", "export"}),
}

_VISUAL_PARTS: TypeAdapter[list[SourceMediaInput]] = TypeAdapter(
    Annotated[list[SourceMediaInput], Field(min_length=1, max_length=MAX_VISION_PARTS)]
)

type ResolvedVisionSource = tuple[SourceMediaInput, MediaSource | FileVisualSource]


async def _require_vision_source(
    session: AsyncSession, *, project: Project, snapshot: dict[str, object],
    model_resolution: dict[str, object],
) -> tuple[dict[str, object], list[ResolvedVisionSource]]:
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
    resolved = [
        (part, await resolve_visual_source(session, project.id, part, lock=True))
        for part in parts
    ]
    revisions = await vision_revision_basis(session, project_id=project.id, parts=parts)
    if revisions != snapshot.get("source_revisions"):
        raise _unproven()
    return {"source_revisions": revisions, "egress": admission.evidence()}, resolved


async def _origin_snapshots(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID | None, ancestry: frozenset[tuple[str, UUID]] = frozenset(),
    library_uses: frozenset[str] = frozenset({"research"}),
    frozen_render: bool = False,
) -> list[tuple[AgentSourceOrigin, dict[str, object]]]:
    await require_asset_reads(session, project.id, basis.asset_reads)
    if basis.material_reads:
        await require_material_reads(
            session, project=project, actor_id=actor_id, reads=basis.material_reads,
            external="external_processing" in library_uses,
        )
    if basis.library_refs:
        await validate_library_references(
            session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
            refs=basis.library_refs, required_uses=library_uses,
            frozen_render=frozen_render,
        )
    if not basis.origins:
        return []
    direct = [source for source in basis.origins if source.formal_read is None]
    if direct and thread_id is None:
        raise _unproven()
    required = {source.turn_id for source in direct}
    turns = {turn.id: turn for turn in await session.scalars(select(DirectorTurn).where(
        DirectorTurn.id.in_(required), DirectorTurn.project_id == project.id,
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id, DirectorTurn.turn_kind == "agent",
    ).execution_options(populate_existing=True))} if required else {}
    if turns.keys() != required:
        raise _unproven()
    snapshots: dict[tuple[UUID, SourceKind], tuple[AgentSourceOrigin, dict[str, object]]] = {}
    for source in direct:
        turn = turns[source.turn_id]
        snapshot = turn.intent_snapshot.get(source.kind)
        if (
            not isinstance(snapshot, dict)
            or content_hash(snapshot) != source.snapshot_hash
            or source not in read_source_basis(turn.response_summary.get("source_basis")).origins
        ):
            raise _unproven()
        snapshots[(source.turn_id, source.kind)] = (source, snapshot)
    qualified: dict[FormalSourceReadRef, list[AgentSourceOrigin]] = {}
    for source in basis.origins:
        if source.formal_read is not None:
            qualified.setdefault(source.formal_read, []).append(source)
    await require_formal_story_refs(
        session, project=project, actor_id=actor_id,
        refs=[ref for ref in qualified if not isinstance(ref, FormalEditReadRef)],
    )
    for ref, sources in qualified.items():
        key = _story_basis_key(ref)
        if key in ancestry or len(ancestry) >= MAX_STORY_DERIVATION_DEPTH:
            raise _unproven()
        origin_thread, original = await _story_ref_origin(
            session, project=project, actor_id=actor_id, ref=ref,
        )
        identities = {(src.turn_id, src.kind, src.snapshot_hash) for src in original.origins}
        if any((src.turn_id, src.kind, src.snapshot_hash) not in identities for src in sources):
            raise _unproven()
        inherited = await _origin_snapshots(
            session, basis=original, project=project, actor_id=actor_id,
            thread_id=origin_thread, ancestry=ancestry | {key}, library_uses=library_uses,
            frozen_render=frozen_render,
        )
        for source, snapshot in inherited:
            identity = (source.turn_id, source.kind)
            prior = snapshots.get(identity)
            if prior is not None and prior[0].snapshot_hash != source.snapshot_hash:
                raise _unproven()
            snapshots[identity] = (source, snapshot)
        if len(snapshots) > 128:
            raise _unproven()
    return [snapshots[key] for key in sorted(snapshots)]


async def require_source_basis(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
    library_uses: frozenset[str] = frozenset({"research"}),
    submission_turn_id: UUID | None = None,
) -> list[dict[str, object]]:
    """Restore origin metadata and decide current permission without sending source media."""
    admissions = []
    for source, snapshot in await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
        library_uses=library_uses,
    ):
        if source.kind == "research":
            proof = await require_discussion_source(
                session, project=project, actor_id=actor_id,
                snapshot=snapshot, resolution=model_resolution,
                current_submission=(
                    source.turn_id == submission_turn_id and source.formal_read is None
                ),
            )
        else:
            proof, _ = await _require_vision_source(
                session, project=project, snapshot=snapshot, model_resolution=model_resolution,
            )
        admissions.append({"origin": source.model_dump(mode="json"), **proof})
    return admissions


async def authorized_history_vision_sources(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object], turn_ids: set[UUID],
) -> dict[UUID, list[ResolvedVisionSource]]:
    """Read the exact prior vision input under the current actor and destination."""
    origins = tuple(
        origin for origin in basis.origins
        if origin.turn_id in turn_ids and origin.kind == "vision" and origin.formal_read is None
    )
    if {origin.turn_id for origin in origins} != turn_ids:
        raise _unproven()
    resolved: dict[UUID, list[ResolvedVisionSource]] = {}
    for origin, snapshot in await _origin_snapshots(
        session, basis=AgentSourceBasis(origins=origins), project=project,
        actor_id=actor_id, thread_id=thread_id,
    ):
        _, resolved[origin.turn_id] = await _require_vision_source(
            session, project=project, snapshot=snapshot, model_resolution=model_resolution,
        )
    return resolved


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
    if ref.excerpts is not None:
        raise _media_source_blocked()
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
    thread_id: UUID | None, purpose: Literal["provider", "render"] = "provider",
) -> tuple[MediaContextSourceGrant, ...]:
    """Check media uses under the Project fence without reading bodies or sending images."""
    grants: list[MediaContextSourceGrant] = []
    uses = _CONTEXT_USES[purpose]
    snapshots = await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
        library_uses=uses | {"research"}, frozen_render=purpose == "render",
    )
    grants.extend(await freeze_material_context_sources(
        session, project=project, actor_id=actor_id, reads=basis.material_reads,
        uses=uses, offset=len(grants),
    ))
    if basis.library_refs or basis.asset_reads:
        origin_ids = ({ref.origin_turn_id for ref in basis.library_refs}
                      | {ref.origin_turn_id for ref in basis.asset_reads})
        origin_bases = {
            turn.id: read_source_basis(turn.response_summary.get("source_basis"))
            for turn in await session.scalars(select(DirectorTurn).where(
                DirectorTurn.id.in_(origin_ids),
                DirectorTurn.project_id == project.id,
                DirectorTurn.workspace_id == project.workspace_id,
                DirectorTurn.actor_id == actor_id,
                DirectorTurn.turn_kind == "agent",
            ))
        }
        for ref in basis.library_refs:
            if (
                ref.origin_turn_id is None or ref.origin_turn_id not in origin_bases
                or not origin_bases[ref.origin_turn_id].includes_library_reference(ref)
            ):
                raise _unproven()
            identity = ref.model_dump(mode="json", exclude={"origin_turn_id"})
            origin_hash = content_hash(identity)
            grants.append(MediaContextSourceGrant(
                origin_turn_id=ref.origin_turn_id, origin_snapshot_hash=origin_hash,
                content_hash=ref.content_hash or origin_hash, input_role=f"context:{len(grants)}",
                source_revisions={}, access=ref.production_access(),
            ))
        for asset in basis.asset_reads:
            if (
                asset.origin_turn_id not in origin_bases
                or asset not in origin_bases[asset.origin_turn_id].asset_reads
            ):
                raise _unproven()
            origin_hash = content_hash(asset.model_dump(mode="json", exclude={"origin_turn_id"}))
            grants.append(MediaContextSourceGrant(
                origin_turn_id=asset.origin_turn_id, origin_snapshot_hash=origin_hash,
                content_hash=origin_hash, input_role=f"context:{len(grants)}", source_revisions={},
                access=LibraryContextAccess(
                    doc_id=asset.asset_id, revision_id=asset.asset_id, source_kind="asset",
                    scope="project", asset_version=asset.asset_version,
                ),
            ))
    for origin, snapshot in snapshots:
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
    basis = await _plan_origin_basis(
        session, plan=plan, project=project, actor_id=actor_id, thread_id=thread_id,
    )
    await require_source_basis(
        session, basis=basis, project=project, actor_id=actor_id,
        thread_id=thread_id, model_resolution=model_resolution,
    )
    return basis
