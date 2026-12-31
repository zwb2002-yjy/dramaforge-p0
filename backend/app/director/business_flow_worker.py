"""Worker-side BusinessFlow advancement through the controlled tool registry.

The worker is the only driver of flow steps: it resolves the persisted project
scope, adopts one non-terminal instance and executes dependency-ready steps via
the existing ``ToolExecutor`` allowlist. It never creates a Turn, a NodeRun or a
Provider operation on its own, and it never replays a lost attempt.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.access.work_scopes import resolve_business_flow_scope
from app.config import Settings
from app.contracts.director_model_tools import ModelToolsPort
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import FilmClipTimingTarget, ProductionFilmPort
from app.director.agent_tools import ToolContext, ToolExecutor, ToolRegistry
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.business_flows import (
    SHOT_BATCH_PRODUCTION_V1,
    BusinessFlowDefinitionRegistry,
    BusinessFlowService,
    DomainFlowObservation,
    FlowActionError,
)
from app.director.complete_film_inputs import (
    require_complete_film_episode_input,
    require_complete_film_inputs,
)
from app.director.complete_film_plan import (
    COMPLETE_FILM_DEFINITIONS,
    STORY_FLOW_KEY,
    CompleteFilmReviewTarget,
    FilmReceipts,
    film_media_key,
    require_film_production,
)
from app.director.complete_film_plan import SCHEMA_VERSION as COMPLETE_FILM_SCHEMA
from app.director.fixed_file_flows import lock_file_run
from app.director.goal_limits import require_production_capacity
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.plan_retirement import RETIRED_FILM_DEFINITIONS
from app.director.shot_batch_worker import advance_shot_batch
from app.shared.errors import AppError

ACTION_DEADLINE_SECONDS = 60
_STALE_SCOPE_CODES = frozenset({
    "PLANNED_EXECUTION_STALE", "COMPLETE_FILM_PLAN_STALE", "COMPLETE_FILM_INPUT_CHANGED",
    "FLOW_PRODUCTION_LIMIT", "PLAN_FINGERPRINT_MISMATCH", "COMPILER_WIRE_CONFIRMATION_REQUIRED",
    "COMPLETE_FILM_VOICE_DURATION_MISMATCH", "FILM_EDIT_FORK_STALE",
})


class CompleteFilmStep(Protocol):
    async def __call__(
        self, session: AsyncSession, *, actor: User, project: Project,
        plan: DirectorMasterRunPlan, control_epoch: int, step_key: str,
        receipts: dict[str, dict[str, object]], command_key: str,
        episode_number: int | None, generation_key: str | None,
    ) -> dict[str, object] | None: ...


class ToolFlowActionExecutor:
    """Executes flow actions through the fixed controlled tool allowlist."""

    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        *,
        actor_id: UUID,
        workspace_id: UUID,
        project_id: UUID,
        model_tools: ModelToolsPort | None = None,
    ) -> None:
        # Flows may declare read-only model contract tools (capabilities/compile
        # preview); they never submit a Provider operation, so the registry
        # exposes them and the frozen definition still decides which are used.
        self._executor = ToolExecutor(
            factory, ToolRegistry(include_model_tools=model_tools is not None),
            model_tools=model_tools,
        )
        self._actor_id = actor_id
        self._workspace_id = workspace_id
        self._project_id = project_id

    async def execute(
        self,
        *,
        action_key: str,
        arguments: Mapping[str, object],
        call_id: str,
        scope_type: str,
        scope_entity_id: UUID,
        attempt_id: UUID,
        thread_id: UUID | None,
    ) -> dict[str, object]:
        context = ToolContext(
            actor_id=self._actor_id,
            workspace_id=self._workspace_id,
            project_id=self._project_id,
            # A flow action has no Director Turn; the attempt is its audit identity
            # and the origin thread (when the plan came from a Turn) is preserved.
            turn_id=attempt_id,
            thread_id=thread_id or attempt_id,
            scope_type=scope_type,  # type: ignore[arg-type]
            scope_entity_id=scope_entity_id,
            expected_versions={},
            deadline=datetime.now(UTC) + timedelta(seconds=ACTION_DEADLINE_SECONDS),
        )
        try:
            result = await self._executor.execute(
                name=action_key,
                arguments=dict(arguments),
                call_id=call_id,
                context=context,
            )
        except AppError as exc:
            raise FlowActionError(exc.code or "FLOW_ACTION_FAILED") from exc
        except Exception as exc:  # noqa: BLE001 - a flow action never leaks internals
            raise FlowActionError("FLOW_ACTION_FAILED") from exc
        return result.model_dump(mode="json")


async def _advance_complete_film(
    session: AsyncSession, *, actor: User, project: Project, service: BusinessFlowService,
    instance: DirectorBusinessFlowInstance, execute_step: CompleteFilmStep,
    film_production: ProductionFilmPort | None = None,
) -> DirectorBusinessFlowInstance:
    await session.scalar(
        select(Project).where(Project.id == project.id)
        .with_for_update().execution_options(populate_existing=True)
    )
    run = await lock_file_run(session, instance)
    await session.refresh(instance)
    supervisor = MasterRunService(session, actor=actor, project=project)
    if (
        run.actor_id != actor.id or run.current_plan_id != instance.plan_id
        or run.status not in {"waiting", "running"} or run.desired_state != "run"
        or instance.status in {"succeeded", "failed", "cancelled"}
    ):
        return instance
    plan = await supervisor.confirmed_complete_film(run)
    if plan is None or plan.schema_version != COMPLETE_FILM_SCHEMA:
        return instance
    predecessors = await service.complete_film_predecessors(plan, instance)
    if predecessors is None:
        return instance
    # One transaction per step. The commit makes any accepted domain operation
    # and its precise receipt durable together and releases the pause fence.
    ready = await service.ready_steps(instance)
    step = ready[0] if ready else next((
        row for _, row, attempt in await service.complete_film_steps(plan, instance_id=instance.id)
        if row.step_key == "adopt_media" and (
            row.status in {"ready", "waiting_execution"}
            or row.status == "waiting_user" and attempt is not None
            and (attempt.receipt_ref or {}).get("review_target") is not None
        )
    ), None)
    if step is None:
        return instance
    latest = await service.latest_domain_attempt(step)
    advanced_epoch = latest is not None and latest.control_epoch != run.control_epoch
    if latest is not None and advanced_epoch and latest.status in {
        "waiting_user", "waiting_execution",
    }:
        latest.status = "cancelled"
        latest.revision += 1
        latest.updated_at = datetime.now(UTC)
        await session.flush()
    attempt_no = (
        1 if latest is None else latest.attempt_no + int(step.status == "pending" or advanced_epoch)
    )
    receipts = await service.complete_film_receipts(instance.id)
    episode_number = cast(int | None, instance.input_data.get("episode_number"))
    generation_key = cast(str | None, instance.input_data.get("generation_key"))
    if episode_number is not None:
        story = predecessors[STORY_FLOW_KEY]["apply_story"]
        receipts["apply_story"] = cast(dict[str, dict[str, object]], story["episodes"])[
            str(episode_number)
        ]
        prefix = film_media_key(episode_number, "")
        for key, prior in predecessors.items():
            if key.startswith(prefix) and "adopt_media" in prior:
                receipts[f"adopt_media:{key.removeprefix(prefix)}"] = prior["adopt_media"]
    carried = cast(FilmReceipts, plan.plan_data["carried_receipts"]).get(instance.flow_key, {})
    for key, target in (("apply_story", "prior_story"), ("save_edit", "prior_edit")):
        if key in carried:
            receipts[target] = carried[key]
    can_retain = attempt_no == 1 and (
        step.step_key in {"generate_media", "adopt_media"}
        or "queue_export" in carried and step.step_key in {"save_edit", "queue_export"}
    )
    retained = carried.get(step.step_key) if can_retain else None
    receipt: dict[str, object] | None
    try:
        async with session.begin_nested():
            if retained is not None:
                await require_complete_film_inputs(
                    session, project_id=project.id, project_version=project.version,
                    expected=plan.plan_data["input_versions"],
                )
                if episode_number is not None:
                    await require_complete_film_episode_input(
                        session, plan=plan, story=receipts["apply_story"],
                    )
                if step.step_key == "adopt_media":
                    await require_film_production(film_production).require_selection(
                        cast(dict[str, object], retained.get("technical_selection")
                             or retained["voice_selection"]),
                    )
                receipt = {**retained, "retained": True}
            else:
                if step.step_key == "generate_media":
                    await require_production_capacity(session, run=run, plan=plan, additional=1)
                receipt = await execute_step(
                    session, actor=actor, project=project, plan=plan,
                    control_epoch=run.control_epoch,
                    step_key=step.step_key, receipts=receipts,
                    command_key=f"flow:{step.id}:{attempt_no}",
                    episode_number=episode_number, generation_key=generation_key,
                )
    except AppError as exc:
        code = str(exc.details.get("code") or exc.code or "COMPLETE_FILM_STEP_FAILED")
        generated = receipts.get("generate_media", {})
        retry_unsent = (
            step.step_key == "adopt_media" and code == "PLANNED_EXECUTION_STALE"
            and generated.get("node_run_id") is not None
            and await service.generation_did_not_start(UUID(str(generated["node_run_id"])))
        )
        review_target = None
        raw_review = exc.details.get("review_target")
        if step.step_key in {"adopt_media", "generate_media"} and isinstance(raw_review, dict):
            with suppress(ValidationError):
                review_target = CompleteFilmReviewTarget.model_validate(raw_review).model_dump(
                    mode="json",
                )
        download = exc.details.get("download_recovery")
        download_recovery = (
            download if step.step_key == "adopt_media"
            and code == "PROVIDER_MEDIA_DOWNLOAD_FAILED" and isinstance(download, dict)
            and download.get("node_run_id") == generated.get("node_run_id")
            else None
        )
        voice_seconds = exc.details.get("voice_duration_seconds")
        clip_seconds = exc.details.get("clip_duration_seconds")
        duration_mismatch = (
            {"voice_duration_seconds": voice_seconds, "clip_duration_seconds": clip_seconds}
            if step.step_key == "save_edit" and code == "COMPLETE_FILM_VOICE_DURATION_MISMATCH"
            and isinstance(voice_seconds, (float, int)) and not isinstance(voice_seconds, bool)
            and isinstance(clip_seconds, (float, int)) and not isinstance(clip_seconds, bool)
            and 0 < clip_seconds < voice_seconds < float("inf")
            else None
        )
        timing_target = None
        if duration_mismatch is not None and isinstance(
            raw_timing_target := exc.details.get("clip_timing_target"), dict,
        ):
            with suppress(ValidationError):
                timing_target = FilmClipTimingTarget.model_validate(raw_timing_target)
        # The local-command savepoint rolled back completely. A terminal export
        # has already been accepted and is recovered through its original receipt.
        observation = (
            DomainFlowObservation(
                "waiting_execution", detail="unknown_submission",
                evidence={
                    "code": code, "retryable": False,
                    **({"node_run_id": original_node}
                       if isinstance(original_node := generated.get("node_run_id"), str) else {}),
                },
            )
            if step.step_key == "adopt_media" and code == "PROVIDER_SUBMISSION_UNKNOWN"
            else DomainFlowObservation(
                "waiting_user", detail=code,
                evidence={"review_target": review_target, "code": code,
                          **({"download_recovery": download_recovery} if download_recovery else {}),
                          **({"voice_duration_mismatch": duration_mismatch}
                             if duration_mismatch else {}),
                          **({"clip_timing_target": timing_target.model_dump(mode="json")}
                             if timing_target is not None else {}),
                          "retryable": (
                    retry_unsent
                    or step.step_key == "deliver" and code == "PLANNED_EXECUTION_STALE"
                    and exc.details.get("status") == "failed"
                    or step.step_key in {
                        "apply_story", "generate_media", "save_edit", "queue_export",
                    }
                    and code not in _STALE_SCOPE_CODES
                )},
                references=[{"kind": "review_target", **review_target}] if review_target else [],
            )
        )
    else:
        if receipt is None:
            return instance
        observation = DomainFlowObservation("succeeded", evidence=receipt)
    advanced = await service.record_domain_observation(
        run=run, instance=instance, step=step, observation=observation,
        observed_control_epoch=run.control_epoch, attempt_no=attempt_no,
    )
    await service.settle_domain_goal(run, advanced)
    return advanced


async def execute_business_flow(
    factory: Callable[[], AsyncSession],
    *,
    instance_id: UUID,
    settings: Settings | None = None,
    registry: BusinessFlowDefinitionRegistry | None = None,
    model_tools: ModelToolsPort | None = None,
    complete_film_step: CompleteFilmStep | None = None,
    run_production: Callable[[AsyncSession], ProductionRunPort] | None = None,
    film_production_factory: Callable[[AsyncSession], ProductionFilmPort] | None = None,
) -> dict[str, object]:
    """Advance one flow instance as the single worker owner of its steps."""
    async with factory() as session:
        scope = await resolve_business_flow_scope(session, instance_id=instance_id)
    if scope is None:
        return {"status": "missing", "instance_id": str(instance_id)}
    async with factory() as session:
        await select_access_scope(
            session,
            user_id=scope.user_id,
            workspace_id=scope.workspace_id,
            project_id=scope.project_id,
        )
        actor = await session.get(User, scope.user_id)
        project = await session.get(Project, scope.project_id)
        if actor is None or project is None:
            return {"status": "missing", "instance_id": str(instance_id)}
        service = BusinessFlowService(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production(session) if run_production else None,
        )
        instance = await service.get(instance_id)
        if instance.status in {"succeeded", "failed", "cancelled"}:
            return {"status": instance.status, "instance_id": str(instance_id)}
        if instance.definition_key in RETIRED_FILM_DEFINITIONS:
            return {
                "status": "retired", "instance_id": str(instance_id),
            }
        executor = ToolFlowActionExecutor(
            factory,
            actor_id=scope.user_id,
            workspace_id=scope.workspace_id,
            project_id=scope.project_id,
            model_tools=model_tools,
        )
        if instance.definition_key == SHOT_BATCH_PRODUCTION_V1.definition_key:
            advanced = await advance_shot_batch(
                session, actor=actor, project=project, service=service, instance=instance,
            )
        elif instance.definition_key in COMPLETE_FILM_DEFINITIONS:
            if complete_film_step is None:
                return {"status": "executor_unavailable", "instance_id": str(instance.id)}
            film_production = film_production_factory(session) if film_production_factory else None
            advanced = await _advance_complete_film(
                session, actor=actor, project=project, service=service, instance=instance,
                execute_step=complete_film_step,
                film_production=film_production,
            )
        else:
            advanced = await service.advance(instance, executor=executor)
        await session.commit()
        return {
            "status": advanced.status,
            "instance_id": str(advanced.id),
            "revision": advanced.revision,
            "wait_reason": advanced.wait_reason,
        }


__all__ = ["ToolFlowActionExecutor", "execute_business_flow"]
