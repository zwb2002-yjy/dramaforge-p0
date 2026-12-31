"""Review editing API."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import JsonValue
from sqlalchemy import select

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.public_metadata import (
    public_provider_request,
    public_render_metadata,
    public_source_metadata,
    public_timeline_metadata,
)
from app.api.schemas.review_editing import (
    AnnotationCreateBody,
    AnnotationDecisionBody,
    AnnotationRead,
    EditExportRead,
    EditingDirectorSuggestionRead,
    EditingSuggestionRejectBody,
    EditingSuggestionRejectRead,
    EditSessionCreateRequest,
    EditSessionExportRequest,
    EditSessionRead,
    EditSessionScopeUpdateRequest,
    EditSessionSummaryRead,
    EditTimelineUpdateRequest,
    EpisodeDeliveryItemRead,
    EpisodeDeliveryRead,
    ExportReceiptRead,
    ExportRenderRead,
    FinalFilmApproveBody,
    FinalFilmPrepareBody,
    FinalFilmPreviewBody,
    FinalFilmRenderBody,
    OpenCutClip,
    OpenCutManifest,
    OpenCutShot,
    OpenCutTimeline,
    OpenCutTrace,
    OpenCutTrack,
    ReviewDecisionBody,
    ReviewDecisionRead,
    ReviewEvidenceRead,
    ReviewEvidenceRequestBody,
    ReviewEvidenceRequestRead,
    ReviewFrameEvidenceRead,
    ReviewSummaryRead,
)
from app.assets.models import Episode, Scene, Shot
from app.assets.private_edit_media import EditAssetSourcePage, list_private_edit_media
from app.delivery.models import Export, HumanReviewDecision, ReviewAnnotation
from app.director.editing_repair import (
    EditingRepairRoutingRead,
    EditingRepairRoutingRequest,
    EditingRepairRoutingService,
)
from app.director.editing_suggestion import (
    EditingDirectorSuggestionRequest,
    EditingDirectorSuggestionService,
)
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.turn_service import DirectorTurnService
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_builder import build_edit_session_for_project
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.application.events import append_delivery_facts_changed
from app.production.edit_session_render import create_edit_session_render
from app.production.episode_delivery import EpisodeDeliveryItem, EpisodeDeliveryService
from app.production.final_film import (
    FinalFilmJobRead,
    FinalFilmPreparePreviewRead,
    FinalFilmPrepareRead,
    TimelinePreviewRead,
    approve_preparation,
    get_final_film_status,
    list_final_film_jobs,
    prepare_formal_tail,
    preview_formal_tail,
    preview_timeline,
    queue_final_film_render,
)
from app.production.planned_selection import notify_film_candidate_changed
from app.production.review_gate import evaluate_artifact_admission, record_human_decision
from app.production.series_delivery import series_delivery_summary
from app.production.session_exports import SessionExports
from app.production.timeline_voice_fit import preview_timeline_voice_fit
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.execution_branch import experiment_id as run_experiment_id
from app.workers.render_context import resolve_manual_render_context

router = APIRouter(tags=["review-editing"], dependencies=[Depends(require_selected_workspace)])


def _read(row: ReviewAnnotation) -> AnnotationRead:
    return AnnotationRead(
        id=row.id,
        shot_id=row.shot_id,
        artifact_id=row.artifact_id,
        target_kind=row.target_kind,
        time_start=row.time_start,
        time_end=row.time_end,
        x=row.x,
        y=row.y,
        width=row.width,
        height=row.height,
        note=row.note,
        severity=row.severity,
        status=row.status,
        created_by=row.created_by,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/annotations",
    response_model=list[AnnotationRead],
)
async def list_annotations(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AnnotationRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        (
            await session.execute(
                select(ReviewAnnotation)
                .where(
                    ReviewAnnotation.project_id == project_id,
                    ReviewAnnotation.shot_id == shot_id,
                )
                .order_by(ReviewAnnotation.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_read(row) for row in rows]


@router.post(
    "/projects/{project_id}/shots/{shot_id}/annotations",
    response_model=AnnotationRead,
    status_code=201,
)
async def create_annotation(
    project_id: UUID,
    shot_id: UUID,
    body: AnnotationCreateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AnnotationRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = await session.get(Shot, shot_id)
    if shot is None or shot.project_id != project_id:
        raise NotFoundError("shot not found")
    artifact = await session.get(Artifact, body.artifact_id) if body.artifact_id else None
    if body.artifact_id is not None and (artifact is None or artifact.project_id != project_id):
        raise NotFoundError("annotation Artifact not found")
    if (
        body.time_start is not None
        and body.time_end is not None
        and body.time_end < body.time_start
    ):
        raise ConflictError("annotation time range is invalid")
    has_time = body.time_start is not None or body.time_end is not None
    has_point = body.x is not None or body.y is not None
    has_size = body.width is not None or body.height is not None
    target_kind = body.target_kind
    if target_kind is None:
        if has_size:
            target_kind = "image_region"
        elif has_point:
            target_kind = "image_point"
        elif has_time:
            target_kind = "video_time"
        else:
            target_kind = "shot"
    if target_kind == "shot" and (has_time or has_point or has_size):
        raise ConflictError("shot annotation cannot contain time or image coordinates")
    if not body.note.strip():
        raise ConflictError("annotation note must not be blank")
    if target_kind == "video_time":
        if body.time_start is None or has_point or has_size:
            raise ConflictError("video annotation requires a time point or range only")
        if artifact is not None and artifact.artifact_type != "video":
            raise ConflictError("video annotation Artifact must be a video")
        duration = artifact.duration_seconds if artifact is not None else shot.duration_seconds
        if (
            duration is not None
            and duration > 0
            and (
                body.time_start > duration
                or (body.time_end is not None and body.time_end > duration)
            )
        ):
            raise ConflictError("video annotation time exceeds media duration")

    if target_kind == "image_point":
        if body.x is None or body.y is None or has_size or has_time:
            raise ConflictError("image point annotation requires normalized x and y only")
        if artifact is None or artifact.artifact_type != "image":
            raise ConflictError("image annotation requires an image Artifact")
    if target_kind == "image_region":
        if (
            body.x is None
            or body.y is None
            or body.width is None
            or body.height is None
            or has_time
        ):
            raise ConflictError(
                "image region annotation requires normalized x, y, width and height"
            )
        if body.width <= 0 or body.height <= 0:
            raise ConflictError("image annotation region must have positive size")
        if body.x + body.width > 1 or body.y + body.height > 1:
            raise ConflictError("image annotation region exceeds image bounds")
        if artifact is None or artifact.artifact_type != "image":
            raise ConflictError("image annotation requires an image Artifact")
    row = ReviewAnnotation(
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
        target_kind=target_kind,
        time_start=body.time_start,
        time_end=body.time_end,
        x=body.x,
        y=body.y,
        width=body.width,
        height=body.height,
        note=body.note.strip(),
        severity=body.severity,
        created_by=user.id,
    )
    session.add(row)
    await session.commit()
    return _read(row)


@router.post(
    "/projects/{project_id}/shots/{shot_id}/annotations/{annotation_id}/decision",
    response_model=AnnotationRead,
)
async def decide_annotation(
    project_id: UUID,
    shot_id: UUID,
    annotation_id: UUID,
    body: AnnotationDecisionBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AnnotationRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    row = (
        await session.execute(
            select(ReviewAnnotation)
            .where(
                ReviewAnnotation.id == annotation_id,
                ReviewAnnotation.project_id == project_id,
                ReviewAnnotation.shot_id == shot_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("review annotation not found")
    row.status = body.status
    row.resolved_at = datetime.now(UTC) if body.status == "resolved" else None
    await session.commit()
    return _read(row)


def _decision_read(row: HumanReviewDecision) -> ReviewDecisionRead:
    return ReviewDecisionRead(
        id=row.id,
        shot_id=row.shot_id,
        artifact_id=row.artifact_id,
        review_node_run_id=row.review_node_run_id,
        review_artifact_id=row.review_artifact_id,
        review_kind=row.review_kind,
        decision=row.decision,
        reason=row.reason,
        actor_id=row.actor_id,
        shot_version_at_decision=row.shot_version_at_decision,
        supersedes_id=row.supersedes_id,
        created_at=row.created_at,
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/review-summary",
    response_model=ReviewSummaryRead,
)
async def read_review_summary(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    artifact_id: UUID,
    review_kind: str = Query(default="identity", pattern="^(identity|video_drift|continuity)$"),
    stage: str = Query(default="formal_keyframe"),
) -> ReviewSummaryRead:
    """Machine evidence + the current human decision + what the user may do next."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = (
        await session.execute(
            select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    admission = await evaluate_artifact_admission(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=artifact_id,
        stage=stage,
    )
    requirement = admission.requirements[0]
    evidence: ReviewEvidenceRead | None = None
    if requirement.review_node_run_id is not None:
        review_run = await session.get(NodeRun, requirement.review_node_run_id)
        output = dict(review_run.output_summary or {}) if review_run is not None else {}
        policy = output.get("video_drift_policy")
        raw_samples = output.get("samples")
        if isinstance(policy, dict) and isinstance(raw_samples, list):
            source_id = output.get("video_artifact_id") or artifact_id
            source_hash = output.get("video_content_hash")
            canonical_id = output.get("canonical_artifact_id")
            canonical_hash = output.get("canonical_content_hash")
            frames: list[ReviewFrameEvidenceRead] = []
            for sample in raw_samples:
                if not isinstance(sample, dict):
                    continue
                role = str(sample.get("role") or "")
                timestamp = sample.get("timestamp_seconds")
                if not role or not isinstance(timestamp, (int, float)):
                    continue
                status = str(sample.get("status") or "unavailable")
                frames.append(ReviewFrameEvidenceRead(
                    sample_id=f"{role}@{timestamp}", role=role,
                    timestamp_seconds=float(timestamp),
                    frame_content_hash=(
                        str(sample["frame_content_hash"])
                        if sample.get("frame_content_hash") is not None else None
                    ),
                    delivery_path=(
                        f"/api/v1/projects/{project_id}/artifacts/{artifact_id}/video-frames/{role}"
                        if status.startswith("available")
                        and role in {"start", "mid", "end", "scene_change_1", "scene_change_2"}
                        else None
                    ),
                    status=status,
                    unavailable_reason=None if status.startswith("available") else "证据不可用",
                ))
            evidence = ReviewEvidenceRead(
                source_artifact_id=UUID(str(source_id)), source_content_hash=(
                    str(source_hash) if source_hash is not None else None
                ), review_node_run_id=requirement.review_node_run_id,
                review_artifact_id=requirement.review_artifact_id,
                sampling_version=(
                    str(policy.get("sampling_version"))
                    if policy.get("sampling_version") is not None else None
                ),
                canonical_artifact_id=UUID(str(canonical_id)) if canonical_id else None,
                canonical_content_hash=(
                    str(canonical_hash) if canonical_hash is not None else None
                ), frames=frames,
            )
    actions: list[str] = []
    if requirement.decision != "approved":
        actions.append("approve")
    if requirement.decision != "rejected":
        actions.append("reject")
    if admission.allowed:
        actions.append("set_formal")
    return ReviewSummaryRead(
        shot_id=shot_id,
        artifact_id=artifact_id,
        review_kind=requirement.review_kind,
        node_key=requirement.node_key,
        review_node_run_id=requirement.review_node_run_id,
        review_artifact_id=requirement.review_artifact_id,
        machine_status=requirement.machine_status,
        decision=requirement.decision,
        decision_reason=requirement.decision_reason,
        applies=requirement.applies,
        blocked_reason=requirement.blocked_reason,
        allowed_actions=actions,
        shot_version=shot.version or 1,
        evidence=evidence,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/review-decisions",
    response_model=ReviewDecisionRead,
    status_code=201,
)
async def create_review_decision(
    project_id: UUID,
    shot_id: UUID,
    body: ReviewDecisionBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    idempotency_key: str = Header(min_length=1, max_length=160, alias="Idempotency-Key"),
) -> ReviewDecisionRead:
    """Store one human decision. A retry with the same key returns the original."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    shot = (
        await session.execute(
            select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
            .with_for_update(read=True).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    if (
        body.expected_shot_version is not None
        and (shot.version or 1) != body.expected_shot_version
    ):
        raise ConflictError(
            "shot changed since the review page was opened",
            details={
                "code": "SHOT_VERSION_CONFLICT",
                "expected_version": body.expected_shot_version,
                "actual_version": shot.version,
            },
        )
    row = await record_human_decision(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
        review_node_run_id=body.review_node_run_id,
        review_kind=body.review_kind,  # type: ignore[arg-type]
        decision=body.decision,
        reason=body.reason,
        actor_id=user.id,
        shot_version=shot.version or 1,
        request_key=idempotency_key,
    )
    artifact = await session.get(Artifact, row.artifact_id)
    if artifact is not None and artifact.produced_by_run_id is not None:
        await notify_film_candidate_changed(
            session, project_id=project_id, node_run_id=artifact.produced_by_run_id,
            artifact_id=row.artifact_id,
        )
    await session.commit()
    return _decision_read(row)


@router.post(
    "/projects/{project_id}/shots/{shot_id}/review-evidence",
    response_model=ReviewEvidenceRequestRead,
    status_code=201,
)
async def create_review_evidence(
    project_id: UUID,
    shot_id: UUID,
    body: ReviewEvidenceRequestBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ReviewEvidenceRequestRead:
    """Queue the zero-cost review of this candidate so it can be judged.

    A candidate whose review evidence is missing cannot receive any human
    decision, which leaves the review page in a dead end.  This runs the tail
    review for the Artifact the person is looking at; it contacts no Provider
    and reuses the evidence when it already exists.
    """
    from app.production.workbench_execution import ensure_stage_review_run
    from app.runtime.scheduler import NodeRunScheduler

    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    shot = (
        await session.execute(
            select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
        )
    ).scalar_one_or_none()
    if shot is None:
        raise NotFoundError("shot not found")
    stage = "image_keyframe" if body.stage == "formal_keyframe" else "video"
    review_run = await ensure_stage_review_run(
        session,
        project=project,
        shot=shot,
        artifact_id=body.artifact_id,
        stage=stage,  # type: ignore[arg-type]
        created_by=user.id,
        force=body.force,
    )
    await session.commit()
    already_running = review_run.status != "queued"
    if not already_running:
        await NodeRunScheduler(session).enqueue_node_run_only(review_run.id)
        await session.refresh(review_run)
    return ReviewEvidenceRequestRead(
        review_node_run_id=review_run.id,
        status=review_run.status,
        queued=not already_running,
    )


@router.get("/projects/{project_id}/editing/asset-sources", response_model=EditAssetSourcePage)
async def get_edit_asset_sources(
    project_id: UUID, user: CurrentUser, session: SessionDep,
    slot: Literal["visual", "audio"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    cursor: UUID | None = None,
) -> EditAssetSourcePage:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await list_private_edit_media(session, project_id, slot=slot, limit=limit, cursor=cursor)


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
    voice_fit_clip_id: Annotated[str | None, Query(min_length=1, max_length=80)] = None,
) -> TimelinePreviewRead:
    await _owned_session(project_id=project_id, session_id=session_id, user=user, session=session)
    plan = await preview_timeline(
        session,
        project_id=project_id,
        edit_session_id=session_id,
        expected_timeline_version=body.expected_session_version,
        draft_timeline=body.timeline.model_dump(mode="json"),
    )
    if voice_fit_clip_id is not None:
        plan.voice_fit = await preview_timeline_voice_fit(
            session, project_id=project_id, plan=plan, clip_id=voice_fit_clip_id,
        )
    return plan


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


_DONE = frozenset({"completed", "cached", "completed_after_cancel"})
_AVAILABLE_ARTIFACT_STATES = frozenset({"available", "stored"})


def _reference_artifact_ids(snapshot: dict[str, object]) -> list[UUID]:
    values: list[object] = []
    for key, value in snapshot.items():
        if key.endswith("_artifact_id") and key != "artifact_id":
            values.append(value)
    media_inputs = snapshot.get("media_inputs")
    if isinstance(media_inputs, dict):
        for item in media_inputs.values():
            if isinstance(item, dict):
                values.append(item.get("artifact_id"))
    result: list[UUID] = []
    for value in values:
        try:
            parsed = UUID(str(value))
        except (TypeError, ValueError, AttributeError):
            continue
        if parsed not in result:
            result.append(parsed)
    return result


def _latest_formal_runs(
    rows: list[tuple[NodeRun, GraphNode]],
    *,
    shot_id: UUID,
) -> dict[str, NodeRun]:
    selected: dict[str, NodeRun] = {}
    for run, node in rows:
        snapshot = dict(run.input_snapshot or {})
        if str(snapshot.get("shot_id") or "") != str(shot_id):
            continue
        if run_experiment_id(snapshot) is not None:
            continue
        current = selected.get(node.node_key)
        if current is None or (
            run.attempt_no,
            run.created_at,
            str(run.id),
        ) > (
            current.attempt_no,
            current.created_at,
            str(current.id),
        ):
            selected[node.node_key] = run
    return selected


def _formal_video_run(
    rows: list[tuple[NodeRun, GraphNode]],
    *,
    shot_id: UUID,
    artifact_id: UUID,
) -> NodeRun | None:
    """Find the successful run that produced a Shot's formal video.

    The Shot pointer is the selection authority.  This lookup is only for
    production lineage (trace fields); it must never select a different or
    newer result when the pointer is present.  Experiment output is therefore
    valid here when it has explicitly been adopted into the formal pointer.
    """
    selected: NodeRun | None = None
    for run, node in rows:
        if (
            run.result_artifact_id != artifact_id
            or run.status not in _DONE
            or node.node_type != "video"
        ):
            continue
        snapshot = dict(run.input_snapshot or {})
        snapshot_shot_id = snapshot.get("shot_id")
        if snapshot_shot_id is not None and str(snapshot_shot_id) != str(shot_id):
            continue
        snapshot_stage = snapshot.get("stage")
        if snapshot_stage is not None and str(snapshot_stage) != "video":
            continue
        if selected is None or (
            run.attempt_no,
            run.created_at,
            str(run.id),
        ) > (
            selected.attempt_no,
            selected.created_at,
            str(selected.id),
        ):
            selected = run
    return selected


def _available_formal_video(
    artifact: Artifact | None,
    *,
    project_id: UUID,
) -> Artifact | None:
    """Return only a usable video artifact explicitly pointed to by a Shot."""
    if (
        artifact is None
        or artifact.project_id != project_id
        or artifact.artifact_type != "video"
        or artifact.storage_state not in _AVAILABLE_ARTIFACT_STATES
        or artifact.deleted_at is not None
    ):
        return None
    return artifact


async def _trace_for_run(
    *,
    project_id: UUID,
    run: NodeRun | None,
    artifact: Artifact | None,
    operation_by_run: dict[UUID, ProviderOperation],
) -> OpenCutTrace:
    if run is None:
        return OpenCutTrace(
            artifact_id=artifact.id if artifact is not None else None,
            source_kind="formal_artifact" if artifact is not None else "script",
        )
    projected = public_render_metadata(run.input_snapshot)
    snapshot = projected.values
    operation = operation_by_run.get(run.id)
    request = public_provider_request(operation.request_summary if operation else None)
    raw_experiment = snapshot.get("adopted_from_experiment_id")
    adopted_experiment: UUID | None = None
    if raw_experiment is not None:
        try:
            adopted_experiment = UUID(str(raw_experiment))
        except (TypeError, ValueError, AttributeError):
            adopted_experiment = None
    parameters: dict[str, object] = {}
    for key in ("model_profile", "selection_plan", "translation_report"):
        value = snapshot.get(key)
        if isinstance(value, dict):
            parameters[key] = value
    return OpenCutTrace(
        node_run_id=run.id,
        artifact_id=artifact.id if artifact is not None else None,
        source_kind="adopted_experiment" if adopted_experiment else "formal_run",
        adopted_from_experiment_id=adopted_experiment,
        provider_operation_id=operation.id if operation is not None else None,
        provider=operation.actual_provider if operation is not None else None,
        model=operation.actual_model if operation is not None else None,
        prompt=str(snapshot.get("prompt")) if snapshot.get("prompt") else None,
        reference_artifact_ids=_reference_artifact_ids(snapshot),
        parameters=parameters,
        effective_request=request.values,
        source_evidence_redacted=request.source_evidence_redacted
        or projected.source_evidence_redacted,
    )


def _artifact_url(project_id: UUID, artifact: Artifact | None) -> str | None:
    if artifact is None:
        return None
    return f"/api/v1/projects/{project_id}/artifacts/{artifact.id}/content"


@router.get("/projects/{project_id}/opencut-manifest", response_model=OpenCutManifest)
async def opencut_manifest(
    project_id: UUID, user: CurrentUser, session: SessionDep
) -> OpenCutManifest:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    shots = (
        (
            await session.execute(
                select(Shot)
                .join(Scene, Scene.id == Shot.scene_id)
                .join(Episode, Episode.id == Scene.episode_id)
                .where(Shot.project_id == project_id)
                .where(Episode.project_id == project_id)
                .order_by(
                    Episode.episode_number,
                    Scene.scene_number,
                    Shot.sort_order,
                    Shot.shot_number,
                )
            )
        )
        .scalars()
        .all()
    )
    run_rows = list(
        (
            await session.execute(
                select(NodeRun, GraphNode)
                .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
                .where(
                    NodeRun.project_id == project_id,
                    NodeRun.status.in_(_DONE),
                    NodeRun.result_artifact_id.is_not(None),
                )
            )
        )
        .tuples()
        .all()
    )
    run_ids = [run.id for run, _node in run_rows]
    operations = (
        list(
            (
                await session.execute(
                    select(ProviderOperation)
                    .where(ProviderOperation.node_run_id.in_(run_ids))
                    .order_by(
                        ProviderOperation.attempt_no,
                        ProviderOperation.created_at,
                    )
                )
            )
            .scalars()
            .all()
        )
        if run_ids
        else []
    )
    operation_by_run = {
        operation.node_run_id: operation
        for operation in operations
        if operation.node_run_id is not None
    }
    artifact_ids = {
        run.result_artifact_id
        for run, _node in run_rows
        if run.result_artifact_id is not None
    }
    artifact_ids.update(
        shot.formal_video_artifact_id
        for shot in shots
        if shot.formal_video_artifact_id is not None
    )
    artifacts = (
        list(
            (
                await session.execute(
                    select(Artifact).where(
                        Artifact.id.in_(artifact_ids),
                        Artifact.project_id == project_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if artifact_ids
        else []
    )
    artifact_by_id = {artifact.id: artifact for artifact in artifacts}

    video_clips: list[OpenCutClip] = []
    audio_clips: list[OpenCutClip] = []
    subtitle_clips: list[OpenCutClip] = []
    shot_items: list[OpenCutShot] = []
    cursor = Decimal("0")
    for shot in shots:
        formal_runs = _latest_formal_runs(run_rows, shot_id=shot.id)
        video_artifact = _available_formal_video(
            artifact_by_id.get(shot.formal_video_artifact_id)
            if shot.formal_video_artifact_id is not None
            else None,
            project_id=project_id,
        )
        video_run = (
            _formal_video_run(
                run_rows,
                shot_id=shot.id,
                artifact_id=video_artifact.id,
            )
            if video_artifact is not None
            else None
        )
        # A pointer backed by execution lineage is only usable when that
        # lineage is a successful video run for this exact shot.  Hand-created
        # legacy formal rows without a produced-by pointer remain readable,
        # but a mismatched/cross-scope run fails closed.
        if (
            video_artifact is not None
            and video_artifact.produced_by_run_id is not None
            and video_run is None
        ):
            video_artifact = None
        # ``formal_artifacts`` deliberately reports only the selected formal
        # video.  Latest successful output and formal keyframes are not edit
        # timeline inputs; they remain available through their own workbench
        # surfaces.
        formal_artifacts = {"video": video_artifact.id} if video_artifact else {}
        formal_artifact_ids = [video_artifact.id] if video_artifact else []
        duration = Decimal(str(shot.duration_seconds))
        end = cursor + duration if video_artifact is not None else cursor
        shot_items.append(
            OpenCutShot(
                shot_id=shot.id,
                shot_number=shot.shot_number,
                scene_id=shot.scene_id,
                timeline_start_seconds=str(cursor),
                duration_seconds=str(duration),
                dialogue=shot.dialogue,
                status=shot.status,
                artifact_ids=formal_artifact_ids,
                formal_artifacts=formal_artifacts,
            )
        )

        if video_artifact is not None:
            video_clips.append(
                OpenCutClip(
                    id=f"video-{shot.id}",
                    shot_id=shot.id,
                    scene_id=shot.scene_id,
                    track_kind="video",
                    timeline_start_seconds=str(cursor),
                    timeline_end_seconds=str(end),
                    duration_seconds=str(duration),
                    artifact_id=video_artifact.id,
                    source_url=_artifact_url(project_id, video_artifact),
                    mime_type=video_artifact.mime_type,
                    trace=await _trace_for_run(
                        project_id=project_id,
                        run=video_run,
                        artifact=video_artifact,
                        operation_by_run=operation_by_run,
                    ),
                )
            )

        # Audio/subtitle are auxiliary tracks for a formal video shot.  A shot
        # without a formal video is skipped from every edit track so a partial
        # project cannot look like a playable timeline.
        voice_run = formal_runs.get("voice") if video_artifact is not None else None
        voice_artifact = (
            artifact_by_id.get(voice_run.result_artifact_id)
            if voice_run is not None and voice_run.result_artifact_id is not None
            else None
        )
        if voice_run is not None and voice_artifact is not None:
            audio_clips.append(
                OpenCutClip(
                    id=f"audio-{shot.id}",
                    shot_id=shot.id,
                    scene_id=shot.scene_id,
                    track_kind="audio",
                    timeline_start_seconds=str(cursor),
                    timeline_end_seconds=str(end),
                    duration_seconds=str(duration),
                    artifact_id=voice_artifact.id,
                    source_url=_artifact_url(project_id, voice_artifact),
                    mime_type=voice_artifact.mime_type,
                    trace=await _trace_for_run(
                        project_id=project_id,
                        run=voice_run,
                        artifact=voice_artifact,
                        operation_by_run=operation_by_run,
                    ),
                )
            )

        subtitle_run = formal_runs.get("subtitle") if video_artifact is not None else None
        subtitle_artifact = (
            artifact_by_id.get(subtitle_run.result_artifact_id)
            if subtitle_run is not None and subtitle_run.result_artifact_id is not None
            else None
        )
        if video_artifact is not None and (
            shot.dialogue or subtitle_artifact is not None
        ):
            subtitle_clips.append(
                OpenCutClip(
                    id=f"subtitle-{shot.id}",
                    shot_id=shot.id,
                    scene_id=shot.scene_id,
                    track_kind="subtitle",
                    timeline_start_seconds=str(cursor),
                    timeline_end_seconds=str(end),
                    duration_seconds=str(duration),
                    artifact_id=(subtitle_artifact.id if subtitle_artifact else None),
                    source_url=_artifact_url(project_id, subtitle_artifact),
                    mime_type=(subtitle_artifact.mime_type if subtitle_artifact else None),
                    text=shot.dialogue or None,
                    trace=await _trace_for_run(
                        project_id=project_id,
                        run=subtitle_run,
                        artifact=subtitle_artifact,
                        operation_by_run=operation_by_run,
                    ),
                )
            )
        cursor = end

    return OpenCutManifest(
        schema_version="opencut-manifest-v2",
        adapter="dramaforge-opencut-adapter-v1",
        project_id=project_id,
        official_line="formal",
        timeline=OpenCutTimeline(
            duration_seconds=str(cursor),
            frame_rate=24,
            timebase="1/24",
            aspect_ratio=project.aspect_ratio,
        ),
        tracks=[
            OpenCutTrack(id="video-main", kind="video", name="正式视频", clips=video_clips),
            OpenCutTrack(
                id="audio-dialogue",
                kind="audio",
                name="对白与声音",
                clips=audio_clips,
            ),
            OpenCutTrack(
                id="subtitle-main",
                kind="subtitle",
                name="字幕",
                clips=subtitle_clips,
            ),
        ],
        shots=shot_items,
    )


@router.post("/projects/{project_id}/final-film/prepare-authorizations", response_model=list[UUID])
async def confirm_final_film_operations(
    project_id: UUID, body: FinalFilmApproveBody, user: CurrentUser, session: SessionDep, _: CsrfDep
) -> list[UUID]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await approve_preparation(
        session,
        project_id=project_id,
        actor_id=user.id,
        **body.model_dump(exclude={"voice_selection"}),
        voice_selection=body.voice_selection,
    )


@router.post(
    "/projects/{project_id}/final-film/prepare",
    response_model=FinalFilmPrepareRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def prepare_final_film(
    project_id: UUID,
    body: FinalFilmPrepareBody,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> FinalFilmPrepareRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await prepare_formal_tail(
        session,
        project_id=project.id,
        edit_session_id=body.edit_session_id,
        expected_timeline_version=body.expected_timeline_version,
        actor_id=user.id,
        preparation_fingerprint=body.preparation_fingerprint,
        command_authorization_ids=body.command_authorization_ids,
        voice_selection=body.voice_selection,
    )


@router.post(
    "/projects/{project_id}/final-film/prepare-preview",
    response_model=FinalFilmPreparePreviewRead,
)
async def preview_final_film(
    project_id: UUID,
    body: FinalFilmPreviewBody,
    user: CurrentUser,
    session: SessionDep,
) -> FinalFilmPreparePreviewRead:
    """Read-only prepare preview: zero NodeRun, zero Provider call."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await preview_formal_tail(
        session,
        project_id=project.id,
        edit_session_id=body.edit_session_id,
        expected_timeline_version=body.expected_timeline_version,
        voice_selection=body.voice_selection,
    )


@router.post(
    "/projects/{project_id}/final-film/render",
    response_model=FinalFilmJobRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def render_final_film_route(
    project_id: UUID,
    body: FinalFilmRenderBody,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> FinalFilmJobRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await queue_final_film_render(
        session,
        project_id=project.id,
        edit_session_id=body.edit_session_id,
        expected_timeline_version=body.expected_timeline_version,
        actor_id=user.id,
        idempotency_key=idempotency_key,
        name=body.name,
        resolve_context=resolve_manual_render_context,
    )


@router.get(
    "/projects/{project_id}/edit-sessions/{session_id}/final-films",
    response_model=list[FinalFilmJobRead],
)
async def get_edit_session_final_films(
    project_id: UUID,
    session_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[FinalFilmJobRead]:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await list_final_film_jobs(
        session, project_id=project.id, edit_session_id=session_id, limit=limit, offset=offset
    )


@router.get(
    "/projects/{project_id}/final-film/runs/{node_run_id}",
    response_model=FinalFilmJobRead,
)
async def get_final_film_run_status(
    project_id: UUID,
    node_run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> FinalFilmJobRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await get_final_film_status(
        session,
        project_id=project.id,
        node_run_id=node_run_id,
    )
