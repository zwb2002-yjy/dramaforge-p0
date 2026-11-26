"""Check a production NodeRun against its approved plan before the first send."""

from __future__ import annotations

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import Shot
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import CompleteFilmDraftGeneration
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_inputs import require_complete_film_episode_input
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.plan_retirement import is_retired_film_plan, retired_film_plan
from app.director.planned_dispatch import planned_execution_expired, require_planned_execution
from app.execution.models import NodeRun
from app.production.film_port import require_film_first_frame
from app.production.planned_selection import PlannedTechnicalSelection, matches_planned_first_frame
from app.shared.errors import ConflictError, ValidationAppError


async def require_node_run_dispatch(session: AsyncSession, run: NodeRun) -> None:
    snapshot = run.input_snapshot or {}
    if snapshot.get("planned_execution") is not None:
        await require_planned_node_run(session, run)
        return
    prior_plans = await session.scalars(select(DirectorMasterRunPlan).join(
        DirectorBusinessFlowStepAttempt,
        DirectorBusinessFlowStepAttempt.plan_id == DirectorMasterRunPlan.id,
    ).where(
        DirectorMasterRunPlan.project_id == run.project_id,
        DirectorBusinessFlowStepAttempt.project_id == run.project_id,
        or_(
            DirectorBusinessFlowStepAttempt.node_run_id == run.id,
            DirectorBusinessFlowStepAttempt.receipt_ref["segments"][str(run.id)]
            .as_boolean().is_(True),
        ),
    ))
    if any(is_retired_film_plan(plan) for plan in prior_plans):
        raise retired_film_plan()


async def _require_current_first_frame(
    session: AsyncSession,
    *,
    scope: PlannedExecution,
    plan: DirectorMasterRunPlan,
    attempt: DirectorBusinessFlowStepAttempt,
    shot_id: UUID,
    shot_version: int,
    workbench: dict[str, object],
) -> None:
    from app.director.complete_film_plan import (
        CompleteFilmPlanInput,
        film_media_key,
    )

    film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
    number = attempt.input_snapshot.get("episode_number")
    key = attempt.input_snapshot.get("generation_key")
    episode = next((item for item in film.episodes if item.episode_number == number), None)
    if episode is None:
        raise planned_execution_expired()
    generation = next((slot for slot in episode.generations if slot.key == key), None)
    if generation is None:
        raise planned_execution_expired()
    if not isinstance(generation, CompleteFilmDraftGeneration) or generation.first_frame is None:
        return
    frame_key = film_media_key(episode.episode_number, generation.first_frame.generation_key)
    source = await session.scalar(
        select(DirectorBusinessFlowStepAttempt)
        .join(
            DirectorBusinessFlowInstance,
            DirectorBusinessFlowInstance.id == DirectorBusinessFlowStepAttempt.instance_id,
        )
        .join(
            DirectorBusinessFlowStep,
            DirectorBusinessFlowStep.id == DirectorBusinessFlowStepAttempt.step_id,
        )
        .where(
            DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
            DirectorBusinessFlowStepAttempt.plan_id == scope.plan_id,
            DirectorBusinessFlowInstance.flow_key == frame_key,
            DirectorBusinessFlowInstance.status == "succeeded",
            DirectorBusinessFlowStep.status == "succeeded",
            DirectorBusinessFlowStepAttempt.status == "succeeded",
            DirectorBusinessFlowStepAttempt.action_key == "complete_film.adopt_media",
        )
        .order_by(DirectorBusinessFlowStepAttempt.attempt_no.desc())
        .limit(1)
        .with_for_update(read=True, of=DirectorBusinessFlowStepAttempt)
    )
    if source is None or not source.receipt_ref:
        raise planned_execution_expired()
    try:
        reference, source_version = await require_film_first_frame(
            session,
            scope=scope,
            shot_id=shot_id,
            receipt=source.receipt_ref,
        )
    except ConflictError as error:
        # The provider submission marker has not been created. Adoption will
        # re-read the exact source and disclose any actionable review target.
        raise planned_execution_expired() from error
    if (
        shot_version < source_version
        or reference.artifact_id is None
        or reference.fingerprint is None
        or not matches_planned_first_frame(
            workbench,
            artifact_id=reference.artifact_id,
            artifact_hash=reference.fingerprint,
            mime_type=reference.mime_type,
        )
    ):
        raise planned_execution_expired()


