"""Check a production NodeRun against its approved plan before the first send."""

from __future__ import annotations

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import Shot
from app.contracts.delivered_film import DELIVERED_RENDER_MEDIA, DELIVERED_TECHNICAL_SELECTIONS
from app.contracts.director_shot_batch import SHOT_BATCH_ACTION, SHOT_BATCH_SCHEMA
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmNarrationGeneration,
    PlannedMediaSourceProof,
)
from app.director.agent_sources import freeze_media_context_sources, read_source_basis
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_inputs import require_complete_film_episode_input
from app.director.delivered_film import (
    delivered_film_input,
    delivered_first_frame,
    delivered_render_media,
    retained_film_deliveries,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.plan_retirement import is_retired_film_plan, retired_film_plan
from app.director.planned_dispatch import planned_execution_expired, require_planned_execution
from app.director.shot_batch_plan import match_frozen_batch_shot
from app.execution.models import NodeRun
from app.production.film_port import require_delivered_first_frame, require_film_first_frame
from app.production.planned_selection import PlannedTechnicalSelection, matches_planned_first_frame
from app.production.private_edit_provenance import (
    approved_formal_reuse_grants,
    check_private_render_grants,
    private_grants,
)
from app.production.series_delivery import (
    read_original_film_delivery,
    require_delivered_render_media,
)
from app.production.workbench_execution import workbench_request_hash
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
    media_execution_hash,
    production_source_error,
)
from app.workers.render_context import require_manual_render_sources, require_planned_render_sources


async def require_node_run_dispatch(
    session: AsyncSession, run: NodeRun,
) -> PlannedMediaSourceProof | None:
    snapshot = run.input_snapshot or {}
    if snapshot.get("planned_execution") is not None:
        return await require_planned_node_run(session, run)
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
    if snapshot.get("node_key") in {"final_film_assembly", "edit_session_render"}:
        await require_manual_render_sources(session, run)
    return None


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
    if not isinstance(generation, CompleteFilmDraftGeneration):
        return
    paired = generation.last_frame is not None
    if paired != (workbench.get("ui_mode_id") == "first_last_frame"):
        raise planned_execution_expired()
    if generation.first_frame is None:
        return
    if paired:
        facts = plan.plan_data.get("generation_facts")
        try:
            approved = CompleteFilmGenerationFacts.model_validate(
                facts.get(film_media_key(episode.episode_number, generation.key))
                if isinstance(facts, dict) else None,
            ).reference_scope
        except ValidationError as exc:
            raise planned_execution_expired() from exc
        if (
            approved is None or approved.last_frame is None
            or approved.generation_key != generation.first_frame.generation_key
            or approved.source != generation.first_frame.source
            or approved.last_frame.shot_id != shot_id
            or approved.last_frame.selection != generation.last_frame
        ):
            raise planned_execution_expired()
    if original := delivered_first_frame(
        delivered_film_input(plan.plan_data), episode_number=episode.episode_number,
        generation=generation,
    ):
        reference, source_version = await require_delivered_first_frame(
            session, project_id=scope.project_id, actor_id=scope.actor_id, shot_id=shot_id,
            binding=original,
        )
        if (
            shot_version < source_version or reference.artifact_id is None
            or reference.fingerprint is None or not matches_planned_first_frame(
                workbench, artifact_id=reference.artifact_id, artifact_hash=reference.fingerprint,
                mime_type=reference.mime_type, allow_saved_last_frame=paired,
            )
        ):
            raise planned_execution_expired()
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
            mime_type=reference.mime_type, allow_saved_last_frame=paired,
        )
    ):
        raise planned_execution_expired()


