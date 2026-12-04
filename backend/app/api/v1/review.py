"""Professional shot review annotation API."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.access.models import Project
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.assets.models import Shot
from app.delivery.models import HumanReviewDecision, ReviewAnnotation
from app.execution.models import Artifact, NodeRun
from app.production.planned_selection import notify_film_candidate_changed
from app.production.review_gate import evaluate_artifact_admission, record_human_decision
from app.shared.errors import ConflictError, NotFoundError

router = APIRouter(tags=["review"], dependencies=[Depends(require_selected_workspace)])


class AnnotationCreateBody(BaseModel):
    artifact_id: UUID | None = None
    target_kind: str | None = Field(
        default=None,
        pattern="^(shot|video_time|image_point|image_region)$",
    )
    time_start: Decimal | None = Field(default=None, ge=0)
    time_end: Decimal | None = Field(default=None, ge=0)
    x: Decimal | None = Field(default=None, ge=0, le=1)
    y: Decimal | None = Field(default=None, ge=0, le=1)
    width: Decimal | None = Field(default=None, ge=0, le=1)
    height: Decimal | None = Field(default=None, ge=0, le=1)
    note: str = Field(min_length=1, max_length=4000)
    severity: str = Field(default="note", pattern="^(note|warning|blocker)$")


class AnnotationRead(BaseModel):
    id: UUID
    shot_id: UUID
    artifact_id: UUID | None
    target_kind: str
    time_start: Decimal | None
    time_end: Decimal | None
    x: Decimal | None
    y: Decimal | None
    width: Decimal | None
    height: Decimal | None
    note: str
    severity: str
    status: str
    created_by: UUID
    created_at: datetime
    resolved_at: datetime | None


class AnnotationDecisionBody(BaseModel):
    status: str = Field(pattern="^(open|resolved)$")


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


class ReviewDecisionBody(BaseModel):
    """One human judgement about one Artifact, bound to its review evidence."""

    artifact_id: UUID
    review_node_run_id: UUID
    review_kind: str = Field(pattern="^(identity|video_drift|continuity)$")
    decision: Literal["approved", "rejected"]
    reason: str = Field(min_length=1, max_length=4000)
    expected_shot_version: int | None = Field(default=None, ge=1)


class ReviewDecisionRead(BaseModel):
    id: UUID
    shot_id: UUID
    artifact_id: UUID
    review_node_run_id: UUID
    review_artifact_id: UUID
    review_kind: str
    decision: str
    reason: str
    actor_id: UUID
    shot_version_at_decision: int
    supersedes_id: UUID | None
    created_at: datetime


class ReviewFrameEvidenceRead(BaseModel):
    sample_id: str
    role: str
    timestamp_seconds: float
    frame_content_hash: str | None
    delivery_path: str | None
    status: str
    unavailable_reason: str | None = None


class ReviewEvidenceRead(BaseModel):
    source_artifact_id: UUID
    source_content_hash: str | None
    review_node_run_id: UUID
    review_artifact_id: UUID | None
    sampling_version: str | None
    canonical_artifact_id: UUID | None
    canonical_content_hash: str | None
    frames: list[ReviewFrameEvidenceRead]


class ReviewSummaryRead(BaseModel):
    """What the review page needs: machine evidence, the human call, what is allowed."""

    shot_id: UUID
    artifact_id: UUID
    review_kind: str
    node_key: str
    review_node_run_id: UUID | None
    review_artifact_id: UUID | None
    machine_status: str | None
    decision: str | None
    decision_reason: str | None
    applies: bool
    blocked_reason: str | None
    allowed_actions: list[str]
    shot_version: int
    evidence: ReviewEvidenceRead | None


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
                        if role in {"start", "mid", "end"} and status.startswith("available")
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


class ReviewEvidenceRequestBody(BaseModel):
    """Ask for the machine evidence of one exact candidate."""

    artifact_id: UUID
    stage: str = Field(default="formal_keyframe", pattern="^(formal_keyframe|formal_video)$")
    force: bool = False


class ReviewEvidenceRequestRead(BaseModel):
    """The review run that will produce this candidate's evidence."""

    review_node_run_id: UUID
    status: str
    queued: bool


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
