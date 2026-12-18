"""Exact technical or human evidence under a user's approved selection rule."""

from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.domain_events import FilmCandidateChanged
from app.contracts.planned_execution import PlannedExecution
from app.delivery.models import HumanReviewDecision
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.execution.synchronous_results import has_resumable_media_operation
from app.production.application.events import append_production_notice
from app.production.review_gate import evaluate_artifact_admission, latest_review_decision
from app.shared.errors import ConflictError, ValidationAppError

RULE: Final = "approved_plan_technical_selection_v1"
SelectionStage = Literal["image_keyframe", "video"]
SelectionOrigin = Literal["technical", "human_approved"]


async def notify_film_candidate_changed(
    session: AsyncSession, *, project_id: UUID, node_run_id: UUID,
    artifact_id: UUID | None = None,
) -> None:
    """Publish an exact candidate signal after committed media or review changes."""
    candidate = await session.get(NodeRun, node_run_id)
    if (
        candidate is None or candidate.project_id != project_id
        or candidate.status != "completed" or candidate.result_artifact_id is None
        or (artifact_id is not None and candidate.result_artifact_id != artifact_id)
    ):
        return
    snapshot = candidate.input_snapshot or {}
    raw_shot = snapshot.get("shot_id")
    if not isinstance(raw_shot, str) or not isinstance(snapshot.get("planned_execution"), dict):
        return
    try:
        shot_id = UUID(raw_shot)
    except ValueError:
        return
    await append_production_notice(
        session, project_id=project_id, actor_id=candidate.created_by,
        notice=FilmCandidateChanged(shot_id=shot_id, node_run_id=candidate.id),
    )


def matches_planned_first_frame(
    workbench_plan: object,
    *,
    artifact_id: UUID,
    artifact_hash: str,
    mime_type: str,
    allow_saved_last_frame: bool = False,
) -> bool:
    """Match the adopted first exactly, optionally with one ordered saved video tail."""
    if not isinstance(workbench_plan, dict):
        return False
    mode = workbench_plan.get("ui_mode_id") or workbench_plan.get("mode_id")
    pair = mode == "first_last_frame" and allow_saved_last_frame
    if mode != "first_frame" and not pair:
        return False
    refs = workbench_plan.get("planned_references")
    if not isinstance(refs, list) or len(refs) != (2 if pair else 1) or not isinstance(
        ref := refs[0], dict,
    ):
        return False
    if pair and not (
        isinstance(tail := refs[1], dict)
        and tail.get("role") == tail.get("purpose") == "last_frame"
        and tail.get("delivery") == "exact" and tail.get("source") == "private"
        and isinstance(tail.get("binding_id"), str) and tail["binding_id"]
        and isinstance(tail.get("artifact_id"), str) and tail["artifact_id"] != str(artifact_id)
        and isinstance(tail.get("fingerprint"), str) and tail["fingerprint"] != artifact_hash
        and isinstance(tail.get("mime_type"), str) and tail["mime_type"].startswith("image/")
    ):
        return False
    return (
        ref.get("artifact_id") == str(artifact_id)
        and ref.get("fingerprint") == artifact_hash
        and ref.get("mime_type") == mime_type
        and ref.get("role") == ref.get("purpose") == "first_frame"
        and ref.get("delivery") == "exact"
    )


class PlannedTechnicalSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: Literal["approved_plan_technical_selection_v1"]
    execution: PlannedExecution
    origin_execution: PlannedExecution
    stage: SelectionStage
    shot_id: UUID
    input_shot_version: int = Field(strict=True, ge=1)
    candidate_node_run_id: UUID
    candidate_input_hash: str
    artifact_id: UUID
    artifact_hash: str
    review_node_run_id: UUID
    review_artifact_id: UUID
    review_evidence_hash: str
    machine_result: str | None = None
    selection_origin: SelectionOrigin = "technical"
    human_review_decision_id: UUID | None = None
    quality_review: Literal["unverified"] = "unverified"


def _waiting(
    reason: str,
    *,
    run_id: UUID,
    review_target: dict[str, object] | None = None,
) -> ConflictError:
    return ConflictError(
        "候选尚未通过此方案的技术选用规则，需要人工处理",
        details={
            "code": "COMPLETE_FILM_AWAITING_TECHNICAL_REVIEW",
            "reason": reason,
            "node_run_id": str(run_id),
            **({"review_target": review_target} if review_target is not None else {}),
        },
    )