async def _planned_media_source_proof(
    session: AsyncSession, *, run: NodeRun, scope: PlannedExecution, plan: DirectorMasterRunPlan,
    attempt: DirectorBusinessFlowStepAttempt,
) -> PlannedMediaSourceProof:
    from app.director.complete_film_plan import film_media_key

    number = attempt.input_snapshot.get("episode_number")
    key = attempt.input_snapshot.get("generation_key")
    facts = plan.plan_data.get("generation_facts")
    if type(number) is not int or not isinstance(key, str) or not isinstance(facts, dict):
        raise planned_execution_expired()
    source_basis = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
    try:
        generation = CompleteFilmGenerationFacts.model_validate(
            facts.get(film_media_key(number, key)),
        )
    except ValidationError as exc:
        raise production_source_error() from exc
    if source_basis.has_sources != bool(generation.context_sources):
        raise production_source_error()
    async def recheck() -> None:
        tail = generation.reference_scope.last_frame if generation.reference_scope else None
        if not (source_basis.has_sources or generation.pinned_image_references or tail):
            return
        project = await session.get(Project, scope.project_id)
        if tail is not None:
            from app.production.film_frame_references import (
                matches_film_last_frame,
                require_frozen_film_last_frame,
            )

            workbench = run.input_snapshot.get("workbench_plan")
            if (
                project is None or run.input_snapshot.get("shot_id") != str(tail.shot_id)
                or not matches_film_last_frame(workbench, tail)
            ):
                raise planned_execution_expired()
            await require_frozen_film_last_frame(
                session, project=project, actor_id=scope.actor_id, shot_id=tail.shot_id,
                model_binding_id=generation.binding_id, expected=tail, egress=generation.egress,
            )
        if generation.pinned_image_references:
            from app.production.film_image_references import (
                matches_film_image_references,
                require_frozen_film_image_references,
            )

            workbench = run.input_snapshot.get("workbench_plan")
            if project is None or not isinstance(workbench, dict) or (
                not matches_film_image_references(workbench, generation.pinned_image_references)
                or workbench.get("egress") != generation.egress.model_dump(mode="json")
            ):
                raise planned_execution_expired()
            await require_frozen_film_image_references(
                session, project=project, actor_id=scope.actor_id,
                expected=generation.pinned_image_references,
            )
        if not source_basis.has_sources:
            return
        thread_id = await session.scalar(select(DirectorMasterRun.source_thread_id).where(
            DirectorMasterRun.id == scope.master_run_id,
            DirectorMasterRun.project_id == scope.project_id,
            DirectorMasterRun.workspace_id == scope.workspace_id,
            DirectorMasterRun.actor_id == scope.actor_id,
        ))
        if project is None or thread_id is None:
            raise planned_execution_expired()
        current = await freeze_media_context_sources(
            session, basis=source_basis, project=project, actor_id=scope.actor_id,
            thread_id=thread_id,
        )
        if current != generation.context_sources:
            raise ValidationAppError(
                "成片上下文来源的媒体许可已变化",
                details={"code": "SOURCE_USE_BLOCKED"},
            )

    return PlannedMediaSourceProof(
        scope=scope, node_run_id=run.id, episode_number=number, generation_key=key,
        source_basis_hash=media_execution_hash(source_basis.model_dump(mode="json")),
        generation=generation, recheck=recheck,
    )


