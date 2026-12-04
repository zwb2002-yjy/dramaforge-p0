"""Project-scoped HTTP lifecycle for the Phase 9 EditingAdapter.

The editing session is a user-owned projection over formal production facts.
The API exposes only the existing adapter; it never edits Shot/Asset/Graph
truth and never renders media or calls a Provider.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from sqlalchemy import select

from app.access.models import User
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.public_metadata import (
    public_render_metadata,
    public_source_metadata,
    public_timeline_metadata,
)
from app.assets.private_edit_media import EditAssetSourcePage, list_private_edit_media
from app.delivery.models import Export
from app.director.editing_repair import (
    EditingRepairRoutingRead,
    EditingRepairRoutingRequest,
    EditingRepairRoutingService,
)
from app.director.editing_suggestion import (
    EditingDirectorSuggestionCandidate,
    EditingDirectorSuggestionRequest,
    EditingDirectorSuggestionService,
)
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.text_transport import DirectorInvocationEvidence
from app.director.turn_service import DirectorTurnService
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_builder import build_edit_session_for_project
from app.production.application.events import append_delivery_facts_changed
from app.production.edit_session_render import create_edit_session_render
from app.production.episode_delivery import EpisodeDeliveryItem, EpisodeDeliveryService
from app.production.final_film import TimelinePreviewRead, preview_timeline
from app.production.series_delivery import SeriesDeliverySummary, series_delivery_summary
from app.production.session_exports import SessionExports
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.workers.render_context import resolve_manual_render_context

router = APIRouter(tags=["editing"], dependencies=[Depends(require_selected_workspace)])

_DEFAULT_SESSION_NAME = "Long-form Edit"


@router.get("/projects/{project_id}/editing/asset-sources", response_model=EditAssetSourcePage)
async def get_edit_asset_sources(
    project_id: UUID, user: CurrentUser, session: SessionDep,
    slot: Literal["visual", "audio"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    cursor: UUID | None = None,
) -> EditAssetSourcePage:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await list_private_edit_media(session, project_id, slot=slot, limit=limit, cursor=cursor)


class EditSessionSummaryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    name: str
    status: str
    version: int
    clip_count: int
    created_at: datetime
    updated_at: datetime


class EditSessionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default=_DEFAULT_SESSION_NAME, min_length=1, max_length=200)
    episode_id: UUID | None = None


class EditTimelinePayload(BaseModel):
    """The adapter's editable timeline body, restricted to JSON-safe values."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1, le=2)
    clips: list[dict[str, JsonValue]] = Field(default_factory=list)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class EditTimelineUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeline: EditTimelinePayload
    expected_session_version: int = Field(ge=1)

    @model_validator(mode="after")
    def reject_production_lineage(self) -> EditTimelineUpdateRequest:
        _reject_production_lineage(self.timeline.model_dump(mode="json"))
        return self


class EditSessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    project_id: UUID
    episode_id: UUID | None = None
    name: str
    status: str
    version: int
    timeline: dict[str, JsonValue]
    production_lineage: dict[str, JsonValue]
    source_evidence_redacted: bool = False
    created_at: datetime
    updated_at: datetime


class EditExportRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: UUID
    format: str
    clip_count: int
    duration_seconds: float
    clips: list[dict[str, JsonValue]]
    production_lineage: dict[str, JsonValue]
    source_evidence_redacted: bool = False


