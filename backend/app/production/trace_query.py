"""Unified execution-trace query for Scene and Shot workbench aggregation.

``SceneWorkspaceService`` and ``ShotWorkbenchService`` used to scan
``NodeRun.input_snapshot["shot_id"]`` and rebuild the same trace read model
independently, which let the Scene view and Shot details drift apart. This
module owns that query: both callers now read one ``ShotExecutionTrace`` per
NodeRun.

The flag comes from stored facts: a ProviderOperation whose latest attempt is
``unknown_submission`` needs manual reconciliation, never a blind retry.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.production_facts import (
    DiagnosticModel,
    DiagnosticReview,
    ExecutionDiagnostic,
    ExecutionDiagnosticsInput,
    ExecutionDiagnosticsRead,
)
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.review_gate import StageAdmission, evaluate_artifact_admissions
from app.providers.transport_errors import public_error_summary
from app.shared.errors import NotFoundError

UNKNOWN_SUBMISSION_STATUS = "unknown_submission"
DEFAULT_PER_SHOT_LIMIT = 20
_SCAN_LIMIT = 2000

# Only application-owned classifications cross the Director model boundary.
# Error prose, provider responses and request snapshots are never included.
_DIAGNOSTIC_ERRORS = {
    "PROVIDER_AUTH_FAILED": "authentication",
    "PROVIDER_FORBIDDEN": "permission",
    "PROVIDER_PAYMENT_REQUIRED": "payment_required",
    "PROVIDER_RATE_LIMITED": "rate_limited",
    "PROVIDER_UNAVAILABLE": "provider_unavailable",
    "PROVIDER_BAD_REQUEST": "invalid_input",
    "PROVIDER_SUBMISSION_UNKNOWN": "submission_unknown",
    "PLANNED_EXECUTION_STALE": "input_changed",
    "MODEL_OPTIONS_CONTRACT_CHANGED": "input_changed",
    "PROVIDER_CREATE_FAILED": "unclassified",
    "PROVIDER_REQUEST_FAILED": "unclassified",
}
_NODE_STATUSES = frozenset({
    "queued", "running", "cancel_requested", "cached", "completed",
    "completed_after_cancel", "failed", "cancelled", "unknown_submission",
})
_OPERATION_STATUSES = frozenset({
    "created", "submission_started", "submitted", "running", "cancel_requested", "cancelled",
    "succeeded", "failed", "timed_out", "unknown_submission", "rejected",
})
_NODE_KEYS = frozenset({
    "prompt_compose", "keyframe", "identity_review", "video", "video_review",
    "video_drift_review", "voice", "voice_concat", "subtitle", "composite",
    "continuity_review", "export",
})
# The production stage a diagnostic node key admits into; other keys carry no review.
_DIAGNOSTIC_STAGE = {
    "keyframe": "formal_keyframe",
    "video": "formal_video",
    "composite": "delivery",
}


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,159}", value,
    ) else None


def _digest(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) else None


def _diagnostic_model(run: NodeRun, operation: ProviderOperation | None) -> DiagnosticModel | None:
    if operation is not None:
        return DiagnosticModel(
            source="provider_operation", provider=_identifier(operation.actual_provider),
            model=_identifier(operation.actual_model), binding_id=operation.model_binding_id,
            connection_revision_id=operation.provider_connection_revision_id,
            manifest_hash=_digest(operation.capability_manifest_hash),
        )
    snapshot = run.input_snapshot or {}
    plan = snapshot.get("workbench_plan")
    raw = plan.get("resolved_model") if isinstance(plan, dict) else None
    if not isinstance(raw, dict):
        raw = snapshot.get("execution_model_resolution")
    if not isinstance(raw, dict):
        return None
    return DiagnosticModel(
        source="frozen_plan", model=_identifier(raw.get("resolved_model_id")),
        binding_id=_shot_uuid(raw.get("provider_model_binding_id")),
        manifest_hash=_digest(raw.get("manifest_hash")),
    )


def _diagnostic_node_key(run: NodeRun) -> str | None:
    raw = (run.input_snapshot or {}).get("node_key")
    return raw if isinstance(raw, str) and raw in _NODE_KEYS else None


def _diagnostic_review(admission: StageAdmission, *, artifact_id: UUID) -> DiagnosticReview:
    """Project one stored admission answer onto the Director-facing review facts."""
    requirement = admission.requirements[0]
    return DiagnosticReview.model_validate({
        "kind": requirement.review_kind, "artifact_id": artifact_id,
        "review_node_run_id": requirement.review_node_run_id,
        "review_artifact_id": requirement.review_artifact_id,
        "machine_status": requirement.machine_status if requirement.machine_status in {
            "passed", "warning", "blocked", "failed", "needs_human",
        } else None,
        "decision": requirement.decision if requirement.decision in {"approved", "rejected"}
        else None,
        "applies": requirement.applies, "blocked_reason": requirement.blocked_reason,
    })


async def _diagnostic_reviews(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    runs: Sequence[NodeRun],
    node_keys: Mapping[UUID, str | None],
) -> dict[UUID, DiagnosticReview]:
    """Admission facts for a whole page of runs from one batched read.

    Reading the page one run at a time re-ran the same artifact and review
    queries for every row; the batch admission API answers them together while
    keeping the exact same admission rule and redaction.
    """
    stages = {
        run.id: stage
        for run in runs
        if run.result_artifact_id is not None
        and (stage := _DIAGNOSTIC_STAGE.get(node_keys.get(run.id) or "")) is not None
    }
    if not stages:
        return {}
    run_by_id = {run.id: run for run in runs if run.id in stages}
    artifact_ids = {
        run.result_artifact_id
        for run in run_by_id.values()
        if run.result_artifact_id is not None
    }
    artifacts = {
        artifact.id: artifact
        for artifact in (
            await session.scalars(
                select(Artifact).where(
                    Artifact.project_id == project_id, Artifact.id.in_(artifact_ids),
                )
            )
        ).all()
    }
    # A review belongs only to the Artifact this exact run produced; a deleted
    # Artifact has no review to report.
    targets: dict[tuple[UUID, UUID, str], UUID] = {}
    for run_id, stage in stages.items():
        artifact_id = run_by_id[run_id].result_artifact_id
        artifact = artifacts.get(artifact_id) if artifact_id is not None else None
        if artifact is None or artifact.produced_by_run_id != run_id or artifact.deleted_at:
            continue
        targets[(shot_id, artifact.id, stage)] = run_id
    if not targets:
        return {}
    admissions = await evaluate_artifact_admissions(
        session, project_id=project_id, targets=list(targets),
    )
    return {
        run_id: _diagnostic_review(admissions[target], artifact_id=target[1])
        for target, run_id in targets.items()
    }


async def load_execution_diagnostics(
    session: AsyncSession, *, project_id: UUID, request: ExecutionDiagnosticsInput,
) -> ExecutionDiagnosticsRead:
    """Read one exact shot before limiting; never expose stored free-form payloads."""
    base = select(NodeRun).where(
        NodeRun.project_id == project_id,
        NodeRun.input_snapshot["shot_id"].as_string() == str(request.shot_id),
    )
    query = base
    if request.node_run_id is not None:
        query = query.where(NodeRun.id == request.node_run_id)
    if request.before_run_id is not None:
        cursor = await session.scalar(base.where(NodeRun.id == request.before_run_id))
        if cursor is None:
            raise NotFoundError("execution cursor not found in shot")
        query = query.where(or_(
            NodeRun.created_at < cursor.created_at,
            (NodeRun.created_at == cursor.created_at) & (NodeRun.id < cursor.id),
        ))
    rows = list(await session.scalars(query.order_by(
        NodeRun.created_at.desc(), NodeRun.id.desc(),
    ).limit(request.limit + 1)))
    if request.node_run_id is not None and not rows:
        raise NotFoundError("execution not found in shot")
    selected = rows[:request.limit]
    ids = [run.id for run in selected]
    # The canonical schema permits one ProviderOperation per NodeRun.
    operations = {op.node_run_id: op for op in await session.scalars(
        select(ProviderOperation).where(ProviderOperation.node_run_id.in_(ids)),
    )} if ids else {}
    unknown = {identity for identity, op in operations.items() if op.status == "unknown_submission"}
    node_keys = {run.id: _diagnostic_node_key(run) for run in selected}
    reviews = await _diagnostic_reviews(
        session, project_id=project_id, shot_id=request.shot_id, runs=selected,
        node_keys=node_keys,
    )
    items = []
    for run in selected:
        operation = operations.get(run.id)
        node_key = node_keys[run.id]
        raw_error = run.error_code or (operation.error_code if operation else None)
        code = raw_error if raw_error in _DIAGNOSTIC_ERRORS else None
        items.append(ExecutionDiagnostic.model_validate({
            "node_run_id": run.id, "node_key": node_key,
            "status": run.status if run.status in _NODE_STATUSES else "unrecognized",
            "created_at": run.created_at, "finished_at": run.finished_at,
            "result_artifact_id": run.result_artifact_id,
            "operation_id": operation.id if operation else None,
            "operation_attempt": operation.attempt_no if operation else None,
            "operation_status": (
                operation.status if operation.status in _OPERATION_STATUSES else "unrecognized"
            ) if operation else None,
            "operation_outcome_unknown": run.id in unknown or run.status == "unknown_submission",
            "error_code": code,
            "error_category": _DIAGNOSTIC_ERRORS.get(code or "", "unclassified") if raw_error
            else None,
            "model": _diagnostic_model(run, operation),
            "review": reviews.get(run.id),
        }))
    return ExecutionDiagnosticsRead(
        shot_id=request.shot_id, items=items,
        next_before_run_id=selected[-1].id if len(rows) > request.limit else None,
    )


class ShotExecutionTrace(BaseModel):
    """One NodeRun exactly as the Scene view and Shot details must show it."""

    model_config = ConfigDict(extra="forbid")

    node_run_id: UUID
    node_key: str | None
    status: str
    error_code: str | None
    error_summary: str | None
    finished_at: datetime | None
    result_artifact_id: UUID | None
    operation_outcome_unknown: bool
    queue_position: int | None = None
    queued_ahead: int | None = None
    estimated_wait_seconds: int | None = None


async def load_unknown_submission_run_ids(
    session: AsyncSession, *, run_ids: list[UUID]
) -> set[UUID]:
    """Run ids whose latest ProviderOperation outcome is unknown."""
    if not run_ids:
        return set()
    latest_attempts = (
        await session.execute(
            select(
                ProviderOperation.node_run_id,
                func.max(ProviderOperation.attempt_no).label("attempt_no"),
            )
            .where(ProviderOperation.node_run_id.in_(run_ids))
            .group_by(ProviderOperation.node_run_id)
        )
    ).all()
    if not latest_attempts:
        return set()
    pairs = {(row.node_run_id, row.attempt_no) for row in latest_attempts}
    latest = (
        (
            await session.execute(
                select(ProviderOperation).where(
                    ProviderOperation.node_run_id.in_([pair[0] for pair in pairs])
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        operation.node_run_id
        for operation in latest
        if operation.node_run_id is not None
        and (operation.node_run_id, operation.attempt_no) in pairs
        and operation.status == UNKNOWN_SUBMISSION_STATUS
    }


def _shot_uuid(value: object) -> UUID | None:
    if value is None:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _node_key(raw: dict[str, object]) -> str | None:
    value = raw.get("node_key")
    return value if isinstance(value, str) else None


async def _load_traces(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_ids: set[UUID],
    per_shot_limit: int,
) -> dict[UUID, list[ShotExecutionTrace]]:
    rows = (
        (
            await session.execute(
                select(NodeRun)
                .where(NodeRun.project_id == project_id)
                .order_by(NodeRun.created_at.desc(), NodeRun.attempt_no.desc(), NodeRun.id.desc())
                .limit(_SCAN_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    media_rows = [
        run
        for run in rows
        if str((run.input_snapshot or {}).get("node_key") or "") in {"keyframe", "video"}
    ]
    queued = sorted(
        (run for run in media_rows if run.status == "queued"),
        key=lambda run: (run.created_at, str(run.id)),
    )
    queue_position = {run.id: index + 1 for index, run in enumerate(queued)}
    running_count = sum(1 for run in media_rows if run.status == "running")
    completed_durations = [
        (run.finished_at - run.started_at).total_seconds()
        for run in media_rows
        if run.started_at is not None
        and run.finished_at is not None
        and run.finished_at >= run.started_at
        and run.status in {"completed", "cached", "completed_after_cancel"}
    ]
    average_duration = (
        sum(completed_durations[:50]) / len(completed_durations[:50])
        if completed_durations
        else None
    )
    selected: dict[UUID, list[tuple[NodeRun, dict[str, object]]]] = {
        shot_id: [] for shot_id in shot_ids
    }
    for run in rows:
        # Extract in Python from the JSON snapshot for portability.
        raw = dict(run.input_snapshot or {})
        shot_id = _shot_uuid(raw.get("shot_id"))
        if shot_id is None or shot_id not in selected:
            continue
        if len(selected[shot_id]) >= per_shot_limit:
            continue
        selected[shot_id].append((run, raw))
    unknown_outcomes = await load_unknown_submission_run_ids(
        session,
        run_ids=[run.id for entries in selected.values() for run, _raw in entries],
    )
    return {
        shot_id: [
            ShotExecutionTrace(
                node_run_id=run.id,
                node_key=_node_key(raw),
                status=run.status,
                error_code=run.error_code,
                error_summary=public_error_summary(run.error_summary),
                finished_at=run.finished_at,
                result_artifact_id=run.result_artifact_id,
                operation_outcome_unknown=run.id in unknown_outcomes,
                queue_position=queue_position.get(run.id),
                queued_ahead=(queue_position[run.id] - 1) if run.id in queue_position else None,
                estimated_wait_seconds=(
                    max(
                        0,
                        round(((queue_position[run.id] - 1) + running_count) * average_duration),
                    )
                    if run.id in queue_position and average_duration is not None
                    else None
                ),
            )
            for run, raw in entries
        ]
        for shot_id, entries in selected.items()
    }


async def load_shot_execution_traces(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    per_shot_limit: int = DEFAULT_PER_SHOT_LIMIT,
) -> list[ShotExecutionTrace]:
    """Most recent traces of one Shot, newest first."""
    traces = await _load_traces(
        session,
        project_id=project_id,
        shot_ids={shot_id},
        per_shot_limit=per_shot_limit,
    )
    return traces[shot_id]


async def load_scene_execution_traces(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_ids: list[UUID],
    per_shot_limit: int = DEFAULT_PER_SHOT_LIMIT,
) -> dict[UUID, list[ShotExecutionTrace]]:
    """Trace lists for every Shot of a Scene, keyed by Shot id."""
    return await _load_traces(
        session,
        project_id=project_id,
        shot_ids=set(shot_ids),
        per_shot_limit=per_shot_limit,
    )
