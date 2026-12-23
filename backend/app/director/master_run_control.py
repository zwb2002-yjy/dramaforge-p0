"""Apply lifecycle controls and persist their idempotency receipts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.domain_events import MasterRunChanged
from app.contracts.production_facts import ProductionRunPort
from app.director.business_flows import BusinessFlowService, content_hash
from app.director.cancel_execution import run_production_stop
from app.director.complete_film_inputs import require_complete_film_inputs
from app.director.fixed_file_flow_observations import reconcile_file_run
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunControlReceipt
from app.director.master_run_notices import append_master_run_notice
from app.director.master_run_plan_catalog import MasterRunPlanCatalog
from app.director.master_run_state import (
    TERMINAL_STATUSES,
    lock_master_run,
    require_run_edge,
    state_conflict,
)
from app.director.plan_retirement import is_retired_film_plan, retired_film_plan
from app.shared.errors import ValidationAppError

CONTROL_OPERATIONS = frozenset({"pause", "resume", "cancel"})


def _request_hash(operation: str, expected_revision: int, reason: str) -> str:
    return content_hash(
        {"operation": operation, "expected_revision": expected_revision, "reason": reason}
    )


class MasterRunControl:
    def __init__(
        self, session: AsyncSession, *, actor: User, project: Project,
        flows: BusinessFlowService, run_production: ProductionRunPort | None,
        catalog: MasterRunPlanCatalog,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flows = flows
        self._run_production = run_production
        self._catalog = catalog

    async def _receipt(
        self, run_id: UUID, operation: str, expected_revision: int,
    ) -> DirectorMasterRunControlReceipt | None:
        return cast(
            DirectorMasterRunControlReceipt | None,
            await self._session.scalar(
                select(DirectorMasterRunControlReceipt).where(
                    DirectorMasterRunControlReceipt.master_run_id == run_id,
                    DirectorMasterRunControlReceipt.expected_revision == expected_revision,
                    DirectorMasterRunControlReceipt.operation == operation,
                )
            ),
        )

    async def control(
        self,
        *,
        run_id: UUID,
        operation: str,
        expected_revision: int,
        reason: str = "",
    ) -> dict[str, object]:
        if operation not in CONTROL_OPERATIONS:
            raise ValidationAppError("不支持的控制操作")
        if expected_revision < 1 or len(reason) > 1000:
            raise ValidationAppError("控制请求参数不正确")
        digest = _request_hash(operation, expected_revision, reason)
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        replay = await self._receipt(run.id, operation, expected_revision)
        if replay is not None:
            if replay.request_hash != digest:
                raise state_conflict(
                    "MASTER_RUN_RECEIPT_CONFLICT",
                    "同一版本与操作已经受理了不同的控制请求",
                    operation=operation,
                )
            return dict(replay.result_data)
        if run.revision != expected_revision:
            raise state_conflict(
                "MASTER_RUN_VERSION_CONFLICT",
                "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        result = await self._apply_control(
            run,
            operation=operation,
            reason=reason,
        )
        run.revision += 1
        run.updated_at = datetime.now(UTC)
        receipt = DirectorMasterRunControlReceipt(
            project_id=self._project.id,
            master_run_id=run.id,
            actor_id=self._actor.id,
            operation=operation,
            expected_revision=expected_revision,
            request_hash=digest,
            result_revision=run.revision,
            result_data=result,
        )
        self._session.add(receipt)
        await self._session.flush()
        await append_master_run_notice(
            self._session,
            project_id=self._project.id,
            actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id,
                revision=run.revision,
                status=run.status,
                desired_state=run.desired_state,
                control_epoch=run.control_epoch,
            ),
        )
        if operation == "resume":
            await reconcile_file_run(self._session, flows=self._flows, run=run)
        return dict(result)

    async def _apply_control(
        self,
        run: DirectorMasterRun,
        *,
        operation: str,
        reason: str,
    ) -> dict[str, object]:
        production_stop = None
        if operation == "pause":
            require_run_edge(run, "paused")
            run.status = "paused"
            run.desired_state = "pause"
            run.control_epoch += 1
            run.wait_reason = "user_decision"
        elif operation == "resume":
            if is_retired_film_plan(await self._catalog.current_plan(run)):
                raise retired_film_plan()
            target = "waiting" if run.current_plan_id is not None else "planning"
            require_run_edge(run, target)
            run.status = target
            run.desired_state = "run"
            run.control_epoch += 1
            run.wait_reason = "production_pending" if target == "waiting" else None
        elif operation == "cancel":
            require_run_edge(run, "stopping")
            run.status = "stopping"
            run.desired_state = "cancel"
            run.control_epoch += 1
            # Unfinished flows and steps are cancelled; successes stay readable.
            await self._flows.cancel_run(run, reason="cancelled")
            production_stop = await run_production_stop(
                self._session, run, production=self._run_production, request=True,
            )
            run.status = "cancelled"
            run.finished_at = datetime.now(UTC)
            run.wait_reason = None
        return {
            "master_run_id": str(run.id),
            "operation": operation,
            "expected_revision": run.revision,
            "result_revision": run.revision + 1,
            "status": run.status,
            "desired_state": run.desired_state,
            "control_epoch": run.control_epoch,
            "unresolved_external_count": (
                production_stop["unresolved_external_count"] if production_stop else None
            ),
            "production_stop": production_stop,
            "reason": reason or None,
        }

    async def archive(
        self, *, run_id: UUID, expected_revision: int, archived: bool,
    ) -> DirectorMasterRun:
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        if run.revision != expected_revision:
            raise state_conflict(
                "MASTER_RUN_VERSION_CONFLICT", "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        if archived:
            if run.status not in TERMINAL_STATUSES:
                raise state_conflict(
                    "MASTER_RUN_STATE_CONFLICT", "只有已结束的持续目标可以归档",
                    status=run.status,
                )
            if run.archived_at is None:
                run.archived_at = datetime.now(UTC)
                run.revision += 1
        elif run.archived_at is not None:
            run.archived_at = None
            run.revision += 1
        run.updated_at = datetime.now(UTC)
        await self._session.flush()
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run

    async def retry_complete_film_step(
        self, *, run_id: UUID, expected_revision: int, instance_id: UUID, step_key: str,
    ) -> DirectorMasterRun:
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        plan = await self._catalog.confirmed_complete_film(run)
        if (
            run.actor_id != self._actor.id or run.revision != expected_revision
            or run.desired_state != "run" or run.status not in {"waiting", "running"}
            or plan is None
        ):
            raise state_conflict("MASTER_RUN_STATE_CONFLICT", "目标状态已变化，请刷新后重试")
        await require_complete_film_inputs(
            self._session, project_id=run.project_id, project_version=self._project.version,
            expected=plan.plan_data["input_versions"],
        )
        preview = await self._catalog.complete_film_preview(plan)
        if preview and any(
            step.instance_id == instance_id and step.key == step_key
            and step.wait_reason == "input_stale"
            for step in [preview.story_step, *(
                step for episode in preview.episodes for step in episode.steps
            )]
        ):
            raise state_conflict("COMPLETE_FILM_INPUT_CHANGED", "创作依据已变化，请核对方案")
        await self._flows.retry_complete_film(run=run, instance_id=instance_id, step_key=step_key)
        run.revision += 1
        run.wait_reason = "production_pending"
        run.updated_at = datetime.now(UTC)
        await append_master_run_notice(
            self._session, project_id=run.project_id, actor_id=run.actor_id,
            notice=MasterRunChanged(
                run_id=run.id, revision=run.revision, status=run.status,
                desired_state=run.desired_state, control_epoch=run.control_epoch,
            ),
        )
        return run