class EditingDirectorSuggestionRead(BaseModel):
    """One persisted Director suggestion and its exact proposal item identity."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    item_id: UUID
    suggestion: EditingDirectorSuggestionCandidate
    director_evidence: DirectorInvocationEvidence | None = None


def _normalize_key(key: object) -> str:
    value = str(key).strip().replace("-", "_")
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return re.sub(r"_+", "_", value).lower()


def _reject_production_lineage(value: object, *, path: str = "timeline") -> None:
    """Keep production lineage immutable, including when nested in a clip."""

    if isinstance(value, dict):
        for key, nested in value.items():
            if _normalize_key(key) == "production_lineage":
                raise ValidationAppError(
                    "production_lineage is read-only and cannot be submitted",
                    details={"code": "EDIT_TIMELINE_LINEAGE_READ_ONLY", "path": path},
                )
            _reject_production_lineage(nested, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_production_lineage(nested, path=f"{path}[{index}]")


def _edit_session_read(row: EditSession) -> EditSessionRead:
    timeline = public_timeline_metadata(row.timeline)
    lineage = public_source_metadata(
        row.production_lineage, paths=(("clips", "*"), ("shots", "*")),
    )
    return EditSessionRead(
        id=row.id,
        project_id=row.project_id,
        episode_id=row.episode_id,
        name=row.name,
        status=row.status,
        version=row.version,
        timeline=cast(dict[str, JsonValue], timeline.values),
        production_lineage=cast(dict[str, JsonValue], lineage.values),
        source_evidence_redacted=timeline.source_evidence_redacted
        or lineage.source_evidence_redacted,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _owned_session(
    *,
    project_id: UUID,
    session_id: UUID,
    user: User,
    session: SessionDep,
) -> EditSession:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await EditingAdapter(session).load_timeline(
        project_id=project_id,
        session_id=session_id,
    )


@router.get(
    "/projects/{project_id}/edit-sessions",
    response_model=list[EditSessionSummaryRead],
)
async def list_edit_sessions(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[EditSessionSummaryRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = await EditingAdapter(session).list_sessions(project_id=project_id)
    return [
        EditSessionSummaryRead(
            id=row.id,
            project_id=row.project_id,
            name=row.name,
            status=row.status,
            version=row.version,
            clip_count=(
                len(clips) if isinstance(clips := (row.timeline or {}).get("clips"), list) else 0
            ),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


@router.post(
    "/projects/{project_id}/edit-sessions",
    response_model=EditSessionRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_edit_session(
    project_id: UUID,
    body: EditSessionCreateRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> EditSessionRead:
    """Build one edit timeline from the project's current formal production."""

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    built = await build_edit_session_for_project(
        session,
        project_id=project_id,
        user_id=user.id,
        name=body.name,
        episode_id=body.episode_id,
    )
    # Load the just-flushed row before commit while the project RLS context is
    # active.  ``set_config(..., true)`` is transaction-local on PostgreSQL;
    # querying after commit would otherwise lose the project scope.
    row = await EditingAdapter(session).load_timeline(
        project_id=project_id,
        session_id=UUID(str(built["session_id"])),
    )
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return _edit_session_read(row)


