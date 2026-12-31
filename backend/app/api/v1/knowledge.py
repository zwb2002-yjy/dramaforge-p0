"""Knowledge API."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, cast
from urllib.parse import quote, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project, User
from app.access.project_data_policy import ProjectDataPolicy
from app.access.projects import ProjectService
from app.api.deps import (
    CsrfDep,
    CurrentUser,
    SelectedWorkspace,
    SessionDep,
    require_selected_workspace,
)
from app.api.schemas.knowledge import (
    AnalysisAcceptanceInput,
    AnalysisDetail,
    AnalysisPage,
    AnalysisPreviewInput,
    AnalysisPreviewRead,
    AnalysisResultPage,
    AnalysisResultRead,
    AnalysisSummary,
    CitationRead,
    CitationWrite,
    EgressPolicyPut,
    EgressPolicyRead,
    ExtractionAcceptanceRead,
    ExtractionRead,
    ExtractionSummary,
    ImpactItem,
    KnowledgeAppend,
    KnowledgeCreate,
    KnowledgeEntryPage,
    KnowledgeEntryRead,
    KnowledgeReceiptRead,
    KnowledgeRevisionPage,
    KnowledgeWithdraw,
    LibraryChunkPage,
    LibraryItemPage,
    LibraryPermissionChange,
    LibraryPermissionRead,
    ProjectCloudAccess,
    ProjectCloudAccessChange,
    ProjectFileRead,
    PublicAssetPage,
    PublicAssetPatch,
    PublicAssetReadModel,
    PublicItemPage,
    PublicItemRead,
    PublicLinkCreate,
    PublicLinkPage,
    PublicLinkPatch,
    PublicLinkReadModel,
    ReferencePage,
    ReferencePatch,
    ReferenceReadModel,
    ReferenceWrite,
    ResearchAccept,
    ResearchAcceptanceRead,
    ResearchArchive,
    ResearchCreate,
    ResearchReceiptRead,
    ResearchRestore,
    ResearchResultPage,
    ResearchResultRead,
    ResearchRevisionRead,
    ResearchVersioned,
    RevisionPage,
    RevisionSummary,
    SourceCapabilitiesRead,
    SourceCapabilityFormat,
    SourceFragmentPage,
    SourceFragmentRead,
    SourceLinkWrite,
    SourceNoteInput,
    SourceRetry,
    SourceRevisionRead,
    SourceUseImpact,
    SourceUseRead,
    SourceUseReceipt,
    SourceUseState,
    SourceUseWrite,
)
from app.assets.knowledge import (
    KnowledgeMutationReceipt,
    KnowledgeService,
    PublicSourceNote,
    SourceLinkInput,
)
from app.assets.knowledge_models import KnowledgeEntry
from app.assets.knowledge_public import KnowledgeRevisionRead
from app.assets.knowledge_references import KnowledgeReferenceService, ReferenceRead
from app.assets.library_contracts import (
    LibraryItem,
    LibraryKind,
    LibraryPermission,
    LibraryScope,
    SearchHit,
)
from app.assets.library_service import LibraryService
from app.assets.models import ProjectFile, ProjectFileRevision
from app.assets.project_files import ExtractionAcceptance, ProjectFileService, SourceAccepted
from app.assets.public_assets import (
    ProjectPublicAssetLinkService,
    ProjectPublicLinkRead,
    PublicAssetRead,
    PublicAssetService,
    PublicContent,
    PublicItemSummary,
)
from app.assets.research import (
    CitationInput,
    CitationSourceView,
    ResearchMutationReceipt,
    ResearchService,
)
from app.assets.research_analysis import (
    AnalysisPreview,
    ResearchAnalysisService,
    TargetResult,
)
from app.assets.research_analysis_models import ResearchAnalysis, ResearchAnalysisResult
from app.assets.research_bodies import content_hash, summary_text
from app.assets.research_models import (
    ResearchResult,
    ResearchResultRevision,
)
from app.assets.retrieval_embedding import configured_embedding
from app.assets.source_models import SourceExtraction
from app.assets.source_parser import source_capabilities
from app.assets.source_permissions import SourcePermissions
from app.assets.source_retrieval import SourceRetrieval
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.contracts.domain_events import ProjectEgressPolicyChanged
from app.contracts.egress_preview import EgressPreview, PayloadSummary, SourceEligibility
from app.director.research_import import ResearchAcceptance
from app.director.text_transport import research_model_identity, resolve_agent_text_model
from app.events.models import EventLog
from app.execution.models import Artifact
from app.production.application.events import append_production_notice
from app.shared.errors import AppError, NotFoundError, ValidationAppError
from app.storage.minio_store import get_object_store

_INLINE_MEDIA = frozenset({
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "video/mp4",
        "video/webm",
        "audio/mpeg",
        "audio/wav",
        "audio/x-wav",
        "audio/ogg",
        "audio/mp4",
    })

router = APIRouter(tags=["knowledge"], dependencies=[Depends(require_selected_workspace)])


def _knowledge_receipt(receipt: KnowledgeMutationReceipt) -> KnowledgeReceiptRead:
    return KnowledgeReceiptRead(
        entry_id=receipt.entry_id,
        revision_id=receipt.revision_id,
        result_entry_version=receipt.result_entry_version,
        publication_status=receipt.publication_status,
        content_hash=receipt.content_hash,
    )


def _entry_read(entry: KnowledgeEntry, current: KnowledgeRevisionRead | None) -> KnowledgeEntryRead:
    return KnowledgeEntryRead(
        shared_content_state=current.shared_content_state if current else "unavailable",
        id=entry.id,
        kind=entry.kind,
        version=entry.version,
        publication_status=entry.publication_status,
        current_revision_id=entry.current_revision_id,
        title=current.title if current is not None else None,
        summary=summary_text(entry.kind, current.body) if current is not None else None,
        allowed_uses=[str(value) for value in current.allowed_uses] if current is not None else [],
        updated_at=current.created_at if current is not None else None,
    )


def _notes(values: list[SourceNoteInput]) -> list[PublicSourceNote]:
    return [
        PublicSourceNote(
            label=value.label, public_url=value.public_url, locator_note=value.locator_note
        )
        for value in values
    ]


def _links(values: list[SourceLinkWrite]) -> list[SourceLinkInput]:
    return [
        SourceLinkInput(
            project_id=value.project_id,
            research_revision_id=value.research_revision_id,
        )
        for value in values
    ]


async def _current(
    service: KnowledgeService, entry: KnowledgeEntry
) -> KnowledgeRevisionRead | None:
    if entry.current_revision_id is None:
        return None
    return await service.read_revision(entry.current_revision_id)


@router.post("/knowledge/entries", response_model=KnowledgeReceiptRead, status_code=201)
async def create_knowledge_entry(
    body: KnowledgeCreate,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> KnowledgeReceiptRead:
    service = KnowledgeService(session, actor=user)
    receipt = await service.create_entry(
        workspace_id=body.workspace_id,
        kind=body.kind,
        title=body.title,
        body=body.body,
        allowed_uses=body.allowed_uses,
        public_source_notes=_notes(body.public_source_notes),
        source_links=_links(body.source_links),
        operation=body.operation, tags=body.tags, allow_ai=body.allow_ai,
        request_key=body.request_key,
    )
    await session.commit()
    return _knowledge_receipt(receipt)


@router.get("/knowledge/entries", response_model=KnowledgeEntryPage)
async def list_knowledge_entries(
    user: CurrentUser,
    session: SessionDep,
    kind: str | None = Query(default=None, max_length=24),
    status: str = Query(default="published", max_length=16),
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> KnowledgeEntryPage:
    service = KnowledgeService(session, actor=user)
    rows, total = await service.list_entries(
        kind=kind, status=status, query=q, limit=limit, offset=offset
    )
    items: list[KnowledgeEntryRead] = []
    for entry in rows:
        items.append(_entry_read(entry, await _current(service, entry)))
    return KnowledgeEntryPage(
        items=items,
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.get("/knowledge/entries/{entry_id}", response_model=KnowledgeEntryRead)
async def read_knowledge_entry(
    entry_id: UUID, user: CurrentUser, session: SessionDep
) -> KnowledgeEntryRead:
    service = KnowledgeService(session, actor=user)
    entry = await service.read_entry(entry_id)
    return _entry_read(entry, await _current(service, entry))


@router.get("/knowledge/entries/{entry_id}/revisions", response_model=KnowledgeRevisionPage)
async def list_knowledge_revisions(
    entry_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> KnowledgeRevisionPage:
    service = KnowledgeService(session, actor=user)
    rows, total = await service.list_revisions(entry_id, limit=limit, offset=offset)
    return KnowledgeRevisionPage(
        items=rows,
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.post(
    "/knowledge/entries/{entry_id}/revisions",
    response_model=KnowledgeReceiptRead,
    status_code=201,
)
async def append_knowledge_revision(
    entry_id: UUID,
    body: KnowledgeAppend,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> KnowledgeReceiptRead:
    service = KnowledgeService(session, actor=user)
    receipt = await service.append_revision(
        entry_id,
        expected_version=body.expected_version,
        title=body.title,
        body=body.body,
        allowed_uses=body.allowed_uses,
        public_source_notes=(
            _notes(body.public_source_notes) if body.public_source_notes is not None else None
        ),
        source_links=_links(body.source_links),
        operation=body.operation, tags=body.tags,
        request_key=body.request_key,
    )
    await session.commit()
    return _knowledge_receipt(receipt)


@router.post(
    "/knowledge/entries/{entry_id}/withdraw",
    response_model=KnowledgeReceiptRead,
    status_code=201,
)
async def withdraw_knowledge_entry(
    entry_id: UUID,
    body: KnowledgeWithdraw,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> KnowledgeReceiptRead:
    service = KnowledgeService(session, actor=user)
    receipt = await service.withdraw(
        entry_id, expected_version=body.expected_version, request_key=body.request_key
    )
    await session.commit()
    return _knowledge_receipt(receipt)


def _reference_read(reference: ReferenceRead) -> ReferenceReadModel:
    return ReferenceReadModel(
        id=reference.id,
        project_id=reference.project_id,
        knowledge_entry_id=reference.knowledge_entry_id,
        knowledge_revision_id=reference.knowledge_revision_id,
        allowed_use=reference.allowed_use,
        version=reference.version,
        detached_at=reference.detached_at,
        availability=reference.availability,
    )


@router.get("/projects/{project_id}/knowledge-references", response_model=ReferencePage)
async def list_knowledge_references(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    active: bool = True,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ReferencePage:
    service = KnowledgeReferenceService(session, actor=user, project_id=project_id)
    rows, total = await service.list(active=active, limit=limit, offset=offset)
    return ReferencePage(
        items=[_reference_read(row) for row in rows],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.post(
    "/projects/{project_id}/knowledge-references",
    response_model=ReferenceReadModel,
    status_code=201,
)
async def create_knowledge_reference(
    project_id: UUID,
    body: ReferenceWrite,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> ReferenceReadModel:
    service = KnowledgeReferenceService(session, actor=user, project_id=project_id)
    reference, created = await service.create(
        knowledge_entry_id=body.knowledge_entry_id,
        knowledge_revision_id=body.knowledge_revision_id,
        allowed_use=body.allowed_use,
    )
    await session.commit()
    if not created:
        response.status_code = 200
    return _reference_read(reference)


@router.patch(
    "/projects/{project_id}/knowledge-references/{reference_id}",
    response_model=ReferenceReadModel,
)
async def patch_knowledge_reference(
    project_id: UUID,
    reference_id: UUID,
    body: ReferencePatch,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ReferenceReadModel:
    service = KnowledgeReferenceService(session, actor=user, project_id=project_id)
    reference = await service.patch(
        reference_id, expected_version=body.expected_version, attached=body.attached
    )
    await session.commit()
    return _reference_read(reference)


def _acceptance(acceptance: ExtractionAcceptance) -> ExtractionAcceptanceRead:
    return ExtractionAcceptanceRead(
        file_revision_id=acceptance.file_revision_id,
        accepted_attempt=acceptance.accepted_attempt,
        event_id=acceptance.event_id,
        processor_profile_revision=acceptance.processor_profile_revision,
        action=acceptance.action,
    )


def _source_flow_acceptor(
    session: SessionDep, user: CurrentUser, project_id: UUID,
) -> SourceAccepted:
    from app.director.fixed_file_flows import confirm_source_extraction

    async def accepted(revision: ProjectFileRevision, event: EventLog) -> None:
        project = await ProjectService(session).get_project_for_owner(
            project_id=project_id, actor=user,
        )
        await confirm_source_extraction(
            session, project=project, actor=user, revision=revision, event=event,
        )

    return accepted


def _file_summary(extraction: SourceExtraction) -> ExtractionSummary:
    return ExtractionSummary(
        id=extraction.id,
        file_revision_id=extraction.file_revision_id,
        attempt=extraction.attempt,
        parser_key=extraction.parser_key,
        parser_version=extraction.parser_version,
        extraction_schema_version=extraction.extraction_schema_version,
        content_hash=extraction.content_hash,
        coverage=extraction.coverage,
        completed_at=extraction.completed_at,
    )


def _file_read(item: ProjectFile, revision: ProjectFileRevision) -> ProjectFileRead:
    return ProjectFileRead(
        id=item.id,
        project_id=item.project_id,
        filename=revision.filename,
        version=item.version,
        content_version=item.content_version,
        revision_id=revision.id,
        revision_number=revision.number,
        content_hash=revision.content_hash,
        byte_size=revision.byte_size,
        status=revision.status,
        attempt=revision.attempt,
        error_code=revision.error_code,
        current_extraction_id=revision.current_extraction_id,
        source_available=item.detached_at is None,
        created_at=revision.created_at,
    )


@router.get(
    "/projects/{project_id}/source-capabilities", response_model=SourceCapabilitiesRead
)
async def read_source_capabilities(
    project_id: UUID, user: CurrentUser, session: SessionDep
) -> SourceCapabilitiesRead:
    """Read-only capability answer; zero parsing and zero model calls."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    payload = source_capabilities()
    return SourceCapabilitiesRead(
        profile_revision=payload["profile_revision"],
        formats=[SourceCapabilityFormat.model_validate(item) for item in payload["formats"]],
        components=payload["components"],
        auto_analysis=payload["auto_analysis"],
    )


