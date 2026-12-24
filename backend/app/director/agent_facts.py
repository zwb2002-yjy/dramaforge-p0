"""Bounded, thread-scoped projections of authoritative Director receipts."""

from __future__ import annotations

import re
from contextlib import suppress
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Select

from app.access.models import Project
from app.access.project_intent import ProjectIntent
from app.contracts.production_film import FilmClipTimingTarget, FilmGenerationKey
from app.director.business_flow_models import (
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRun
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.shared.errors import ConflictError, NotFoundError

_RECEIPT_IDS = frozenset(
    {
        "proposal_id",
        "script_document_id",
        "episode_id",
        "edit_session_id",
        "node_run_id",
        "export_id",
        "artifact_id",
        "subtitle_artifact_id",
    }
)
_RECEIPT_VERSIONS = frozenset({"episode_version", "timeline_version"})
_RECEIPT_HASHES = frozenset({"content_hash", "subtitle_content_hash", "timeline_hash"})
_SAFE_CODE = re.compile(r"[a-zA-Z0-9_.:-]{1,120}")
_GENERATION_KEY: TypeAdapter[str] = TypeAdapter(FilmGenerationKey)
_FILM_BLOCKING_STATES = ("waiting_user", "blocked", "failed")


class ProjectIntentFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    version: int
    name: str
    aspect_ratio: str
    target_platform: str
    intent: ProjectIntent


def project_intent_fact(project: Project) -> ProjectIntentFact:
    return ProjectIntentFact(
        project_id=project.id,
        version=project.version,
        name=project.name,
        aspect_ratio=project.aspect_ratio,
        target_platform=project.target_platform,
        intent=ProjectIntent.model_validate(project),
    )


class GoalStateFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    plan_id: UUID | None
    revision: int
    control_epoch: int
    status: str
    desired_state: str
    wait_reason: str | None
    confirmed_objective: str | None = None


def _code(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else None


def goal_state_fact(run: DirectorMasterRun) -> GoalStateFact:
    return GoalStateFact(
        master_run_id=run.id,
        plan_id=run.current_plan_id,
        revision=run.revision,
        control_epoch=run.control_epoch,
        status=run.status,
        desired_state=run.desired_state,
        wait_reason=_code(run.wait_reason),
        confirmed_objective=run.goal if run.current_plan_id is not None else None,
    )


async def read_goal_state(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    thread_id: UUID,
    run_id: UUID,
) -> GoalStateFact:
    return goal_state_fact(await _owned_goal(
        session, project_id=project_id, actor_id=actor_id, thread_id=thread_id, run_id=run_id,
    ))


async def _owned_goal(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, thread_id: UUID, run_id: UUID,
) -> DirectorMasterRun:
    run = await session.scalar(
        select(DirectorMasterRun)
        .where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.actor_id == actor_id,
            DirectorMasterRun.source_thread_id == thread_id,
        )
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise NotFoundError("Director goal is unavailable in this thread")
    return run


class LedgerFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[dict[str, JsonValue]]
    total: int
    omitted: int


class DirectorLedgerRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    thread_id: UUID
    project_version: int
    proposals: LedgerFact
    decisions: LedgerFact
    execution_receipts: LedgerFact


class GoalExecutionRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    master_run_id: UUID
    run_revision: int
    current_plan_id: UUID | None
    items: list[dict[str, JsonValue]]
    next_offset: int | None


def _ids(value: object) -> str | None:
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return None


def _receipt_summary(value: dict[str, object] | None) -> dict[str, JsonValue]:
    if value is None:
        return {}
    evidence: dict[str, JsonValue] = {}
    for key in _RECEIPT_IDS:
        if identity := _ids(value.get(key)):
            evidence[key] = identity
    for key in _RECEIPT_VERSIONS:
        version = value.get(key)
        if type(version) is int and version > 0:
            evidence[key] = version
    for key in _RECEIPT_HASHES:
        digest = value.get(key)
        if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
            evidence[key] = digest
    for key in ("shot_ids", "scene_ids"):
        content = value.get(key)
        if isinstance(content, list):
            evidence[key] = [identity for item in content[:8] if (identity := _ids(item))]
            evidence[f"{key}_omitted"] = max(0, len(content) - 8)
    return evidence


def _attempt_summary(row: DirectorBusinessFlowStepAttempt) -> dict[str, JsonValue]:
    return {
        "master_run_id": str(row.supervisor_run_id),
        "plan_id": str(row.plan_id),
        "attempt_id": str(row.id),
        "revision": row.revision,
        "plan_revision": row.plan_revision,
        "control_epoch": row.control_epoch,
        "action": _code(row.action_key),
        "status": row.status,
        "error_code": _code(row.error_code),
        "unresolved_external": row.unresolved_external,
        "node_run_id": str(row.node_run_id) if row.node_run_id else None,
        "receipt": _receipt_summary(row.receipt_ref),
    }


def _film_blocker(
    row: DirectorBusinessFlowStepAttempt, step: DirectorBusinessFlowStep,
) -> dict[str, JsonValue]:
    """Expose decision-relevant facts, never the receipt's raw payload or authority."""
    receipt = row.receipt_ref or {}
    wait = _code(step.wait_reason)
    code = _code(receipt.get("code")) or _code(row.error_code) or wait
    blocker: dict[str, JsonValue] = {
        "step_key": _code(step.step_key), "status": step.status,
        "wait_reason": wait, "code": code,
    }
    if (
        row.unresolved_external or row.status == "unknown_submission"
        or wait == "unknown_submission" or code == "PROVIDER_SUBMISSION_UNKNOWN"
    ):
        blocker["next_step"] = "check_original_submission_do_not_resubmit"
        if original := _ids(receipt.get("node_run_id")):
            blocker["original_node_run_id"] = original
        return blocker
    if (
        step.step_key == "adopt_media" and code == "PROVIDER_MEDIA_DOWNLOAD_FAILED"
        and isinstance(download := receipt.get("download_recovery"), dict)
        and (original := _ids(download.get("node_run_id")))
    ):
        blocker.update(next_step="recover_original_download_only", original_node_run_id=original)
        return blocker
    if (
        step.step_key == "save_edit" and code == "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
        and isinstance(timing := receipt.get("voice_duration_mismatch"), dict)
    ):
        voice, clip = timing.get("voice_duration_seconds"), timing.get("clip_duration_seconds")
        if (
            isinstance(voice, (int, float)) and not isinstance(voice, bool)
            and isinstance(clip, (int, float)) and not isinstance(clip, bool)
            and 0 < clip < voice < float("inf")
        ):
            blocker["voice_duration_mismatch"] = {
                "voice_duration_seconds": voice, "clip_duration_seconds": clip,
            }
            try:
                target = FilmClipTimingTarget.model_validate(receipt.get("clip_timing_target"))
            except ValidationError:
                # Older receipts identify the episode but not a specific clip.
                pass
            else:
                blocker["clip_timing_target"] = target.model_dump(mode="json")
                blocker["next_step"] = (
                    "preview_clip_timing_with_existing_shot_voice"
                    if target.audio_kind == "shot_voice"
                    else "review_fixed_narration_scope_before_changes"
                )
                return blocker
    blocker["next_step"] = "inspect_exact_step_before_proposing_changes"
    return blocker


def _goal_attempt_summary(
    row: DirectorBusinessFlowStepAttempt, *, current_plan_id: UUID | None,
    step: DirectorBusinessFlowStep | None, active_blocker: bool | None,
) -> dict[str, JsonValue]:
    episode = row.input_snapshot.get("episode_number")
    receipt = row.receipt_ref or {}
    summary: dict[str, JsonValue] = {
        **_attempt_summary(row),
        "instance_id": str(row.instance_id),
        "episode_number": episode if type(episode) is int and episode > 0 else None,
        "receipt_code": _code(receipt.get("code")),
    }
    if row.action_key.startswith("complete_film."):
        summary["current_plan"] = row.plan_id == current_plan_id
        if (key := row.input_snapshot.get("generation_key")) is not None:
            with suppress(ValidationError):
                summary["generation_key"] = _GENERATION_KEY.validate_python(key, strict=True)
        if (
            active_blocker and step is not None
            and row.action_key == f"complete_film.{step.step_key}"
        ):
            summary["current_blocker"] = _film_blocker(row, step)
    if isinstance(target := receipt.get("review_target"), dict):
        shot_id = _ids(target.get("shot_id"))
        artifact_id = _ids(target.get("artifact_id"))
        stage = _code(target.get("stage"))
        if shot_id and artifact_id and stage in {"image_keyframe", "video"}:
            summary["review_target"] = {
                "shot_id": shot_id, "artifact_id": artifact_id, "stage": stage,
                "review_node_run_id": _ids(target.get("review_node_run_id")),
                "reason": _code(target.get("reason")),
            }
    if isinstance(proof := receipt.get("technical_selection"), dict):
        summary["review_evidence"] = {
            "review_node_run_id": _ids(proof.get("review_node_run_id")),
            "review_artifact_id": _ids(proof.get("review_artifact_id")),
            "human_review_decision_id": _ids(proof.get("human_review_decision_id")),
            "selection_origin": _code(proof.get("selection_origin")),
            "machine_result": _code(proof.get("machine_result")),
        }
    return summary


def _thread_attempts(
    *, project_id: UUID, actor_id: UUID, thread_id: UUID,
) -> Select[tuple[DirectorBusinessFlowStepAttempt]]:
    attempt = DirectorBusinessFlowStepAttempt
    return (
        select(attempt)
        .join(DirectorMasterRun, DirectorMasterRun.id == attempt.supervisor_run_id)
        .where(
            attempt.project_id == project_id,
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.actor_id == actor_id,
            DirectorMasterRun.source_thread_id == thread_id,
        )
    )


async def has_execution_artifact_receipt(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, thread_id: UUID,
) -> bool:
    """Check the full scoped history for artifact evidence before preparing a method."""
    attempt = DirectorBusinessFlowStepAttempt
    query = _thread_attempts(project_id=project_id, actor_id=actor_id, thread_id=thread_id).where(
        attempt.status == "succeeded",
        or_(
            attempt.receipt_ref["artifact_id"].as_string().is_not(None),
            attempt.receipt_ref["subtitle_artifact_id"].as_string().is_not(None),
        ),
    )
    return bool(await session.scalar(select(query.exists())))


async def read_goal_execution(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor_id: UUID,
    thread_id: UUID,
    run_id: UUID,
    delivery_only: bool,
    limit: int,
    offset: int,
) -> GoalExecutionRead:
    """Read actual attempts with their original plan and receipt identities."""
    run = await _owned_goal(
        session, project_id=project_id, actor_id=actor_id, thread_id=thread_id, run_id=run_id,
    )
    attempt, step = DirectorBusinessFlowStepAttempt, DirectorBusinessFlowStep
    goal = DirectorMasterRun
    newer = aliased(DirectorBusinessFlowStepAttempt)
    latest = ~select(newer.id).where(
        newer.project_id == attempt.project_id, newer.step_id == attempt.step_id,
        newer.attempt_no > attempt.attempt_no,
    ).correlate(attempt).exists()
    current_blocker = and_(
        false() if delivery_only else goal.status.in_(("waiting", "running", "paused")),
        attempt.plan_id == goal.current_plan_id, latest,
        attempt.action_key.startswith("complete_film.", autoescape=True),
        or_(
            step.status.in_(_FILM_BLOCKING_STATES), step.wait_reason == "unknown_submission",
            attempt.unresolved_external.is_(True),
        ),
        or_(
            attempt.status == step.status,
            and_(attempt.status == "unknown_submission", step.status == "waiting_execution"),
        ),
    )
    query = select(attempt, step, current_blocker, goal.current_plan_id, goal.revision).join(
        goal, and_(
            goal.id == attempt.supervisor_run_id, goal.project_id == attempt.project_id,
            goal.actor_id == actor_id, goal.source_thread_id == thread_id,
        ),
    ).outerjoin(
        step, and_(
            step.id == attempt.step_id, step.instance_id == attempt.instance_id,
            step.project_id == attempt.project_id, step.supervisor_run_id == run.id,
            step.plan_id == attempt.plan_id, step.plan_revision == attempt.plan_revision,
        ),
    ).where(attempt.project_id == project_id, attempt.supervisor_run_id == run.id)
    if delivery_only:
        query = query.where(attempt.action_key == "complete_film.deliver")
    else:
        # Prioritize the current blockers, not a newer timestamp on a retired receipt.
        # Coalesce the missing-step case so PostgreSQL's NULLS FIRST cannot promote it.
        query = query.order_by(func.coalesce(current_blocker, false()).desc())
    rows = (await session.execute(query.order_by(
        attempt.updated_at.desc(), attempt.id.desc(),
    ).offset(offset).limit(limit + 1))).all()
    # Labels and the reported active plan must come from the same DB snapshot.
    current_plan_id, run_revision = (
        (rows[0][3], rows[0][4]) if rows else (run.current_plan_id, run.revision)
    )
    return GoalExecutionRead(
        master_run_id=run.id,
        run_revision=run_revision,
        current_plan_id=current_plan_id,
        items=[
            _goal_attempt_summary(
                row, current_plan_id=current_plan_id, step=record, active_blocker=active,
            )
            for row, record, active, _, _ in rows[:limit]
        ],
        next_offset=offset + limit if len(rows) > limit else None,
    )


async def read_director_ledger(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    thread_id: UUID,
    limit: int = 6,
) -> DirectorLedgerRead:
    """Read metadata only. Raw requests, tool output, source bodies and credentials are omitted."""
    proposals = (
        DirectorProposal.project_id == project.id,
        DirectorProposal.thread_id == thread_id,
        DirectorProposal.created_by == actor_id,
    )
    items = (
        select(
            DirectorProposalItem.id,
            DirectorProposalItem.proposal_id,
            DirectorProposalItem.command,
            DirectorProposalItem.status,
            DirectorProposalItem.expected_target_version,
        )
        .join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id)
        .where(
            *proposals,
            DirectorProposalItem.project_id == project.id,
        )
    )

    async def proposal_items(*, pending: bool) -> LedgerFact:
        selected = items.where(
            DirectorProposalItem.status == "pending"
            if pending
            else DirectorProposalItem.status != "pending"
        )
        total = int(
            await session.scalar(select(func.count()).select_from(selected.subquery())) or 0
        )
        rows = (
            await session.execute(
                selected.order_by(
                    (
                        DirectorProposalItem.created_at
                        if pending
                        else DirectorProposalItem.decided_at
                    ).desc(),
                    DirectorProposalItem.id.desc(),
                ).limit(limit)
            )
        ).all()
        return LedgerFact(
            items=[
                {
                    "item_id": str(row.id),
                    "proposal_id": str(row.proposal_id),
                    "command": _code(row.command),
                    "status": row.status,
                    "expected_target_version": row.expected_target_version,
                }
                for row in rows
            ],
            total=total,
            omitted=total - len(rows),
        )

    attempts = _thread_attempts(
        project_id=project.id, actor_id=actor_id, thread_id=thread_id,
    )
    total = int(await session.scalar(select(func.count()).select_from(attempts.subquery())) or 0)
    rows = list(
        await session.scalars(
            attempts.order_by(
                DirectorBusinessFlowStepAttempt.updated_at.desc(),
                DirectorBusinessFlowStepAttempt.id.desc(),
            ).limit(limit)
        )
    )
    results = [_attempt_summary(row) for row in rows]
    return DirectorLedgerRead(
        project_id=project.id,
        thread_id=thread_id,
        project_version=project.version,
        proposals=await proposal_items(pending=True),
        decisions=await proposal_items(pending=False),
        execution_receipts=LedgerFact(items=results, total=total, omitted=total - len(rows)),
    )


def goal_allows_text(run: DirectorMasterRun, *, discussion: bool) -> bool:
    if discussion and run.desired_state == "pause":
        return run.status == "paused"
    return run.desired_state == "run" and run.status in {"planning", "waiting", "running"}


def master_run_basis(run: DirectorMasterRun) -> dict[str, object]:
    return {
        "run_id": str(run.id),
        "control_epoch": run.control_epoch,
        "plan_id": str(run.current_plan_id) if run.current_plan_id is not None else None,
    }


def stale_question() -> ConflictError:
    return ConflictError(
        "问题或当前对象已变化，请查看最新对话。",
        details={"code": "DIRECTOR_QUESTION_STALE", "request_accepted": False},
    )
