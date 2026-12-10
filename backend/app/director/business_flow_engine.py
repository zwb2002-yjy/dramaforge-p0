"""Write-side execution of business flow instances: create, apply, advance, settle."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.director_shot_batch import SHOT_BATCH_ACTION, SHOT_BATCH_SCHEMA
from app.contracts.domain_events import BusinessFlowChanged, BusinessStepChanged, MasterRunChanged
from app.contracts.production_facts import ProductionRunPort
from app.director.business_flow_actions import (
    DomainFlowObservation,
    FlowActionError,
    FlowActionExecutor,
    FlowDomainObserver,
    validate_plan_flows,
)
from app.director.business_flow_definitions import (
    FLOW_ATTEMPT_STALE_SECONDS,
    INSTANCE_TERMINAL,
    STEP_TERMINAL,
    BusinessFlowDefinitionRegistry,
    FlowStepSpec,
    _utc,
    content_hash,
    definition_registry,
)
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flow_reads import BusinessFlowReads
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_notices import append_master_run_notice
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, ValidationAppError


class BusinessFlowEngine:
    """Caller owns the transaction; every method re-checks project ownership."""
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
        reads: BusinessFlowReads | None = None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._registry = registry or definition_registry()
        self._run_production = run_production
        self._reads = reads if reads is not None else BusinessFlowReads(
            session, actor=actor, project=project, registry=registry,
            run_production=run_production,
        )

    async def retry_complete_film(
        self, *, run: DirectorMasterRun, instance_id: UUID, step_key: str,
    ) -> DirectorBusinessFlowStep:
        from app.director.complete_film_plan import COMPLETE_FILM_DEFINITIONS

        instance = await self._session.scalar(
            select(DirectorBusinessFlowInstance).where(
                DirectorBusinessFlowInstance.id == instance_id,
                DirectorBusinessFlowInstance.plan_id == run.current_plan_id,
                DirectorBusinessFlowInstance.supervisor_run_id == run.id,
                DirectorBusinessFlowInstance.project_id == self._project.id,
                DirectorBusinessFlowInstance.definition_key.in_(COMPLETE_FILM_DEFINITIONS),
            ).with_for_update()
        )
        if instance is None or instance.status != "waiting":
            raise ConflictError("当前成片计划没有可重试步骤")
        steps = {row.step_key: row for row in await self._reads._steps_of(instance.id)}
        step = steps.get(step_key)
        if step is None or step.status != "waiting_user":
            raise ConflictError("该步骤当前不可重试")
        attempt = await self._reads.latest_domain_attempt(step)
        if (
            attempt is None or attempt.status != "waiting_user" or attempt.unresolved_external
            or (attempt.receipt_ref or {}).get("retryable") is not True
        ):
            raise ConflictError("该步骤当前不可重试")
        now = datetime.now(UTC)
        attempt.status = "failed"
        attempt.error_code = str(
            (attempt.receipt_ref or {}).get("code") or "COMPLETE_FILM_STEP_FAILED"
        )
        attempt.revision += 1
        attempt.updated_at = now
        restart = [step]
        if step_key == "deliver":
            queued = steps["queue_export"]
            if queued.status != "succeeded":
                raise ConflictError("找不到原成片任务的受理回执")
            restart.append(queued)
        elif step_key == "adopt_media":
            generated = steps["generate_media"]
            accepted = await self._reads.latest_domain_attempt(generated)
            raw_node = (accepted.receipt_ref or {}).get("node_run_id") if accepted else None
            if (
                generated.status != "succeeded" or accepted is None or not isinstance(raw_node, str)
                or not await self._reads.generation_did_not_start(UUID(raw_node))
            ):
                raise ConflictError("原生成请求仍须核对，不能重试")
            origin = await self._session.scalar(select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
                DirectorBusinessFlowStepAttempt.action_key == "complete_film.generate_media",
                DirectorBusinessFlowStepAttempt.node_run_id == UUID(raw_node),
                DirectorBusinessFlowStepAttempt.status == "succeeded",
                DirectorBusinessFlowStepAttempt.unresolved_external.is_(False),
                DirectorBusinessFlowStepAttempt.receipt_ref["retained"].as_boolean().is_not(True),
            ).with_for_update())
            if origin is None:
                raise ConflictError("缺少原生成请求的受理回执")
            for generation_attempt in {origin, accepted}:
                generation_attempt.status = "failed"
                generation_attempt.error_code = "PLANNED_EXECUTION_STALE"
                generation_attempt.receipt_ref = {
                    **(generation_attempt.receipt_ref or {}), "first_send_never_started": True,
                }
                generation_attempt.revision += 1
                generation_attempt.updated_at = now
            restart.append(generated)
        for row in restart:
            row.status = "pending"
            row.wait_reason = None
            row.revision += 1
            row.updated_at = now
        await self._session.flush()
        for row in restart:
            await self._notify_step(row)
        await self._settle_instance(instance)
        return step

    async def record_domain_observation(
        self,
        *,
        run: DirectorMasterRun,
        instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep,
        observation: DomainFlowObservation,
        observed_control_epoch: int | None = None,
        attempt_no: int = 1,
    ) -> DirectorBusinessFlowInstance:
        """Reconcile an original domain receipt while the owning run is locked."""
        definition = self._registry.require(instance.definition_key, instance.definition_version)
        spec = next((item for item in definition.steps if item.step_key == step.step_key), None)
        if (
            instance.contract_hash != definition.contract_hash
            or instance.supervisor_run_id != run.id
            or instance.project_id != self._project.id
            or step.instance_id != instance.id
            or spec is None
            or spec.domain_receipt is None
        ):
            raise ConflictError("该领域回执不属于当前流程")
        if step.status in {"succeeded", "failed", "skipped"}:
            return instance
        attempt = await self._session.scalar(
            select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.step_id == step.id,
                DirectorBusinessFlowStepAttempt.attempt_no == attempt_no,
            ).with_for_update()
        )
        now = datetime.now(UTC)
        if attempt is None:
            attempt = DirectorBusinessFlowStepAttempt(
                project_id=self._project.id,
                step_id=step.id,
                instance_id=instance.id,
                supervisor_run_id=run.id,
                plan_id=instance.plan_id,
                plan_revision=instance.plan_revision,
                scope_type=step.scope_type,
                scope_entity_id=step.scope_entity_id,
                attempt_no=attempt_no,
                control_epoch=run.control_epoch,
                input_hash=content_hash(step.input_refs),
                payload_hash=content_hash({"action": spec.tool_name, "input": step.input_refs}),
                input_snapshot=dict(step.input_refs),
                action_kind=spec.action_kind,
                action_key=spec.tool_name,
                command_key=f"flow:{step.id}:{attempt_no}",
                status="pending",
                revision=0,
            )
            self._session.add(attempt)
        # A retained success still names the original production NodeRun.
        if spec.tool_name == "complete_film.generate_media" and observation.status == "succeeded":
            attempt.node_run_id = UUID(str(observation.evidence["node_run_id"]))
        if spec.tool_name == SHOT_BATCH_ACTION and observation.evidence.get("node_run_id"):
            attempt.node_run_id = UUID(str(observation.evidence["node_run_id"]))
        attempt_status = (
            "unknown_submission" if observation.unresolved_external else observation.status
        )
        error = observation.detail if observation.status == "failed" else None
        evidence = dict(observation.evidence)
        if spec.domain_receipt == "source_extraction" and attempt.receipt_ref:
            stored = attempt.receipt_ref.get("blocks")
            snapshot = evidence.get("blocks")
            if isinstance(stored, list) and (
                not isinstance(snapshot, list) or len(stored) > len(snapshot)
            ):
                evidence["blocks"] = stored
        if (
            attempt.status != attempt_status
            or attempt.receipt_ref != evidence
            or attempt.result_refs != observation.references
            or attempt.error_code != error
            or attempt.unresolved_external != observation.unresolved_external
        ):
            attempt.status = attempt_status
            attempt.receipt_ref = evidence
            attempt.result_refs = observation.references
            attempt.error_code = error
            attempt.unresolved_external = observation.unresolved_external
            attempt.revision += 1
            attempt.updated_at = now
        if (
            run.desired_state != "run" or instance.status in INSTANCE_TERMINAL
            or observed_control_epoch is not None and observed_control_epoch != run.control_epoch
        ):
            await self._session.flush()
            return instance
        if (
            step.status != observation.status
            or step.wait_reason != observation.detail
            or step.result_refs != observation.references
        ):
            step.status = observation.status
            step.wait_reason = (
                observation.detail if observation.status.startswith("waiting_") else None
            )
            step.result_refs = observation.references
            step.revision += 1
            step.updated_at = now
            await self._session.flush()
            await self._notify_step(step)
            return await self._settle_instance(instance)
        return instance

    async def advance(
        self,
        instance: DirectorBusinessFlowInstance,
        *,
        executor: FlowActionExecutor,
        max_parallel: int = 2,
        domain: tuple[DirectorMasterRun, FlowDomainObserver] | None = None,
    ) -> DirectorBusinessFlowInstance:
        """Run dependency-ready steps through the controlled tool registry.

        Read/proposal/apply actions are database-only in this batch, so the
        caller's transaction stays short. Production/repair actions are recorded
        as waiting until the authorized admission port is wired (I6b); this
        service never submits a Provider create on its own.
        """
        if not 1 <= max_parallel <= 4:
            raise ValidationAppError("max_parallel must be between 1 and 4")
        if instance.status in INSTANCE_TERMINAL:
            return instance
        if domain is not None and domain[0].desired_state != "run":
            return instance
        definition = self._registry.get_versioned(
            instance.definition_key, instance.definition_version
        )
        if definition is None or instance.contract_hash != definition.contract_hash:
            if instance.wait_reason != "definition_unavailable":
                instance.status = "waiting"
                instance.wait_reason = "definition_unavailable"
                instance.revision += 1
                await self._session.flush()
                await self._notify_instance(instance)
            return instance
        specs = {spec.step_key: spec for spec in definition.steps}
        semaphore = asyncio.Semaphore(max_parallel)
        await self._recover_stuck_attempts(instance)
        if instance.status in INSTANCE_TERMINAL:
            return instance

        async def invoke(
            step: DirectorBusinessFlowStep,
            spec: FlowStepSpec,
            attempt: DirectorBusinessFlowStepAttempt,
            thread_id: UUID | None,
        ) -> dict[str, object] | FlowActionError:
            async with semaphore:
                try:
                    return await executor.execute(
                        action_key=spec.tool_name,
                        arguments=dict(step.input_refs or {}),
                        call_id=attempt.command_key,
                        scope_type=step.scope_type,
                        scope_entity_id=step.scope_entity_id,
                        attempt_id=attempt.id,
                        thread_id=thread_id,
                    )
                except FlowActionError as exc:
                    return exc

        # Each wave prepares attempts in the session, runs the tool calls
        # concurrently without touching it, then records results sequentially.
        # SQLAlchemy sessions are not concurrency-safe, so this is the only
        # supported shape for controlled parallelism.
        for _wave in range(len(definition.steps) + 1):
            ready = await self._reads.ready_steps(instance)
            if not ready:
                break
            instance.status = "running"
            instance.wait_reason = "flow_running"
            instance.revision += 1
            instance.updated_at = datetime.now(UTC)
            await self._session.flush()
            await self._notify_instance(instance)
            prepared: list[
                tuple[
                    DirectorBusinessFlowStep,
                    FlowStepSpec,
                    DirectorBusinessFlowStepAttempt,
                    UUID | None,
                ]
            ] = []
            thread_id = await self._origin_thread_id(instance)
            for step in ready:
                spec = specs[step.step_key]
                if domain is not None and spec.domain_receipt is not None:
                    run, observer = domain
                    observation = await observer.observe(run, instance, step, spec.domain_receipt)
                    await self.record_domain_observation(
                        run=run, instance=instance, step=step, observation=observation,
                    )
                    continue
                attempt = await self._prepare_attempt(instance, step, spec)
                if attempt is not None:
                    prepared.append((step, spec, attempt, thread_id))
            await self._session.flush()
            if not prepared:
                continue
            outcomes = await asyncio.gather(
                *(invoke(step, spec, attempt, thread) for step, spec, attempt, thread in prepared)
            )
            for (step, _spec, attempt, _thread), outcome in zip(
                prepared, outcomes, strict=True
            ):
                if isinstance(outcome, FlowActionError):
                    await self._record_failure(attempt, step, outcome)
                else:
                    await self._record_result(attempt, step, outcome)
        return await self._settle_instance(instance)

    async def _origin_thread_id(
        self, instance: DirectorBusinessFlowInstance
    ) -> UUID | None:
        if instance.created_by_turn_id is None:
            return None
        turn = await self._session.get(DirectorTurn, instance.created_by_turn_id)
        return turn.thread_id if turn is not None else None

    async def _recover_stuck_attempts(
        self, instance: DirectorBusinessFlowInstance
    ) -> None:
        """Fail attempts whose owner vanished; never replay their side effects."""
        cutoff = datetime.now(UTC) - timedelta(seconds=FLOW_ATTEMPT_STALE_SECONDS)
        stuck = [
            attempt
            for attempt in await self._session.scalars(
                select(DirectorBusinessFlowStepAttempt).where(
                    DirectorBusinessFlowStepAttempt.instance_id == instance.id,
                    DirectorBusinessFlowStepAttempt.project_id == self._project.id,
                    DirectorBusinessFlowStepAttempt.status == "running",
                )
            )
            if attempt.updated_at is not None and _utc(attempt.updated_at) < cutoff
        ]
        if not stuck:
            return
        now = datetime.now(UTC)
        for attempt in stuck:
            attempt.status = "failed"
            attempt.error_code = "FLOW_ATTEMPT_STALE"
            attempt.revision += 1
            attempt.updated_at = now
            step = await self._session.get(DirectorBusinessFlowStep, attempt.step_id)
            if step is not None and step.status == "running":
                step.status = "failed"
                step.wait_reason = None
                step.revision += 1
                step.updated_at = now
                await self._notify_step(step)
        await self._session.flush()
        await self._settle_instance(instance)

    async def _prepare_attempt(
        self,
        instance: DirectorBusinessFlowInstance,
        step: DirectorBusinessFlowStep,
        spec: FlowStepSpec,
    ) -> DirectorBusinessFlowStepAttempt | None:
        if spec.action_kind in {"production", "repair"}:
            # Authorized production admission belongs to I6b; never create here.
            step.status = "waiting_execution"
            step.wait_reason = "production_admission_pending"
            step.revision += 1
            step.updated_at = datetime.now(UTC)
            await self._notify_step(step)
            return None
        if spec.domain_receipt is not None:
            step.status = "waiting_execution"
            step.wait_reason = f"{spec.domain_receipt}_pending"
            step.revision += 1
            step.updated_at = datetime.now(UTC)
            await self._notify_step(step)
            return None
        attempt_no = int(
            await self._session.scalar(
                select(func.coalesce(func.max(DirectorBusinessFlowStepAttempt.attempt_no), 0))
                .where(DirectorBusinessFlowStepAttempt.step_id == step.id)
            )
            or 0
        ) + 1
        attempt = DirectorBusinessFlowStepAttempt(
            project_id=self._project.id,
            step_id=step.id,
            instance_id=instance.id,
            supervisor_run_id=instance.supervisor_run_id,
            plan_id=instance.plan_id,
            plan_revision=instance.plan_revision,
            scope_type=step.scope_type,
            scope_entity_id=step.scope_entity_id,
            attempt_no=attempt_no,
            control_epoch=0,
            input_hash=content_hash(dict(step.input_refs or {})),
            payload_hash=content_hash({"tool": spec.tool_name, "input": step.input_refs}),
            input_snapshot=dict(step.input_refs or {}),
            action_kind=spec.action_kind,
            action_key=spec.tool_name,
            command_key=f"flow:{step.id}:{attempt_no}",
            status="running",
            revision=1,
        )
        self._session.add(attempt)
        step.status = "running"
        step.revision += 1
        step.updated_at = datetime.now(UTC)
        await self._notify_step(step)
        return attempt

    async def _record_result(
        self,
        attempt: DirectorBusinessFlowStepAttempt,
        step: DirectorBusinessFlowStep,
        result: Mapping[str, object],
    ) -> None:
        now = datetime.now(UTC)
        ok = result.get("ok") is True
        attempt.receipt_ref = dict(result)
        attempt.status = "succeeded" if ok else "failed"
        attempt.error_code = None if ok else str(result.get("error_code") or "ACTION_FAILED")[:80]
        attempt.result_refs = _result_refs(result)
        attempt.revision += 1
        attempt.updated_at = now
        step.result_refs = attempt.result_refs
        if ok:
            raw_ids = result.get("proposal_ids")
            proposal_ids = (
                [str(value) for value in raw_ids if value is not None]
                if isinstance(raw_ids, list)
                else []
            )
            step.status = "waiting_user" if proposal_ids else "succeeded"
            step.wait_reason = "proposal_pending" if proposal_ids else None
        else:
            denied = attempt.error_code == "ToolPermissionDenied"
            step.status = "blocked" if denied else "failed"
            step.wait_reason = "permission_denied" if denied else None
        step.revision += 1
        step.updated_at = now
        await self._session.flush()
        await self._notify_step(step)

    async def _record_failure(
        self,
        attempt: DirectorBusinessFlowStepAttempt,
        step: DirectorBusinessFlowStep,
        error: FlowActionError,
    ) -> None:
        now = datetime.now(UTC)
        attempt.error_code = error.code[:80]
        attempt.status = "unknown_submission" if error.unknown_submission else "failed"
        attempt.unresolved_external = error.unknown_submission
        attempt.revision += 1
        attempt.updated_at = now
        step.status = "waiting_execution" if error.unknown_submission else "failed"
        step.wait_reason = "unknown_submission" if error.unknown_submission else None
        step.revision += 1
        step.updated_at = now
        await self._session.flush()
        await self._notify_step(step)

    async def _settle_instance(
        self, instance: DirectorBusinessFlowInstance
    ) -> DirectorBusinessFlowInstance:
        if instance.status in INSTANCE_TERMINAL:
            return instance
        steps = await self._reads._steps_of(instance.id)
        required = [step for step in steps if step.required]
        now = datetime.now(UTC)
        if required and all(step.status == "succeeded" for step in required):
            instance.status = "succeeded"
            instance.terminal_reason = "all_required_steps_succeeded"
            instance.wait_reason = None
            instance.finished_at = now
        elif any(step.status in {"failed", "blocked"} for step in steps):
            instance.status = "failed"
            instance.terminal_reason = "step_failed"
            instance.wait_reason = None
            instance.finished_at = now
        elif any(step.status == "waiting_user" for step in steps):
            instance.status = "waiting"
            instance.wait_reason = "user_decision"
        elif any(step.status == "waiting_execution" for step in steps):
            instance.status = "waiting"
            instance.wait_reason = next(
                (step.wait_reason for step in steps if step.wait_reason == "unknown_submission"),
                "production_pending",
            )
        elif required and all(step.status in STEP_TERMINAL for step in required):
            instance.status = "succeeded"
            instance.terminal_reason = "required_steps_terminal"
            instance.wait_reason = None
            instance.finished_at = now
        else:
            instance.status = "waiting"
            instance.wait_reason = "flow_progress_pending"
        instance.revision += 1
        instance.updated_at = now
        await self._session.flush()
        await self._notify_instance(instance)
        return instance

    # ----- projections -----------------------------------------------------

    async def settle_domain_goal(
        self, run: DirectorMasterRun, instance: DirectorBusinessFlowInstance,
    ) -> None:
        """Complete an exact receipt-only plan after all its required flow checks."""
        if (
            run.desired_state != "run"
            or run.status not in {"running", "waiting"}
            or run.current_plan_id != instance.plan_id
            or instance.status not in {"succeeded", "failed"}
        ):
            return
        plan = await self._session.get(DirectorMasterRunPlan, instance.plan_id)
        if plan is None or plan.plan_data.get("completion") != [
            {"rule_id": "business_flow_completed_v1"}
        ]:
            return
        status = instance.status
        if plan.schema_version == SHOT_BATCH_SCHEMA:
            instances = await self._reads._effective_instances(run=run, plan=plan)
            if not instances or any(row.status not in {"succeeded", "failed"} for row in instances):
                return
            if any(row.status == "failed" for row in instances):
                status = "failed"
        if status == "succeeded":
            completion = await self._reads.completion(run=run, plan=plan)
            if completion["satisfied"] is not True:
                return
        elif plan.schema_version != SHOT_BATCH_SCHEMA and len(
            validate_plan_flows(plan.plan_data.get("flows")),
        ) != 1:
            return
        now = datetime.now(UTC)
        run.status = status
        run.wait_reason = None
        run.finished_at = now
        run.updated_at = now
        run.revision += 1
        await append_master_run_notice(
            self._session, project_id=run.project_id, actor_id=run.actor_id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )

    async def _notify_instance(self, instance: DirectorBusinessFlowInstance) -> None:
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=BusinessFlowChanged(
                run_id=instance.supervisor_run_id,
                instance_id=instance.id,
                revision=instance.revision,
                status=instance.status,
            ),
        )

    async def _notify_step(self, step: DirectorBusinessFlowStep) -> None:
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=BusinessStepChanged(
                instance_id=step.instance_id,
                step_id=step.id,
                revision=step.revision,
                status=step.status,
            ),
        )

def _result_refs(result: Mapping[str, object]) -> list[object]:
    refs: list[object] = []
    for key in ("proposal_ids", "artifact_ids", "asset_version_ids", "node_run_ids"):
        values = result.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            if value is not None:
                refs.append({"kind": key.removesuffix("_ids"), "id": str(value)})
    return refs