@router.get(
    "/projects/{project_id}/edit-sessions/{session_id}",
    response_model=EditSessionRead,
)
async def get_edit_session(
    project_id: UUID,
    session_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> EditSessionRead:
    row = await _owned_session(
        project_id=project_id,
        session_id=session_id,
        user=user,
        session=session,
    )
    return _edit_session_read(row)


@router.post(
    "/projects/{project_id}/edit-sessions/{session_id}/preview-plan",
    response_model=TimelinePreviewRead,
)
async def get_timeline_preview_plan(
    project_id: UUID,
    session_id: UUID,
    body: EditTimelineUpdateRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> TimelinePreviewRead:
    await _owned_session(project_id=project_id, session_id=session_id, user=user, session=session)
    return await preview_timeline(
        session,
        project_id=project_id,
        edit_session_id=session_id,
        expected_timeline_version=body.expected_session_version,
        draft_timeline=body.timeline.model_dump(mode="json"),
    )


@router.patch(
    "/projects/{project_id}/edit-sessions/{session_id}/timeline",
    response_model=EditSessionRead,
)
async def save_edit_timeline(
    project_id: UUID,
    session_id: UUID,
    body: EditTimelineUpdateRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> EditSessionRead:
    row = await _owned_session(
        project_id=project_id,
        session_id=session_id,
        user=user,
        session=session,
    )
    saved = await EditingAdapter(session).save_timeline(
        project_id=project_id,
        session_id=row.id,
        timeline=dict(body.timeline.model_dump(mode="json")),
        expected_session_version=body.expected_session_version,
    )
    await DirectorTurnService(session).mark_scope_stale(
        project_id=project_id,
        scope_type="edit_session",
        scope_entity_id=saved.id,
        reason=f"User saved EditSession version {saved.version}.",
    )
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return _edit_session_read(saved)


class EditSessionScopeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID | None = None
    expected_session_version: int = Field(ge=1)


@router.patch(
    "/projects/{project_id}/edit-sessions/{session_id}/episode",
    response_model=EditSessionRead,
)
async def switch_edit_session_episode(
    project_id: UUID,
    session_id: UUID,
    body: EditSessionScopeUpdateRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> EditSessionRead:
    """Move the episode scope; clips from another episode reject the switch."""
    row = await _owned_session(
        project_id=project_id,
        session_id=session_id,
        user=user,
        session=session,
    )
    updated = await EditingAdapter(session).switch_episode(
        project_id=project_id,
        session_id=row.id,
        episode_id=body.episode_id,
        expected_session_version=body.expected_session_version,
    )
    if updated.version != body.expected_session_version:
        await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return _edit_session_read(updated)


class ExportReceiptRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    episode_id: UUID | None = None
    edit_session_id: UUID | None = None
    format: str
    status: str
    timeline_version: int | None = None
    timeline_hash: str | None = None
    manifest: dict[str, JsonValue] = Field(default_factory=dict)
    source_evidence_redacted: bool = False
    result_artifact_id: UUID | None = None
    created_at: datetime


class EditSessionExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str = Field(default="timeline_json", min_length=1, max_length=40)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


def _export_read(row: Export) -> ExportReceiptRead:
    manifest = public_render_metadata(row.manifest)
    return ExportReceiptRead(
        id=row.id,
        project_id=row.project_id,
        episode_id=row.episode_id,
        edit_session_id=row.edit_session_id,
        format=row.format,
        status=row.status,
        timeline_version=row.timeline_version,
        timeline_hash=row.timeline_hash,
        manifest=cast(dict[str, JsonValue], manifest.values),
        source_evidence_redacted=manifest.source_evidence_redacted,
        result_artifact_id=row.result_artifact_id,
        created_at=row.created_at,
    )


@router.post(
    "/projects/{project_id}/edit-sessions/{session_id}/exports",
    response_model=ExportReceiptRead,
)
async def create_edit_session_export(
    project_id: UUID,
    session_id: UUID,
    body: EditSessionExportRequest,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> ExportReceiptRead:
    """Freeze the session's current version into a durable export receipt."""
    row = await _owned_session(
        project_id=project_id,
        session_id=session_id,
        user=user,
        session=session,
    )
    export, created = await SessionExports(session).create_session_export(
        project_id=project_id,
        session_id=row.id,
        requested_by=user.id,
        format=body.format,
        idempotency_key=body.idempotency_key,
    )
    await session.commit()
    response.status_code = 201 if created else 200
    return _export_read(export)


class ExportRenderRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    export_id: UUID
    node_run_id: UUID
    status: str
    attempt_no: int


@router.post(
    "/projects/{project_id}/exports/{export_id}/render",
    response_model=ExportRenderRead,
)
async def create_export_render(
    project_id: UUID,
    export_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ExportRenderRead:
    """Queue the render of the export's frozen timeline version."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    export = await SessionExports(session).get(project_id=project_id, export_id=export_id)
    if export.edit_session_id is None:
        raise ValidationAppError(
            "this export is not bound to an edit session",
            details={"code": "RENDER_SESSION_MISSING", "export_id": str(export.id)},
        )
    run = await create_edit_session_render(
        session,
        project_id=project_id,
        session_id=export.edit_session_id,
        export_id=export.id,
        actor_id=user.id,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    return ExportRenderRead(
        export_id=export.id,
        node_run_id=run.id,
        status=run.status,
        attempt_no=run.attempt_no,
    )


@router.get("/projects/{project_id}/exports/{export_id}/content")
async def download_export_content(
    project_id: UUID,
    export_id: UUID,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    """Serve the rendered artifact an export delivers; refuse unfinished ones."""
    from app.api.content_streaming import content_response

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    export, artifact = await SessionExports(session).delivery_artifact(
        project_id=project_id, export_id=export_id
    )
    suffix = (
        "srt"
        if artifact.mime_type == "application/x-subrip"
        else artifact.mime_type.rsplit("/", 1)[-1] or "bin"
    )
    scope = export.episode_id or "project"
    filename = f"episode-{scope}-{export.id}.{suffix}"
    return await content_response(
        request,
        object_key=artifact.object_key,
        mime_type=artifact.mime_type,
        byte_size=artifact.byte_size,
        extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class EpisodeDeliveryItemRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    episode_number: int
    session_id: UUID | None = None
    session_version: int | None = None
    export_id: UUID | None = None
    node_run_id: UUID | None = None
    status: str
    blockers: list[str] = Field(default_factory=list)


class EpisodeDeliveryRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    items: list[EpisodeDeliveryItemRead] = Field(default_factory=list)
    summary: SeriesDeliverySummary | None = None


def _delivery_read(project_id: UUID, items: list[EpisodeDeliveryItem]) -> EpisodeDeliveryRead:
    return EpisodeDeliveryRead(
        project_id=project_id,
        items=[EpisodeDeliveryItemRead.model_validate(item.as_dict()) for item in items],
    )


@router.get(
    "/projects/{project_id}/deliveries/episodes",
    response_model=EpisodeDeliveryRead,
)
async def plan_episode_deliveries(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> EpisodeDeliveryRead:
    """Report per-episode deliverability; writes nothing."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = EpisodeDeliveryService(session)
    if project.work_type == "serial_comic":
        summary = await series_delivery_summary(session, project)
        items = [
            EpisodeDeliveryItem(
                episode_id=p.episode_id,
                episode_number=p.episode_number,
                session_id=p.edit_session_id,
                session_version=p.timeline_version,
                export_id=p.export_id,
                node_run_id=p.render_node_run_id,
                status="completed"
                if p.export_id and not p.blockers
                else "planned"
                if p.edit_session_id
                else "blocked",
                blockers=() if p.edit_session_id else ("DELIVERY_SESSION_MISSING",),
            )
            for p in summary.episodes
        ]
        result = _delivery_read(
            project_id, await service.with_render_progress(items, project_id=project_id)
        )
        result.summary = summary
        return result
    return _delivery_read(project_id, await service.plan(project_id=project_id))


@router.post(
    "/projects/{project_id}/deliveries/episodes",
    response_model=EpisodeDeliveryRead,
)
async def start_episode_deliveries(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    format: str = "mp4",
) -> EpisodeDeliveryRead:
    """Freeze an export and a render run for every ready episode."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    items = await EpisodeDeliveryService(session).start(
        project=project, actor_id=user.id, format=format,
        resolve_context=resolve_manual_render_context,
    )
    await session.commit()
    return _delivery_read(project_id, items)


@router.post(
    "/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
    response_model=EditingDirectorSuggestionRead,
)
async def create_editing_director_suggestion(
    project_id: UUID,
    session_id: UUID,
    body: EditingDirectorSuggestionRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> EditingDirectorSuggestionRead:
    """Generate one audited proposal-only suggestion for an EditSession.

    Route identifiers are the only target identity accepted here.  The service
    performs ownership, project/session scoping, both stale gates and strict
    candidate validation, then persists without applying the command or
    dispatching any provider/execution work.
    """

    result = await EditingDirectorSuggestionService(session).suggest(
        project_id=project_id,
        session_id=session_id,
        actor=user,
        request=body,
    )
    return EditingDirectorSuggestionRead(
        proposal_id=result.proposal_id,
        item_id=result.item_id,
        suggestion=result.candidate,
        director_evidence=result.director_evidence,
    )


class EditingSuggestionRejectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_session_version: int = Field(ge=1)


class EditingSuggestionRejectRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    status: str
    rejected_item_ids: list[UUID]


@router.post(
    "/projects/{project_id}/edit-sessions/{session_id}/director-suggestions/{proposal_id}/reject",
    response_model=EditingSuggestionRejectRead,
)
async def reject_editing_suggestion(
    project_id: UUID,
    session_id: UUID,
    proposal_id: UUID,
    body: EditingSuggestionRejectBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> EditingSuggestionRejectRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = await session.scalar(
        select(DirectorProposal)
        .where(
            DirectorProposal.id == proposal_id,
            DirectorProposal.project_id == project_id,
            DirectorProposal.scope_type == "edit_session",
            DirectorProposal.scope_entity_id == session_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    edit = await session.scalar(
        select(EditSession)
        .where(EditSession.id == session_id, EditSession.project_id == project_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if edit is None or proposal is None:
        raise NotFoundError("Editing suggestion not found in this session")
    items = list(
        (
            await session.execute(
                select(DirectorProposalItem)
                .where(
                    DirectorProposalItem.proposal_id == proposal.id,
                    DirectorProposalItem.project_id == project_id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not items or any(
        item.command != "edit_session.apply_timeline_plan"
        or str((item.payload or {}).get("edit_session_id")) != str(session_id)
        for item in items
    ):
        raise ValidationAppError("Editing suggestion contains an invalid command scope")
    if not all(item.status == "rejected" for item in items):
        if edit.version != body.expected_session_version or any(
            item.expected_target_version != body.expected_session_version for item in items
        ):
            raise ConflictError(
                "Editing suggestion is stale", details={"code": "EDITING_SUGGESTION_STALE"}
            )
        if any(item.status != "pending" for item in items):
            raise ConflictError("Editing suggestion already has another decision")
        await ProposalService(session, actor=user).partial_apply(
            project=project,
            proposal_id=proposal.id,
            apply_input=PartialApplyInput(
                decisions=[ProposalDecision(item_id=item.id, decision="rejected") for item in items]
            ),
        )
    result = EditingSuggestionRejectRead(
        proposal_id=proposal.id, status="rejected", rejected_item_ids=[item.id for item in items]
    )
    await session.commit()
    return result


@router.post(
    "/projects/{project_id}/edit-sessions/{session_id}/director-repair-routing",
    response_model=EditingRepairRoutingRead,
)
async def route_editing_director_repair(
    project_id: UUID,
    session_id: UUID,
    body: EditingRepairRoutingRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> EditingRepairRoutingRead:
    """Ask the Director whether the issue needs a production Repair Proposal.

    can_fix_in_timeline=True returns no proposal: the caller should use the
    normal editing suggestion path.  can_fix_in_timeline=False persists one
    pending Repair Proposal and never dispatches/executes Repair.
    """

    return await EditingRepairRoutingService(session).route(
        project_id=project_id,
        session_id=session_id,
        actor=user,
        request=body,
    )


@router.get(
    "/projects/{project_id}/edit-sessions/{session_id}/export",
    response_model=EditExportRead,
)
async def export_edit_session(
    project_id: UUID,
    session_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> EditExportRead:
    # Public media in the read-only manifest still requires current export permission.
    await _owned_session(
        project_id=project_id,
        session_id=session_id,
        user=user,
        session=session,
    )
    manifest: dict[str, Any] = await EditingAdapter(session).export(
        project_id=project_id,
        session_id=session_id,
    )
    projected = public_timeline_metadata(manifest)
    return EditExportRead.model_validate({
        **projected.values, "source_evidence_redacted": projected.source_evidence_redacted,
    })


__all__ = [
    "EditExportRead",
    "EditSessionCreateRequest",
    "EditSessionRead",
    "EditTimelinePayload",
    "EditTimelineUpdateRequest",
    "EditingDirectorSuggestionRead",
    "EditingRepairRoutingRead",
    "EditingRepairRoutingRequest",
    "router",
]