@router.post(
    "/projects/{project_id}/files",
    response_model=ProjectFileRead,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
)
async def upload_source(
    project_id: UUID,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    filename: str = Query(min_length=1, max_length=260),
    request_key: str = Query(min_length=1, max_length=160),
    file_id: UUID | None = None,
    allow_ai: bool | None = None,
    expected_version: int | None = Query(default=None, ge=1),
) -> ProjectFileRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id,
        on_accept=_source_flow_acceptor(session, user, project_id),
    )
    revision = await service.upload(
        filename=filename,
        data=request.stream(),
        mime_type=request.headers.get("content-type", "application/octet-stream"),
        request_key=request_key,
        file_id=file_id, allow_ai=allow_ai,
        expected_version=expected_version,
    )
    item, _revision = await service.read_revision(revision.id)
    await session.commit()
    return _file_read(item, revision)


@router.get("/projects/{project_id}/files", response_model=list[ProjectFileRead])
async def list_sources(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    q: str | None = Query(default=None, max_length=200),
) -> list[ProjectFileRead]:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    rows = await service.list_current_files(limit=limit, offset=offset, query=q)
    return [_file_read(item, revision) for item, revision in rows]


@router.get("/projects/{project_id}/files/{file_id}", response_model=ProjectFileRead)
async def read_source(
    project_id: UUID, file_id: UUID, user: CurrentUser, session: SessionDep
) -> ProjectFileRead:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    return _file_read(*await service.read_current(file_id))