async def require_planned_node_run(session: AsyncSession, run: NodeRun) -> None:
    """Match the one committed attempt receipt before starting a new dispatch."""
    from app.director.complete_film_plan import complete_film_story_matches

    snapshot = run.input_snapshot or {}
    try:
        scope = PlannedExecution.model_validate(snapshot.get("planned_execution"))
    except ValidationError as error:
        raise ValidationAppError(
            "任务缺少可验证的方案授权",
            details={"code": "PLANNED_EXECUTION_MISSING"},
        ) from error
    if scope.project_id != run.project_id or scope.actor_id != run.created_by:
        raise planned_execution_expired()
    plan = await require_planned_execution(session, scope)
    attempt = await session.scalar(
        select(DirectorBusinessFlowStepAttempt)
        .where(
            DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
            DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
            DirectorBusinessFlowStepAttempt.plan_id == scope.plan_id,
            DirectorBusinessFlowStepAttempt.plan_revision == scope.plan_revision,
            DirectorBusinessFlowStepAttempt.control_epoch == scope.control_epoch,
            DirectorBusinessFlowStepAttempt.command_key == scope.command_key,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if attempt is None or attempt.status not in {"succeeded", "waiting_execution", "running"}:
        raise planned_execution_expired()
    if attempt.node_run_id != run.id and (attempt.receipt_ref or {}).get("node_run_id") != str(
        run.id
    ):
        raise planned_execution_expired()

    if attempt.action_key == "complete_film.queue_export":
        story = (attempt.receipt_ref or {}).get("story")
        if not isinstance(story, dict) or not await complete_film_story_matches(
            session, project_id=scope.project_id, expected=story, lock=True,
        ):
            raise ConflictError(
                "成片任务所依据的剧本或镜头已变化",
                details={"code": "COMPLETE_FILM_INPUT_CHANGED"},
            )

    if attempt.action_key == "complete_film.generate_media":
        story = (attempt.receipt_ref or {}).get("story")
        if not isinstance(story, dict):
            raise planned_execution_expired()
        await require_complete_film_episode_input(session, plan=plan, story=story)
        planned = snapshot.get("workbench_plan")
        shot_id = snapshot.get("shot_id")
        if not isinstance(planned, dict) or not isinstance(shot_id, str):
            raise planned_execution_expired()
        shot_version = await session.scalar(
            select(Shot.version)
            .where(
                Shot.project_id == scope.project_id,
                Shot.id == UUID(shot_id),
            )
            .with_for_update(read=True)
        )
        if shot_version is None or shot_version != planned.get("expected_shot_version"):
            raise planned_execution_expired()
        await _require_current_first_frame(
            session,
            scope=scope,
            plan=plan,
            attempt=attempt,
            shot_id=UUID(shot_id),
            shot_version=shot_version,
            workbench=planned,
        )
    elif raw_selections := snapshot.get("technical_selections"):
        if not isinstance(raw_selections, list):
            raise planned_execution_expired()
        proofs = [(PlannedTechnicalSelection.model_validate(raw), raw) for raw in raw_selections]
        keys = {proof.execution.command_key for proof, _ in proofs}
        if len(keys) != len(proofs) or any(
            not scope.same_run(proof.execution) for proof, _ in proofs
        ):
            raise planned_execution_expired()
        evidence = await session.scalars(
            select(DirectorBusinessFlowStepAttempt)
            .where(
                DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
                DirectorBusinessFlowStepAttempt.command_key.in_(keys),
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.adopt_media",
                DirectorBusinessFlowStepAttempt.status == "succeeded",
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        live = {row.command_key: row for row in evidence}
        for proof, raw in proofs:
            row = live.get(proof.execution.command_key)
            if (
                row is None
                or row.plan_id != proof.execution.plan_id
                or row.control_epoch != proof.execution.control_epoch
                or (row.receipt_ref or {}).get("technical_selection") != raw
            ):
                raise planned_execution_expired()