async def observe_planned_selection(
    session: AsyncSession,
    *,
    scope: PlannedExecution,
    origin: PlannedExecution,
    shot_id: UUID,
    input_shot_version: int,
    candidate_node_run_id: UUID,
    stage: SelectionStage,
    expected_origin: SelectionOrigin | None = None,
) -> PlannedTechnicalSelection | None:
    run = await session.scalar(
        select(NodeRun)
        .where(
            NodeRun.id == candidate_node_run_id,
            NodeRun.project_id == scope.project_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise _waiting("CANDIDATE_MISSING", run_id=candidate_node_run_id)
    candidate_snapshot = run.input_snapshot or {}
    try:
        generated_scope = PlannedExecution.model_validate(
            candidate_snapshot.get("planned_execution"),
        )
    except ValidationError as error:
        raise _waiting("CANDIDATE_SCOPE_MISMATCH", run_id=run.id) from error
    workbench_plan = candidate_snapshot.get("workbench_plan")
    if (
        generated_scope != origin
        or not scope.same_run(origin)
        or candidate_snapshot.get("shot_id") != str(shot_id)
        or candidate_snapshot.get("stage") != stage
        or not isinstance(workbench_plan, dict)
        or workbench_plan.get("expected_shot_version") != input_shot_version
    ):
        raise _waiting("CANDIDATE_SCOPE_MISMATCH", run_id=run.id)
    operation = await session.scalar(
        select(ProviderOperation)
        .where(
            ProviderOperation.node_run_id == run.id,
            ProviderOperation.purpose == "primary",
        )
        .order_by(ProviderOperation.attempt_no.desc())
        .limit(1)
    )
    if run.error_code == "PROVIDER_SUBMISSION_UNKNOWN" or (
        operation is not None and operation.status == "unknown_submission"
    ):
        raise ConflictError(
            "提交状态未知，必须继续核对原请求",
            details={"code": "PROVIDER_SUBMISSION_UNKNOWN", "node_run_id": str(run.id)},
        )
    if run.status in {"queued", "running", "cancel_requested"}:
        return None
    if (
        run.status != "completed"
        or run.result_artifact_id is None
        or operation is None
        or operation.status != "succeeded"
    ):
        download_failure = (
            run.error_code == "PROVIDER_MEDIA_DOWNLOAD_FAILED" and run.status == "failed"
            and run.finished_at is not None and run.result_artifact_id is None
            and has_resumable_media_operation(run=run, operation=operation)
        )
        raise ValidationAppError(
            "此方案的原生成请求未产生可采用的媒体",
            details={
                "code": run.error_code or "COMPLETE_FILM_GENERATION_FAILED",
                "node_run_id": str(run.id),
                **({"download_recovery": {
                    "node_run_id": str(run.id), "failed_at": run.finished_at.isoformat(),
                }} if download_failure and run.finished_at is not None else {}),
            },
        )
    media_kind = "video" if stage == "video" else "image"
    artifact = await session.scalar(
        select(Artifact)
        .where(
            Artifact.id == run.result_artifact_id,
            Artifact.project_id == scope.project_id,
            Artifact.produced_by_run_id == run.id,
            Artifact.artifact_type == media_kind,
            Artifact.storage_state == "available",
            Artifact.deleted_at.is_(None),
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        artifact is None
        or artifact.byte_size <= 0
        or not artifact.content_hash
        or (artifact.width or 0) <= 0
        or (artifact.height or 0) <= 0
        or (stage == "video" and (artifact.duration_seconds or 0) <= 0)
    ):
        raise _waiting("CANDIDATE_TECHNICAL_MEDIA_INVALID", run_id=run.id)

    review_kind = "video_drift" if stage == "video" else "identity"
    human = latest_review_decision(
        list(
            await session.scalars(
                select(HumanReviewDecision).where(
                    HumanReviewDecision.project_id == scope.project_id,
                    HumanReviewDecision.shot_id == shot_id,
                    HumanReviewDecision.artifact_id == artifact.id,
                    HumanReviewDecision.review_kind == review_kind,
                )
            )
        )
    )
    review = await session.scalar(
        select(NodeRun)
        .join(
            GraphNode,
            GraphNode.id == NodeRun.graph_node_id,
        )
        .where(
            NodeRun.project_id == scope.project_id,
            NodeRun.graph_version_id == run.graph_version_id,
            NodeRun.input_snapshot["shot_id"].as_string() == str(shot_id),
            NodeRun.input_snapshot["upstream_node_run_id"].as_string() == str(run.id),
            GraphNode.node_key == f"{review_kind}_review",
        )
        .order_by(NodeRun.attempt_no.desc())
        .limit(1)
        .with_for_update(read=True, of=NodeRun)
    )
    review_target = {
        "shot_id": str(shot_id),
        "artifact_id": str(artifact.id),
        "stage": stage,
        "review_node_run_id": str(review.id) if review is not None else None,
    }

    def await_review(reason: str) -> ConflictError:
        return _waiting(reason, run_id=run.id, review_target={**review_target, "reason": reason})

    if human is not None and human.decision == "rejected":
        raise await_review("REVIEW_DECISION_REJECTED")
    if review is not None and review.status in {"queued", "running"}:
        return None
    if (
        review is None
        or review.status not in {"completed", "cached", "completed_after_cancel"}
        or review.result_artifact_id is None
    ):
        raise await_review("MACHINE_EVIDENCE_MISSING")
    if review.input_snapshot.get("upstream_artifact_id") != str(artifact.id):
        raise await_review("REVIEW_TARGET_MISMATCH")
    summary = review.output_summary or {}
    machine_status = summary.get("status")
    # With no lead identity requirement the standard worker records the check
    # as not applicable. The media format, dimensions and duration still need
    # the independent persisted observations checked above.
    machine_can_select = (
        (
            machine_status == "passed"
            or (
                machine_status == "not_applicable"
                and review.input_snapshot.get("lead_identity_required") is not True
                and candidate_snapshot.get("lead_identity_required") is not True
            )
        )
        and summary.get("human_review_required") is not True
        and review.status == "completed"
    )
    evidence = await session.scalar(
        select(Artifact)
        .where(
            Artifact.id == review.result_artifact_id,
            Artifact.project_id == scope.project_id,
            Artifact.produced_by_run_id == review.id,
            Artifact.storage_state == "available",
            Artifact.deleted_at.is_(None),
            Artifact.mime_type == "application/json",
            Artifact.byte_size > 0,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if evidence is None or not evidence.content_hash:
        raise await_review("MACHINE_EVIDENCE_MISSING")

    selection_origin: SelectionOrigin = "technical"
    human_decision_id = None
    if not machine_can_select or expected_origin == "human_approved":
        if (
            expected_origin == "technical"
            or human is None
            or human.decision != "approved"
            or human.review_node_run_id != review.id
            or human.review_artifact_id != evidence.id
        ):
            raise await_review("MACHINE_EVIDENCE_REQUIRES_HUMAN")
        admission = await evaluate_artifact_admission(
            session,
            project_id=scope.project_id,
            shot_id=shot_id,
            artifact_id=artifact.id,
            stage="formal_video" if stage == "video" else "formal_keyframe",
        )
        if not admission.allowed:
            raise await_review(admission.blocker or "REVIEW_DECISION_MISSING")
        selection_origin = "human_approved"
        human_decision_id = human.id
    return PlannedTechnicalSelection(
        rule=RULE,
        execution=scope,
        origin_execution=origin,
        stage=stage,
        shot_id=shot_id,
        input_shot_version=input_shot_version,
        candidate_node_run_id=run.id,
        candidate_input_hash=run.input_hash,
        artifact_id=artifact.id,
        artifact_hash=artifact.content_hash,
        review_node_run_id=review.id,
        review_artifact_id=evidence.id,
        review_evidence_hash=evidence.content_hash,
        machine_result=machine_status if isinstance(machine_status, str) else None,
        selection_origin=selection_origin,
        human_review_decision_id=human_decision_id,
    )


async def require_planned_selection(
    session: AsyncSession,
    evidence: PlannedTechnicalSelection,
) -> None:
    current = await observe_planned_selection(
        session,
        scope=evidence.execution,
        origin=evidence.origin_execution,
        shot_id=evidence.shot_id,
        input_shot_version=evidence.input_shot_version,
        candidate_node_run_id=evidence.candidate_node_run_id,
        stage=evidence.stage,
        expected_origin=evidence.selection_origin,
    )
    if current != evidence:
        raise _waiting(
            "TECHNICAL_SELECTION_EVIDENCE_CHANGED",
            run_id=evidence.candidate_node_run_id,
        )