async def require_planned_node_run(
    session: AsyncSession, run: NodeRun,
) -> PlannedMediaSourceProof | None:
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

    if plan.schema_version == SHOT_BATCH_SCHEMA or attempt.action_key == SHOT_BATCH_ACTION:
        if plan.schema_version != SHOT_BATCH_SCHEMA or attempt.action_key != SHOT_BATCH_ACTION:
            raise planned_execution_expired()
        selected = match_frozen_batch_shot(plan, attempt.scope_entity_id)
        if selected is None or (
            attempt.scope_type != "shot" or snapshot.get("shot_id") != str(selected.shot_id)
            or snapshot.get("stage") != selected.command.stage
            or snapshot.get("plan_fingerprint") != selected.command.plan_fingerprint
            or snapshot.get("confirmed_compiler_wire_fingerprint")
            != selected.command.compiler_wire_fingerprint
            or snapshot.get("workbench_request_hash")
            != workbench_request_hash(selected.command.model_dump(mode="json"))
        ):
            raise planned_execution_expired()
        version = await session.scalar(select(Shot.version).where(
            Shot.id == selected.shot_id, Shot.project_id == scope.project_id,
        ).with_for_update(read=True))
        if version != selected.command.expected_shot_version:
            raise planned_execution_expired()
        return None

    if attempt.action_key == "complete_film.queue_export":
        story = (attempt.receipt_ref or {}).get("story")
        if not isinstance(story, dict) or not await complete_film_story_matches(
            session, project_id=scope.project_id, expected=story, lock=True,
        ):
            raise ConflictError(
                "成片任务所依据的剧本或镜头已变化",
                details={"code": "COMPLETE_FILM_INPUT_CHANGED"},
            )
        episode_number = story.get("episode_number")
        if type(episode_number) is not int:
            raise planned_execution_expired()
        # A fork's original cut is not a destination or a source-authorization grant.
        # Recheck its exact scope/version before dispatching the separately approved cut.
        from app.director.complete_film_plan import CompleteFilmPlanInput
        from app.editing.adapter import EditingAdapter

        selected_film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
        episode = next((item for item in selected_film.episodes
                        if item.episode_number == episode_number), None)
        if episode is None:
            raise planned_execution_expired()
        if episode.fork_edit_from is not None:
            await EditingAdapter(session).require_fork_source(
                project_id=scope.project_id, episode_id=UUID(str(story["episode_id"])),
                edit_session_id=episode.fork_edit_from.edit_session_id,
                timeline_version=episode.fork_edit_from.timeline_version,
                expected_timeline_hash=episode.fork_edit_from.timeline_hash,
            )
            saved = attempt.receipt_ref or {}
            if (
                saved.get("edit_session_id") != snapshot.get("edit_session_id")
                or saved.get("edit_session_id") == str(episode.fork_edit_from.edit_session_id)
                or saved.get("fork_edit_from") != episode.fork_edit_from.model_dump(mode="json")
            ):
                raise planned_execution_expired()
        timelines = plan.plan_data.get("timelines")
        approved = timelines.get(str(episode_number)) if isinstance(timelines, dict) else None
        if not isinstance(approved, dict):
            raise planned_execution_expired()
        formal = tuple(
            grant for grant in private_grants(snapshot.get("private_source_grants", []))
            if grant.formal_shot is not None
        )
        if formal != approved_formal_reuse_grants(approved):
            raise planned_execution_expired()
        if formal:
            await check_private_render_grants(session, scope.project_id, list(formal))
        original_media = delivered_render_media(plan.plan_data, episode_number)
        if original_media is not None:
            # Distinct name: the adopt_media branch below binds ``proofs`` to a
            # list of (selection, raw) pairs and mypy narrows per scope.
            delivered_proofs = await require_delivered_render_media(
                session, project_id=scope.project_id, actor_id=scope.actor_id, media=original_media,
            )
            if (
                snapshot.get(DELIVERED_RENDER_MEDIA) != original_media.model_dump(mode="json")
                or snapshot.get(DELIVERED_TECHNICAL_SELECTIONS)
                != [proof.model_dump(mode="json") for proof in delivered_proofs]
            ):
                raise planned_execution_expired()
        elif DELIVERED_RENDER_MEDIA in snapshot or DELIVERED_TECHNICAL_SELECTIONS in snapshot:
            raise planned_execution_expired()
        for retained in retained_film_deliveries(plan.plan_data).values():
            await read_original_film_delivery(
                session, project_id=scope.project_id, evidence=retained, require_current_use=True,
            )
        await require_planned_render_sources(
            session, run, scope=scope, plan=plan, episode_number=episode_number,
        )
        from app.production.film_voice import read_film_voice_selection, require_film_voice

        raw_voices = snapshot.get("voice_selections", [])
        if not isinstance(raw_voices, list):
            raise planned_execution_expired()
        for raw_voice in raw_voices:
            voice = read_film_voice_selection(raw_voice)
            receipt = await session.scalar(select(
                DirectorBusinessFlowStepAttempt.receipt_ref,
            ).where(
                DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
                DirectorBusinessFlowStepAttempt.command_key == voice.execution.command_key,
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.adopt_media",
                DirectorBusinessFlowStepAttempt.status == "succeeded",
            ).with_for_update(read=True))
            if not scope.same_run(voice.execution) or not isinstance(receipt, dict) or (
                receipt.get("voice_selection") != raw_voice
            ):
                raise planned_execution_expired()
            await require_film_voice(session, voice)

    if attempt.action_key == "complete_film.generate_media":
        story = (attempt.receipt_ref or {}).get("story")
        if not isinstance(story, dict):
            raise planned_execution_expired()
        await require_complete_film_episode_input(session, plan=plan, story=story)
        if snapshot.get("node_key") == "voice":
            from app.contracts.production_film import CompleteFilmDraftGeneration
            from app.director.complete_film_plan import CompleteFilmPlanInput, film_media_key
            from app.production.film_voice import (
                preview_film_voice,
                require_film_narration_dispatch,
            )

            film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
            number = attempt.input_snapshot.get("episode_number")
            key = attempt.input_snapshot.get("generation_key")
            generation = next((command for episode in film.episodes
                               if episode.episode_number == number
                               for command in episode.generations if command.key == key), None)
            project = await session.get(Project, scope.project_id)
            if isinstance(generation, CompleteFilmNarrationGeneration):
                receipt = attempt.receipt_ref
                if project is None or not isinstance(receipt, dict):
                    raise planned_execution_expired()
                proof = await _planned_media_source_proof(
                    session, run=run, scope=scope, plan=plan, attempt=attempt,
                )
                await require_film_narration_dispatch(
                    session, project=project, run=run, generation=generation,
                    facts=proof.generation, story=story, receipt=receipt,
                )
                await proof.recheck()
                return proof
            raw_shot = snapshot.get("shot_id")
            if not isinstance(raw_shot, str) or "narration_target" in snapshot:
                raise planned_execution_expired()
            shot = await session.scalar(select(Shot).where(
                Shot.project_id == scope.project_id,
                Shot.id == UUID(raw_shot),
            ).with_for_update(read=True))
            if (
                not isinstance(generation, CompleteFilmDraftGeneration)
                or generation.execution.stage != "voice" or shot is None or project is None
                or shot.version != snapshot.get("input_shot_version")
                or shot.dialogue.strip() != generation.execution.prompt
                or snapshot.get("film_generation") != generation.model_dump(mode="json")
                or type(number) is not int or not isinstance(key, str)
            ):
                raise planned_execution_expired()
            generation_facts = plan.plan_data.get("generation_facts")
            if not isinstance(generation_facts, dict):
                raise planned_execution_expired()
            frozen = CompleteFilmGenerationFacts.model_validate(
                generation_facts[film_media_key(number, key)],
            )
            current = await preview_film_voice(
                session, project=project, generation=generation, shot_id=shot.id,
                exclude_node_run_id=run.id,
            )
            if current != frozen.model_copy(update={"context_sources": ()}) or (
                current.voice_execution is None
                or snapshot.get("voice_execution") != (
                    current.voice_execution.model_dump(mode="json")
                )
                or snapshot.get("egress") != current.egress.model_dump(mode="json")
            ):
                raise planned_execution_expired()
            source_proof = await _planned_media_source_proof(
                session, run=run, scope=scope, plan=plan, attempt=attempt,
            )
            await source_proof.recheck()
            return source_proof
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
        return await _planned_media_source_proof(
            session, run=run, scope=scope, plan=plan, attempt=attempt,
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
        for selection, raw in proofs:
            row = live.get(selection.execution.command_key)
            if (
                row is None
                or row.plan_id != selection.execution.plan_id
                or row.control_epoch != selection.execution.control_epoch
                or (row.receipt_ref or {}).get("technical_selection") != raw
            ):
                raise planned_execution_expired()
    return None