@router.get(
    "/projects/{project_id}/file-revisions/{revision_id}", response_model=SourceRevisionRead
)
async def read_source_revision(
    project_id: UUID,
    revision_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> SourceRevisionRead:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    item, revision = await service.read_revision(revision_id)
    extraction = (
        await service.read_extraction(revision.current_extraction_id)
        if revision.current_extraction_id is not None
        else None
    )
    return SourceRevisionRead(
        source=_file_read(item, revision),
        extraction=_file_summary(extraction) if extraction is not None else None,
        source_available=item.detached_at is None,
    )


@router.get(
    "/projects/{project_id}/extractions/{extraction_id}", response_model=ExtractionRead
)
async def read_extraction(
    project_id: UUID, extraction_id: UUID, user: CurrentUser, session: SessionDep
) -> ExtractionRead:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    extraction = await service.read_extraction(extraction_id)
    return ExtractionRead(
        **_file_summary(extraction).model_dump(),
        processor_evidence=extraction.processor_evidence,
    )


@router.get(
    "/projects/{project_id}/extractions/{extraction_id}/fragments",
    response_model=SourceFragmentPage,
)
async def list_fragments(
    project_id: UUID,
    extraction_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    locator_kind: str | None = Query(default=None, max_length=24),
) -> SourceFragmentPage:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    # Authorizes the project and rejects extractions of another project.
    extraction = await service.read_extraction(extraction_id)
    fragments, total = await service.list_fragments(
        extraction_id, limit=limit, offset=offset, locator_kind=locator_kind
    )
    return SourceFragmentPage(
        items=[
            SourceFragmentRead(
                id=fragment.id,
                extraction_id=fragment.extraction_id,
                file_revision_id=fragment.file_revision_id,
                ordinal=fragment.ordinal,
                locator_kind=fragment.locator_kind,
                locator=fragment.locator,
                extraction_schema_version=extraction.extraction_schema_version,
                text_content=fragment.text_content,
                content_hash=fragment.content_hash,
                extraction_method=fragment.extraction_method,
                processor_ref=fragment.processor_ref,
                evidence_meta=fragment.evidence_meta,
                source_available=True,
                limitations=fragment.limitations,
            )
            for fragment in fragments
        ],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.get("/projects/{project_id}/file-revisions/{revision_id}/original")
async def download_source(
    project_id: UUID,
    revision_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    preview: bool = False,
) -> Response:
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    work = TemporaryDirectory(prefix="df-source-download-")
    try:
        original = Path(work.name) / "original"
        revision = await service.original(revision_id, destination=original)
        inline = preview and revision.mime_type in _INLINE_MEDIA
        disposition = "inline" if inline else "attachment"
        return FileResponse(
            original,
            media_type=revision.mime_type if inline else "application/octet-stream",
            headers={
                "Content-Disposition": (
                    f"{disposition}; filename*=UTF-8''{quote(revision.filename, safe='')}"
                ),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
            background=BackgroundTask(work.cleanup),
        )
    except BaseException:
        work.cleanup()
        raise


@router.post(
    "/projects/{project_id}/file-revisions/{revision_id}/retry",
    response_model=ExtractionAcceptanceRead,
    status_code=202,
)
async def retry_source(
    project_id: UUID,
    revision_id: UUID,
    body: SourceRetry,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ExtractionAcceptanceRead:
    """Accept one retry of a failed local extraction under a frozen profile."""
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id,
        on_accept=_source_flow_acceptor(session, user, project_id),
    )
    acceptance = await service.accept_extraction(
        revision_id,
        action="retry",
        request_key=body.request_key,
        expected_file_version=body.expected_file_version,
        expected_attempt=body.expected_attempt,
        expected_extraction_id=body.expected_extraction_id,
        processor_profile_revision=body.processor_profile_revision,
    )
    await session.commit()
    return _acceptance(acceptance)


@router.post(
    "/projects/{project_id}/file-revisions/{revision_id}/reparse",
    response_model=ExtractionAcceptanceRead,
    status_code=202,
)
async def reparse_source(
    project_id: UUID,
    revision_id: UUID,
    body: SourceRetry,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ExtractionAcceptanceRead:
    """Accept one explicit re-identification of an already parsed source."""
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id,
        on_accept=_source_flow_acceptor(session, user, project_id),
    )
    acceptance = await service.accept_extraction(
        revision_id,
        action="reparse",
        request_key=body.request_key,
        expected_file_version=body.expected_file_version,
        expected_attempt=body.expected_attempt,
        expected_extraction_id=body.expected_extraction_id,
        processor_profile_revision=body.processor_profile_revision,
    )
    await session.commit()
    return _acceptance(acceptance)


@router.delete("/projects/{project_id}/files/{file_id}", response_model=ProjectFileRead)
async def unlink_source(
    project_id: UUID,
    file_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    expected_version: int = Query(ge=1),
) -> ProjectFileRead:
    from app.director.business_flows import BusinessFlowService
    from app.director.fixed_file_flows import (
        lock_file_run,
        reconcile_file_flow,
        source_flow_for_attempt,
    )

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    service = ProjectFileService(
        session, store=get_object_store(), actor=user, project_id=project_id
    )
    item = await service.unlink(file_id, expected_version=expected_version)
    _item, revision = await service.read_current(file_id)
    flow = await source_flow_for_attempt(
        session, project_id=project.id, revision_id=revision.id, attempt=revision.attempt,
    )
    if flow is not None:
        run = await lock_file_run(session, flow)
        await reconcile_file_flow(
            session, flows=BusinessFlowService(session, actor=user, project=project),
            run=run, instance=flow,
        )
    await session.commit()
    return _file_read(item, revision)


def _citation_read(view: CitationSourceView, *, event: bool) -> CitationRead:
    override, limitations = view.location_override()
    return CitationRead(
        id=view.citation.id,
        source_fragment_id=view.citation.source_fragment_id,
        file_revision_id=view.citation.file_revision_id,
        claim_key=view.citation.claim_key,
        locator_override=override,
        quoted_text=(
            view.citation.quoted_text
            if view.source_available or not (event or view.citation.claim_key == "identity") else ""
        ),
        source_available=view.source_available,
        extraction_method=view.fragment.extraction_method,
        limitations=limitations,
        filename=view.filename,
        file_version=view.file_version,
        extraction_schema_version=view.extraction_schema_version,
        locator=view.fragment.locator,
    )


def _service(session: AsyncSession, user: CurrentUser, project_id: UUID) -> ResearchService:
    return ResearchService(session, actor=user, project_id=project_id)


def _research_summary(revision: ResearchResultRevision, kind: str) -> RevisionSummary:
    return RevisionSummary(
        id=revision.id,
        number=revision.number,
        origin=revision.origin,
        verification=revision.verification,
        content_hash=revision.content_hash,
        summary=summary_text(kind, revision.body),
        created_at=revision.created_at,
    )


def _result_read(
    result: ResearchResult, current: ResearchResultRevision | None
) -> ResearchResultRead:
    return ResearchResultRead(
        id=result.id,
        project_id=result.project_id,
        kind=result.kind,
        version=result.version,
        archived_at=result.archived_at,
        current_revision_id=result.current_revision_id,
        current=_research_summary(current, result.kind) if current is not None else None,
    )


def _research_receipt(receipt: ResearchMutationReceipt) -> ResearchReceiptRead:
    return ResearchReceiptRead(
        result_id=receipt.result_id,
        revision_id=receipt.revision_id,
        result_version=receipt.result_version,
        revision_number=receipt.revision_number,
        origin=receipt.origin,
        content_hash=receipt.content_hash,
    )


def _citations(items: list[CitationWrite]) -> list[CitationInput]:
    return [
        CitationInput(
            source_fragment_id=item.source_fragment_id,
            file_revision_id=item.file_revision_id,
            claim_key=item.claim_key,
            locator_override=item.locator_override,
            quoted_text=item.quoted_text,
        )
        for item in items
    ]


@router.get("/projects/{project_id}/research-results", response_model=ResearchResultPage)
async def list_research_results(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    kind: str | None = Query(default=None, max_length=24),
    q: str | None = Query(default=None, max_length=200),
    archived: bool = False,
    view: str = Query(default="current", max_length=16),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ResearchResultPage:
    service = _service(session, user, project_id)
    rows, total = await service.list_results(
        kind=kind, query=q, archived=archived, view=view, limit=limit, offset=offset
    )
    currents = await service.current_revisions(
        {row.current_revision_id for row in rows if row.current_revision_id is not None}
    )
    return ResearchResultPage(
        items=[
            _result_read(
                row, currents.get(row.current_revision_id) if row.current_revision_id else None
            )
            for row in rows
        ],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.post(
    "/projects/{project_id}/research-results",
    response_model=ResearchReceiptRead,
    status_code=201,
)
async def create_research_result(
    project_id: UUID,
    body: ResearchCreate,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchReceiptRead:
    service = _service(session, user, project_id)
    receipt = await service.create_result(
        kind=body.kind,
        body=body.body,
        verification=body.verification,
        citations=_citations(body.citations),
        request_key=body.request_key,
    )
    await session.commit()
    return _research_receipt(receipt)


@router.get(
    "/projects/{project_id}/research-results/{result_id}", response_model=ResearchResultRead
)
async def read_research_result(
    project_id: UUID, result_id: UUID, user: CurrentUser, session: SessionDep
) -> ResearchResultRead:
    service = _service(session, user, project_id)
    result = await service.read_result(result_id)
    current = (
        await service.read_revision(result.current_revision_id)
        if result.current_revision_id is not None
        else None
    )
    return _result_read(result, current)


@router.get(
    "/projects/{project_id}/research-results/{result_id}/revisions",
    response_model=RevisionPage,
)
async def list_research_revisions(
    project_id: UUID,
    result_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> RevisionPage:
    service = _service(session, user, project_id)
    result = await service.read_result(result_id)
    revisions, total = await service.list_revisions(result_id, limit=limit, offset=offset)
    return RevisionPage(
        items=[_research_summary(item, result.kind) for item in revisions],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.get(
    "/projects/{project_id}/research-revisions/{revision_id}",
    response_model=ResearchRevisionRead,
)
async def read_research_revision(
    project_id: UUID, revision_id: UUID, user: CurrentUser, session: SessionDep
) -> ResearchRevisionRead:
    service = _service(session, user, project_id)
    revision = await service.read_revision(revision_id)
    result = await service.read_result(revision.result_id)
    views = await service.citation_views(revision_id)
    return ResearchRevisionRead(
        **_research_summary(revision, result.kind).model_dump(),
        result_id=revision.result_id,
        body=revision.body,
        base_revision_id=revision.base_revision_id,
        restores_revision_id=revision.restores_revision_id,
        accepts_revision_id=revision.accepts_revision_id,
        applied_result_version=revision.applied_result_version,
        citations=[_citation_read(view, event=result.kind == "event") for view in views],
    )


@router.post(
    "/projects/{project_id}/research-results/{result_id}/revisions",
    response_model=ResearchReceiptRead,
    status_code=201,
)
async def append_research_revision(
    project_id: UUID,
    result_id: UUID,
    body: ResearchVersioned,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchReceiptRead:
    service = _service(session, user, project_id)
    receipt = await service.append_revision(
        result_id,
        expected_version=body.expected_version,
        base_revision_id=body.base_revision_id,
        body=body.body,
        verification=body.verification,
        citations=_citations(body.citations),
        request_key=body.request_key,
    )
    await session.commit()
    return _research_receipt(receipt)


@router.post(
    "/projects/{project_id}/research-results/{result_id}/accept",
    response_model=ResearchReceiptRead,
    status_code=201,
)
async def accept_research_candidate(
    project_id: UUID,
    result_id: UUID,
    body: ResearchAccept,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchReceiptRead:
    service = _service(session, user, project_id)
    receipt = await service.accept_candidate(
        result_id,
        expected_version=body.expected_version,
        candidate_revision_id=body.candidate_revision_id,
        base_revision_id=body.base_revision_id,
        request_key=body.request_key,
    )
    await session.commit()
    return _research_receipt(receipt)


@router.post(
    "/projects/{project_id}/research-results/{result_id}/restore",
    response_model=ResearchReceiptRead,
    status_code=201,
)
async def restore_research_revision(
    project_id: UUID,
    result_id: UUID,
    body: ResearchRestore,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchReceiptRead:
    service = _service(session, user, project_id)
    receipt = await service.restore(
        result_id,
        expected_version=body.expected_version,
        restore_revision_id=body.restore_revision_id,
        base_revision_id=body.base_revision_id,
        request_key=body.request_key,
    )
    await session.commit()
    return _research_receipt(receipt)


@router.patch(
    "/projects/{project_id}/research-results/{result_id}",
    response_model=ResearchResultRead,
)
async def archive_research_result(
    project_id: UUID,
    result_id: UUID,
    body: ResearchArchive,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchResultRead:
    service = _service(session, user, project_id)
    result = await service.archive(
        result_id, expected_version=body.expected_version, archived=body.archived
    )
    current = (
        await service.read_revision(result.current_revision_id)
        if result.current_revision_id is not None
        else None
    )
    await session.commit()
    return _result_read(result, current)


async def _model_identity(
    session: AsyncSession, project: Project
) -> tuple[dict[str, object] | None, str | None]:
    """Read-only model identity for the preview; never a model call."""
    try:
        resolved = await resolve_agent_text_model(session, project=project)
        return await research_model_identity(
            session, project.workspace_id, resolved.resolution
        ), None
    except AppError:
        return None, "text_model_unavailable"


@router.post(
    "/projects/{project_id}/file-revisions/{revision_id}/analysis-preview",
    response_model=AnalysisPreviewRead,
)
async def preview_research_analysis(
    project_id: UUID,
    revision_id: UUID,
    body: AnalysisPreviewInput,
    user: CurrentUser,
    session: SessionDep,
) -> AnalysisPreviewRead:
    """Zero model calls, zero writes: freeze what an accepted analysis would read."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    identity, blocker = await _model_identity(session, project)
    service = ResearchAnalysisService(session, actor=user, project_id=project_id)
    preview = await service.preview(
        revision_id,
        source_extraction_id=body.source_extraction_id,
        expected_file_version=body.expected_file_version,
        category_set=body.category_set,
        target_results=[
            TargetResult(result_id=item.result_id, base_revision_id=item.base_revision_id)
            for item in body.target_results
        ],
        model_identity=identity,
        model_blocker=blocker,
        requested_text_model_id=body.requested_text_model_id,
    )
    from app.director.research_import import MAX_CONTEXT_FRAGMENTS
    facts=preview.input_versions["egress"]
    assert isinstance(facts,dict)
    destination = None
    if rid:=facts.get("destination_revision_id"):
        destination=await session.scalar(select(ProviderDestinationRevision).where(
            ProviderDestinationRevision.id==UUID(str(rid)),ProviderDestinationRevision.workspace_id==project.workspace_id))
    raw_origin = (destination.route_manifest or {}).get("primary_origin") if destination else None
    eligible = preview.source_use_summary.get("allowed") is True
    loc = facts.get("processing_location")
    summary = EgressPreview(
        mode=str(facts["mode"]),
        policy_revision=int(facts["policy_revision"]),
        policy_revision_id=facts.get("policy_revision_id"),
        destination_revision_id=facts.get("destination_revision_id"),
        actual_processing_location=loc if loc in ("local", "external") else "unknown",
        destination_host=urlsplit(raw_origin).hostname if isinstance(raw_origin, str) else None,
        purpose=str(facts["purpose"]),
        required_purposes=facts["required_purposes"],
        payload_summary=PayloadSummary(
            file_count=1,
            fragment_count=min(
                int(str(preview.input_versions["fragment_count"])), MAX_CONTEXT_FRAGMENTS
            ),
        ),
        source_eligibility=SourceEligibility(
            allowed=eligible,
            status="eligible" if eligible else "blocked",
            eligibility_fingerprint=content_hash(preview.source_use_summary),
        ),
        blockers=preview.blockers,
    )
    return AnalysisPreviewRead(
        egress=summary,
        preview_fingerprint=preview.preview_fingerprint,
        source_revision_id=preview.source_revision_id,
        source_extraction_id=preview.source_extraction_id,
        input_versions=preview.input_versions,
        model_identity=preview.model_identity,
        source_use_summary=preview.source_use_summary,
        max_model_calls=preview.max_model_calls,
        missing_categories=preview.missing_categories,
        blockers=preview.blockers,
        expires_at=preview.expires_at,
    )


def _analysis_summary(analysis: ResearchAnalysis) -> AnalysisSummary:
    return AnalysisSummary(
        id=analysis.id,
        file_revision_id=analysis.file_revision_id,
        source_extraction_id=analysis.source_extraction_id,
        coverage=analysis.coverage,
        category_outcomes=analysis.category_outcomes,
        manifest_hash=analysis.manifest_hash,
        completed_at=analysis.completed_at,
    )


def _analysis_result(
    link: ResearchAnalysisResult,
    revision: ResearchResultRevision,
    is_current: bool,
) -> AnalysisResultRead:
    return AnalysisResultRead(
        result_id=revision.result_id,
        revision_id=revision.id,
        category=link.category,
        disposition="current" if is_current else "candidate",
    )


@router.get(
    "/projects/{project_id}/file-revisions/{revision_id}/analyses",
    response_model=AnalysisPage,
)
async def list_research_analyses(
    project_id: UUID,
    revision_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> AnalysisPage:
    service = ResearchAnalysisService(session, actor=user, project_id=project_id)
    rows, total = await service.list_analyses(revision_id, limit=limit, offset=offset)
    return AnalysisPage(
        items=[_analysis_summary(row) for row in rows],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.get(
    "/projects/{project_id}/analyses/{analysis_id}",
    response_model=AnalysisDetail,
)
async def read_research_analysis(
    project_id: UUID,
    analysis_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> AnalysisDetail:
    service = ResearchAnalysisService(session, actor=user, project_id=project_id)
    analysis = await service.read_analysis(analysis_id)
    rows, _total = await service.list_analysis_results(analysis_id, limit=100)
    summary = _analysis_summary(analysis)
    return AnalysisDetail(
        **summary.model_dump(),
        results=[_analysis_result(*row) for row in rows],
    )


@router.get(
    "/projects/{project_id}/analyses/{analysis_id}/results",
    response_model=AnalysisResultPage,
)
async def list_research_analysis_results(
    project_id: UUID,
    analysis_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> AnalysisResultPage:
    service = ResearchAnalysisService(session, actor=user, project_id=project_id)
    rows, total = await service.list_analysis_results(analysis_id, limit=limit, offset=offset)
    return AnalysisResultPage(
        items=[_analysis_result(*row) for row in rows],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


def _frozen_list(preview: AnalysisPreview, key: str) -> list[object]:
    value = preview.input_versions.get(key)
    return list(value) if isinstance(value, list) else []


@router.post(
    "/projects/{project_id}/file-revisions/{revision_id}/analyses",
    response_model=ResearchAcceptanceRead,
    status_code=202,
)
async def accept_research_analysis(
    project_id: UUID,
    revision_id: UUID,
    body: AnalysisAcceptanceInput,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchAcceptanceRead:
    """Confirm a fixed research plan and queue its existing analysis Turn."""
    from app.director.business_flows import RESEARCH_IMPORT_V1
    from app.director.fixed_file_flows import confirm_file_flow, confirmed_file_flow_for_request
    from app.director.invocation_models import DirectorInvocation
    from app.director.research_import import ResearchImportService, ResearchRequest
    from app.director.turn_models import DirectorTurn

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    request_key = body.request_key.strip()
    if not request_key:
        raise AppError(
            code="DIRECTOR_REQUEST_KEY_INVALID", message="研究请求键不能为空", status_code=422
        )
    decision_hash = content_hash(
        {
            "revision_id": str(revision_id),
            **body.model_dump(mode="json", exclude={"request_key"}),
        }
    )
    importer = ResearchImportService(session)
    existing = await importer.receipt_for_decision(
        project_id=project_id,
        revision_id=revision_id,
        request_key=request_key,
        decision_hash=decision_hash,
    )
    if existing is not None:
        flow = await confirmed_file_flow_for_request(
            session, project_id=project_id, definition=RESEARCH_IMPORT_V1, request_key=request_key,
        )
        return _acceptance_read(
            project_id, revision_id, existing,
            master_run_id=flow.supervisor_run_id if flow is not None else None,
            flow_instance_id=flow.id if flow is not None else None,
        )
    identity, blocker = await _model_identity(session, project)
    service = ResearchAnalysisService(session, actor=user, project_id=project_id)
    preview = await service.preview(
        revision_id,
        source_extraction_id=body.preview.source_extraction_id,
        expected_file_version=body.preview.expected_file_version,
        category_set=body.preview.category_set,
        target_results=[
            TargetResult(result_id=item.result_id, base_revision_id=item.base_revision_id)
            for item in body.preview.target_results
        ],
        model_identity=identity,
        model_blocker=blocker,
        requested_text_model_id=body.preview.requested_text_model_id,
    )
    if preview.preview_fingerprint != body.preview_fingerprint:
        raise AppError(
            code="RESEARCH_PREVIEW_DRIFT",
            message="The preview input changed; refresh the preview before accepting",
            status_code=409,
        )
    if preview.blockers:
        raise AppError(
            code="RESEARCH_BLOCKED",
            message="The analysis request is blocked",
            status_code=409,
            details={"blockers": preview.blockers},
        )
    outstanding = await session.scalar(
        select(DirectorTurn.id)
        .outerjoin(
            DirectorInvocation,
            (DirectorInvocation.turn_id == DirectorTurn.id)
            & (DirectorInvocation.project_id == project_id)
            & (DirectorInvocation.status == "unknown_submission"),
        )
        .where(
            DirectorTurn.project_id == project_id,
            DirectorTurn.scope_type == "research_analysis",
            DirectorTurn.scope_entity_id == revision_id,
            DirectorTurn.input_versions["preview_fingerprint"].as_string()
            == preview.preview_fingerprint,
            DirectorTurn.status.in_(("queued", "thinking")) | DirectorInvocation.id.is_not(None),
        )
        .limit(1)
    )
    if outstanding is not None:
        raise AppError(
            code="RESEARCH_REQUEST_OUTSTANDING",
            message="已有分析正在处理或提交结果未知，请查看原受理记录。",
            status_code=409,
        )
    categories = [str(value) for value in _frozen_list(preview, "category_set")]
    targets = [
        dict(value) for value in _frozen_list(preview, "target_results") if isinstance(value, dict)
    ]
    acceptance = await importer.accept(
        project=project,
        actor=user,
        request=ResearchRequest(
            file_revision_id=revision_id,
            source_extraction_id=preview.source_extraction_id,
            categories=categories,
            targets=targets,
            model_identity=preview.model_identity or {},
            preview_fingerprint=preview.preview_fingerprint,
            decision_hash=decision_hash,
            request_key=request_key,
        ),
    )
    flow = await confirm_file_flow(
        session,
        project=project,
        actor=user,
        definition=RESEARCH_IMPORT_V1,
        accepted_request_key=request_key,
        goal="分析已确认的项目资料",
        inputs={
            "file_revision_id": str(revision_id),
            "source_extraction_id": str(preview.source_extraction_id),
            "turn_id": str(acceptance.turn_id),
            "preview_fingerprint": preview.preview_fingerprint,
        },
    )
    await session.commit()
    return _acceptance_read(
        project_id, revision_id, acceptance,
        master_run_id=flow.supervisor_run_id, flow_instance_id=flow.id,
    )


def _acceptance_read(
    project_id: UUID, revision_id: UUID, acceptance: ResearchAcceptance,
    *, master_run_id: UUID | None, flow_instance_id: UUID | None,
) -> ResearchAcceptanceRead:
    return ResearchAcceptanceRead(
        master_run_id=master_run_id,
        flow_instance_id=flow_instance_id,
        turn_id=acceptance.turn_id,
        accepted_revision=acceptance.accepted_revision,
        read_url=(
            f"/api/v1/projects/{project_id}/file-revisions/{revision_id}/analyses"
        ),
    )


def _item_read(item: PublicItemSummary) -> PublicItemRead:
    return PublicItemRead(
        id=item.id,
        media_kind=item.media_kind,
        role=item.role,
        mime_type=item.mime_type,
        width=item.width,
        height=item.height,
        duration_ms=item.duration_ms,
        preview_available=item.preview_available,
    )


def _asset_read(value: PublicAssetRead) -> PublicAssetReadModel:
    return PublicAssetReadModel(
        id=value.id,
        kind=value.kind,
        safe_name=value.safe_name,
        safe_description=value.safe_description,
        style_labels=value.style_labels,
        publication_hash=value.publication_hash,
        revision=value.revision,
        status=value.status,
        usable=value.usable,
        reason_codes=value.reason_codes,
        items=[_item_read(item) for item in value.items],
        created_at=value.created_at,
    )


def _link_read(value: ProjectPublicLinkRead) -> PublicLinkReadModel:
    return PublicLinkReadModel(
        id=value.id,
        project_id=value.project_id,
        publication_id=value.publication_id,
        local_label=value.local_label,
        version=value.version,
        detached_at=value.detached_at,
        availability=value.availability,
    )


@router.get("/public-assets", response_model=PublicAssetPage)
async def list_public_assets(
    user: CurrentUser,
    session: SessionDep,
    q: str | None = Query(default=None, max_length=200),
    kind: str | None = Query(default=None, max_length=40),
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PublicAssetPage:
    rows, total = await PublicAssetService(session, actor=user).list(
        query=q, kind=kind, status=status, limit=limit, offset=offset
    )
    return PublicAssetPage(
        items=[_asset_read(row) for row in rows],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.get("/public-assets/{publication_id}", response_model=PublicAssetReadModel)
async def read_public_asset(
    publication_id: UUID, user: CurrentUser, session: SessionDep
) -> PublicAssetReadModel:
    return _asset_read(await PublicAssetService(session, actor=user).read(publication_id))


@router.get("/public-assets/{publication_id}/items", response_model=PublicItemPage)
async def list_public_asset_items(
    publication_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PublicItemPage:
    service = PublicAssetService(session, actor=user)
    value = await service.read(publication_id)
    items = value.items[offset : offset + limit]
    return PublicItemPage(
        items=[_item_read(item) for item in items],
        total=len(value.items),
        next_offset=offset + limit if offset + limit < len(value.items) else None,
    )


@router.patch("/public-assets/{publication_id}", response_model=PublicAssetReadModel)
async def patch_public_asset(
    publication_id: UUID,
    body: PublicAssetPatch,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> PublicAssetReadModel:
    value = await PublicAssetService(session, actor=user).set_withdrawn(
        publication_id, expected_revision=body.expected_revision, withdrawn=body.withdrawn
    )
    await session.commit()
    return _asset_read(value)


@router.get("/projects/{project_id}/public-asset-links", response_model=PublicLinkPage)
async def list_public_links(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    active: bool = True,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> PublicLinkPage:
    rows, total = await ProjectPublicAssetLinkService(
        session, actor=user, project_id=project_id
    ).list(active=active, limit=limit, offset=offset)
    return PublicLinkPage(
        items=[_link_read(row) for row in rows],
        total=total,
        next_offset=offset + limit if offset + limit < total else None,
    )


@router.post(
    "/projects/{project_id}/public-asset-links",
    response_model=PublicLinkReadModel,
    status_code=201,
)
async def create_public_link(
    project_id: UUID,
    body: PublicLinkCreate,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> PublicLinkReadModel:
    link, created = await ProjectPublicAssetLinkService(
        session, actor=user, project_id=project_id
    ).create(
        publication_id=body.publication_id,
        local_label=body.local_label,
        request_key=body.request_key,
    )
    await session.commit()
    if not created:
        response.status_code = 200
    return _link_read(link)


@router.patch(
    "/projects/{project_id}/public-asset-links/{link_id}",
    response_model=PublicLinkReadModel,
)
async def patch_public_link(
    project_id: UUID,
    link_id: UUID,
    body: PublicLinkPatch,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> PublicLinkReadModel:
    value = await ProjectPublicAssetLinkService(session, actor=user, project_id=project_id).patch(
        link_id,
        expected_version=body.expected_version,
        local_label=body.local_label,
        attached=body.attached,
    )
    await session.commit()
    return _link_read(value)


async def _content_response(request: Request, content: PublicContent) -> Response:
    from app.api.content_streaming import content_response

    return await content_response(
        request,
        object_key=content.object_key,
        mime_type=content.mime_type,
        byte_size=content.byte_size,
    )


def _content_headers(content: PublicContent) -> dict[str, str]:
    return {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Content-Length": str(content.byte_size),
        "Content-Type": content.mime_type,
    }


@router.get("/public-assets/{publication_id}/items/{item_id}/content")
async def read_public_content(
    publication_id: UUID,
    item_id: UUID,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    content = await PublicAssetService(session, actor=user).read_content(publication_id, item_id)
    return await _content_response(request, content)


@router.head("/public-assets/{publication_id}/items/{item_id}/content")
async def head_public_content(
    publication_id: UUID,
    item_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    content = await PublicAssetService(session, actor=user).read_content(publication_id, item_id)
    return Response(status_code=200, headers=_content_headers(content))


@router.get("/projects/{project_id}/public-asset-links/{link_id}/items/{item_id}/content")
async def read_project_public_content(
    project_id: UUID,
    link_id: UUID,
    item_id: UUID,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    content = await ProjectPublicAssetLinkService(
        session, actor=user, project_id=project_id
    ).read_content(link_id, item_id)
    return await _content_response(request, content)


@router.head("/projects/{project_id}/public-asset-links/{link_id}/items/{item_id}/content")
async def head_project_public_content(
    project_id: UUID,
    link_id: UUID,
    item_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    content = await ProjectPublicAssetLinkService(
        session, actor=user, project_id=project_id
    ).read_content(link_id, item_id)
    headers = _content_headers(content)
    headers["ETag"] = f'"{content.content_hash}"'
    return Response(status_code=200, headers=headers)


async def _scope(
    project_id: UUID, user: User, session: SessionDep,
) -> tuple[Project, SourceUseService]:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return project, SourceUseService(session, actor=user, project=project)


async def _artifact(session: SessionDep, project: Project, artifact_id: UUID) -> Artifact:
    artifact = await session.get(Artifact, artifact_id)
    if artifact is None or artifact.project_id != project.id:
        raise NotFoundError("artifact not found")
    return artifact


async def _read_source_use(
    session: SessionDep, service: SourceUseService, *,
    file_revision_id: UUID | None = None, artifact_id: UUID | None = None,
) -> SourceUseRead:
    subject = await service.find_subject(
        file_revision_id=file_revision_id, artifact_id=artifact_id,
    )
    if subject is None:
        return SourceUseRead(
            subject_id=None, version=0, current_revision_id=None, state="unreviewed",
            allowed_uses=[], statement="", evidence_note="",
        )
    revision = await service.current(subject.id)
    if revision is None:
        return SourceUseRead(
            subject_id=subject.id, version=subject.version, current_revision_id=None,
            state="unreviewed", allowed_uses=[], statement="", evidence_note="",
        )
    return SourceUseRead(
        subject_id=subject.id,
        version=subject.version,
        current_revision_id=revision.id,
        state=cast(SourceUseState, revision.state),
        allowed_uses=[str(value) for value in revision.allowed_uses],
        statement=revision.statement,
        evidence_note=revision.evidence_note,
    )


async def _write(
    session: SessionDep, service: SourceUseService, body: SourceUseWrite, *,
    file_revision_id: UUID | None = None, artifact_id: UUID | None = None,
) -> SourceUseReceipt:
    if body.state == "declared" and (not body.statement.strip() or not body.allowed_uses):
        raise ValidationAppError(
            "声明用途必须写明声明且至少选择一个用途",
            details={"code": "SOURCE_USE_DECLARATION_INCOMPLETE"},
        )
    if body.state == "revoked" and body.allowed_uses:
        raise ValidationAppError(
            "撤回声明不能携带用途",
            details={"code": "SOURCE_USE_REVOKED_WITH_USES"},
        )
    revision = await service.declare(
        file_revision_id=file_revision_id,
        artifact_id=artifact_id,
        allowed_uses=list(body.allowed_uses),
        statement=body.statement,
        evidence_note=body.evidence_note,
        request_key=body.request_key,
        state=body.state,
        expected_version=body.expected_version,
    )
    await session.commit()
    return SourceUseReceipt(
        subject_id=revision.subject_id,
        revision_id=revision.id,
        result_version=revision.result_version,
        state=cast(SourceUseState, revision.state),
        content_hash=revision.content_hash,
    )


@router.get(
    "/projects/{project_id}/file-revisions/{revision_id}/source-use",
    response_model=SourceUseRead,
)
async def read_file_source_use(
    project_id: UUID, revision_id: UUID, user: CurrentUser, session: SessionDep,
) -> SourceUseRead:
    _project, service = await _scope(project_id, user, session)
    return await _read_source_use(session, service, file_revision_id=revision_id)


@router.put(
    "/projects/{project_id}/file-revisions/{revision_id}/source-use",
    response_model=SourceUseReceipt,
)
async def write_file_source_use(
    project_id: UUID, revision_id: UUID, body: SourceUseWrite,
    user: CurrentUser, session: SessionDep, _csrf: CsrfDep,
) -> SourceUseReceipt:
    _project, service = await _scope(project_id, user, session)
    return await _write(session, service, body, file_revision_id=revision_id)


@router.get(
    "/projects/{project_id}/artifacts/{artifact_id}/source-use",
    response_model=SourceUseRead,
)
async def read_artifact_source_use(
    project_id: UUID, artifact_id: UUID, user: CurrentUser, session: SessionDep,
) -> SourceUseRead:
    project, service = await _scope(project_id, user, session)
    await _artifact(session, project, artifact_id)
    return await _read_source_use(session, service, artifact_id=artifact_id)


@router.put(
    "/projects/{project_id}/artifacts/{artifact_id}/source-use",
    response_model=SourceUseReceipt,
)
async def write_artifact_source_use(
    project_id: UUID, artifact_id: UUID, body: SourceUseWrite,
    user: CurrentUser, session: SessionDep, _csrf: CsrfDep,
) -> SourceUseReceipt:
    project, service = await _scope(project_id, user, session)
    await _artifact(session, project, artifact_id)
    return await _write(session, service, body, artifact_id=artifact_id)


@router.get(
    "/projects/{project_id}/source-use-subjects/{subject_id}/impact",
    response_model=SourceUseImpact,
)
async def read_source_use_impact(
    project_id: UUID,
    subject_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = 50,
    cursor: str | None = None,
) -> SourceUseImpact:
    _project, service = await _scope(project_id, user, session)
    uses, next_cursor = await service.impact(
        subject_id=subject_id, limit=limit, cursor=cursor,
    )
    items: list[ImpactItem] = []
    for use in uses:
        artifact = await session.get(Artifact, use.artifact_id)
        if artifact is None:
            status = "missing"
        elif artifact.deleted_at is not None:
            status = "like_deleted"
        else:
            status = str(artifact.storage_state)
        items.append(
            ImpactItem(
                kind="artifact",
                id=str(use.artifact_id),
                usage=use.input_role,
                status=status,
            )
        )
    return SourceUseImpact(
        items=items,
        next_cursor=next_cursor,
        other_project_uses_count=await service.other_project_uses_count(subject_id),
    )


async def _policy(
    project_id: UUID, user: User, session: SessionDep,
) -> tuple[Project, ProjectDataPolicy]:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return project, ProjectDataPolicy(session, actor=user, project=project)


@router.get("/projects/{project_id}/egress-policy", response_model=EgressPolicyRead)
async def read_egress_policy(
    project_id: UUID, user: CurrentUser, session: SessionDep,
) -> EgressPolicyRead:
    _project, policy = await _policy(project_id, user, session)
    return EgressPolicyRead.model_validate(await policy.read())


@router.put("/projects/{project_id}/egress-policy", response_model=EgressPolicyRead)
async def put_egress_policy(
    project_id: UUID,
    body: EgressPolicyPut,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> EgressPolicyRead:
    project, policy = await _policy(project_id, user, session)
    revision = await policy.put(
        expected_revision=body.expected_revision,
        mode=body.mode,
        allowed_destination_revision_ids=body.allowed_destination_revision_ids,
        allowed_purposes=body.allowed_purposes,
    )
    await append_production_notice(
        session,
        project_id=project.id,
        actor_id=user.id,
        notice=ProjectEgressPolicyChanged(
            project_id=project.id,
            policy_revision=revision.revision,
        ),
    )
    await session.commit()
    return EgressPolicyRead.model_validate(await policy.read())


@router.get("/library/items", response_model=LibraryItemPage)
async def list_library_items(
    scope: LibraryScope,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    project_id: UUID | None = None,
    category: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> LibraryItemPage:
    library = LibraryService(session, actor=user, workspace_id=workspace.id, project_id=project_id)
    rows, total = await library.list_items(
        scope=scope, category=category, limit=limit, offset=offset
    )
    return LibraryItemPage(
        items=rows, total=total, next_offset=offset + limit if offset + limit < total else None
    )


@router.get("/library/search", response_model=list[SearchHit])
async def search_library(
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    q: str = Query(min_length=1, max_length=200),
    scope: LibraryScope | None = None,
    project_id: UUID | None = None,
    category: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=12, ge=1, le=50),
) -> list[SearchHit]:
    search = SourceRetrieval(
        session,
        actor_id=user.id,
        workspace_id=workspace.id,
        project_id=project_id,
        embedding=configured_embedding(get_settings()),
    )
    return await search.search(q, scope=scope, category=category, audience="library", limit=limit)


@router.get(
    "/library/items/{source_id}/revisions/{revision_id}/chunks", response_model=LibraryChunkPage
)
async def list_library_chunks(
    source_id: UUID,
    revision_id: UUID,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    project_id: UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> LibraryChunkPage:
    search = SourceRetrieval(
        session, actor_id=user.id, workspace_id=workspace.id, project_id=project_id
    )
    rows, total = await search.list_chunks(
        source_id, revision_id, audience="library", limit=limit, offset=offset
    )
    return LibraryChunkPage(
        items=rows, total=total, next_offset=offset + limit if offset + limit < total else None
    )


@router.get("/library/chunks/{chunk_id}", response_model=SearchHit)
async def read_library_chunk(
    chunk_id: UUID,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    project_id: UUID | None = None,
    expected_hash: str | None = Query(default=None, pattern="^[a-f0-9]{64}$"),
) -> SearchHit:
    search = SourceRetrieval(
        session, actor_id=user.id, workspace_id=workspace.id, project_id=project_id
    )
    return await search.read_chunk(chunk_id, audience="library", expected_hash=expected_hash)


@router.post(
    "/library/originals",
    response_model=LibraryItem,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"},
                }
            },
        }
    },
)
async def upload_library_original(
    request: Request,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    _: CsrfDep,
    filename: str = Query(min_length=1, max_length=260),
    request_key: str = Query(min_length=1, max_length=160),
    title: str | None = Query(default=None, min_length=1, max_length=240),
    tags: Annotated[list[str] | None, Query(max_length=20)] = None,
    permission: LibraryPermission = "ai_reference",
) -> LibraryItem:
    library = LibraryService(session, actor=user, workspace_id=workspace.id)
    item = await library.upload_knowledge(
        filename=filename,
        data=request.stream(),
        request_key=request_key,
        title=title,
        tags=tags,
        permission=permission,
    )
    await session.commit()
    return item


@router.get("/library/originals/{revision_id}")
async def read_library_original(
    revision_id: UUID,
    request: Request,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> Response:
    from app.api.content_streaming import content_response

    library = LibraryService(session, actor=user, workspace_id=workspace.id)
    original = await library.knowledge_original(revision_id)
    inline = original.mime_type in _INLINE_MEDIA
    response = await content_response(
        request,
        object_key=original.object_key,
        mime_type=original.mime_type if inline else "application/octet-stream",
        byte_size=original.byte_size,
    )
    disposition = "inline" if inline else "attachment"
    response.headers["Content-Disposition"] = (
        f"{disposition}; filename*=UTF-8''{quote(original.filename, safe='')}"
    )
    return response


@router.put("/library/items/{kind}/{source_id}/permission", response_model=LibraryPermissionRead)
async def update_library_permission(
    kind: LibraryKind,
    source_id: UUID,
    body: LibraryPermissionChange,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    project_id: UUID | None = None,
) -> LibraryPermissionRead:
    if project_id is not None:
        await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    elif kind in ("project_file", "research"):
        raise NotFoundError("project not found")
    state = await SourcePermissions(session, actor=user).put_state(
        kind,
        source_id,
        allow_ai=body.permission == "ai_reference",
        expected_permission_revision=body.expected_permission_revision,
    )
    await session.commit()
    return LibraryPermissionRead(
        permission="ai_reference" if state.allow_ai else "internal_only",
        permission_revision=state.permission_revision,
    )


@router.get("/projects/{project_id}/library/cloud-access", response_model=ProjectCloudAccess)
async def read_library_cloud_access(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProjectCloudAccess:
    _, policy = await _policy(project_id, user, session)
    state = await policy.get_cloud_state()
    return ProjectCloudAccess(
        allow_external_cloud=state.allow_external_cloud,
        permission_revision=state.permission_revision,
    )


@router.put("/projects/{project_id}/library/cloud-access", response_model=ProjectCloudAccess)
async def change_library_cloud_access(
    project_id: UUID,
    body: ProjectCloudAccessChange,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProjectCloudAccess:
    _project, policy = await _policy(project_id, user, session)
    state = await policy.set_cloud_state(
        allow_external_cloud=body.allow_external_cloud,
        expected_permission_revision=body.expected_permission_revision,
    )
    await session.commit()
    return ProjectCloudAccess(
        allow_external_cloud=state.allow_external_cloud,
        permission_revision=state.permission_revision,
    )
