"""Advance a fixed Director workflow under one durable runtime lease."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.config import Settings
from app.contracts.director_runtime import (
    ResumeSignal,
    RuntimeInput,
    RuntimeScope,
    RuntimeView,
    StopRequest,
)
from app.director.runtime.control import DirectorRuntimeControlService, RuntimeLease, database_time
from app.director.runtime.domain_tools import DirectorDomainRuntimeTools
from app.director.runtime.fence import lock_workflow_scope
from app.director.runtime.heartbeat import LeaseHeartbeat
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.runtime.ports import DirectorRuntimeToolPort
from app.director.runtime.projector import DirectorRuntimeProjector
from app.director.runtime.versions import WORKFLOW_STEPS, bound_state
from app.director.runtime.workflow_steps import WorkflowSteps
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES, DirectorTurnService
from app.shared.errors import ConflictError, NotFoundError


class DirectorRuntimeExecutor:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        tools: DirectorRuntimeToolPort,
        worker_id: str,
        factory: Callable[[], AsyncSession],
    ) -> None:
        self._session = session
        self._settings = settings
        self._tools = tools
        self._worker_id = worker_id
        self._factory = factory
        self._controls = DirectorRuntimeControlService(session)
        self._projector = DirectorRuntimeProjector(session)

    async def start(self, request: RuntimeInput) -> RuntimeView:
        return await self._advance(
            request.scope, request.turn_id, request.runtime_execution_id, request=request,
        )

    async def resume(self, *, signal: ResumeSignal, runtime_execution_id: UUID) -> RuntimeView:
        return await self._advance(
            signal.scope, signal.turn_id, runtime_execution_id, signal=signal,
        )

    async def stop(self, *, request: StopRequest, runtime_execution_id: UUID) -> RuntimeView:
        view = await self.read(
            scope=request.scope, turn_id=request.turn_id, runtime_execution_id=runtime_execution_id,
        )
        if view.status not in TERMINAL_TURN_STATUSES:
            raise ConflictError(
                "Director stop has no committed intent",
                details={"code": "DIRECTOR_RUNTIME_STOP_NOT_ACCEPTED"},
            )
        return view

    async def read(
        self, *, scope: RuntimeScope, turn_id: UUID, runtime_execution_id: UUID,
    ) -> RuntimeView:
        return self._turn_view(await self._bound_turn(scope, turn_id, runtime_execution_id))

    async def _advance(
        self, scope: RuntimeScope, turn_id: UUID, execution_id: UUID, *,
        request: RuntimeInput | None = None, signal: ResumeSignal | None = None,
    ) -> RuntimeView:
        turn = await self._bound_turn(scope, turn_id, execution_id)
        if turn.status in TERMINAL_TURN_STATUSES:
            if signal is not None:
                await self._controls.signal_outcome(
                    signal=signal, runtime_execution_id=execution_id,
                )
            return self._turn_view(turn)
        if bound_state(turn) != WORKFLOW_STEPS:
            raise ConflictError(
                "Director workflow still has a legacy engine binding",
                details={"code": "DIRECTOR_ENGINE_VERSION_UNSUPPORTED"},
            )
        turn = await lock_workflow_scope(
            self._session, scope, turn_id=turn_id, execution_id=execution_id,
            observing_production=signal is not None,
        )
        current = self._turn_view(turn)
        if signal is not None and (
            turn.runtime_revision is None or signal.expected_revision > turn.runtime_revision
        ):
            raise ConflictError(
                "Director runtime revision changed",
                details={
                    "code": "DIRECTOR_RUNTIME_REVISION_CONFLICT", "revision": current.revision,
                },
            )
        frozen = await self._start_input(scope, turn_id, execution_id)
        if (
            (request is not None and request != frozen)
            or frozen.engine_version != turn.engine_version
        ):
            raise ConflictError(
                "Director workflow start differs from the accepted request",
                details={"code": "DIRECTOR_ENGINE_BINDING_CONFLICT"},
            )
        if request is not None and turn.runtime_revision is not None:
            return current
        if signal is not None and await self._controls.signal_outcome(
            signal=signal, runtime_execution_id=execution_id,
        ) is not None:
            return current
        if turn.status == "queued":
            await DirectorTurnService(self._session).claim(
                project_id=scope.project_id, turn_id=turn_id, expected_revision=turn.revision,
                now=await database_time(self._session),
            )
        lease = await self._controls.claim(
            project_id=scope.project_id, runtime_execution_id=execution_id,
            worker_id=self._worker_id,
            ttl=timedelta(seconds=self._settings.director_runtime_lease_seconds),
        )
        ticket = await self._controls.begin_step(lease)
        if signal is not None:
            await self._controls.claim_signal(signal=signal, lease=lease)
        await self._session.commit()

        heartbeat = LeaseHeartbeat(self._factory, scope=scope, lease=lease, settings=self._settings)
        if isinstance(self._tools, DirectorDomainRuntimeTools):
            self._tools.bind_lease(lease, heartbeat)
        steps = WorkflowSteps(self._tools)
        obsolete = signal is not None and signal.expected_revision < current.revision
        try:
            async with heartbeat.running():
                if obsolete:
                    view = current
                elif signal is None:
                    initial = current.model_copy(update={"step_count": 0})
                    view = await steps.start(initial, frozen)
                else:
                    view = await steps.resume(current, frozen, signal)
            heartbeat.check()
            await self._restore_scope(scope)
            await lock_workflow_scope(
                self._session, scope, turn_id=turn_id, execution_id=execution_id,
                observing_production=signal is not None or bool(view.node_run_ids),
            )
            await self._controls.commit_step(ticket, runtime_status=view.status)
            if not obsolete:
                await self._projector.project(view)
            if signal is not None:
                await self._controls.settle_signal(
                    signal=signal, runtime_execution_id=execution_id,
                    revision=view.revision, obsolete=obsolete, lease_epoch=lease.epoch,
                )
            await self._session.commit()
            await self._restore_scope(scope)
            return view
        except Exception:
            await self._recover_lease(scope, lease)
            raise

    async def _start_input(
        self, scope: RuntimeScope, turn_id: UUID, execution_id: UUID,
    ) -> RuntimeInput:
        payload = await self._session.scalar(select(DirectorRuntimeWakeup.payload).where(
            DirectorRuntimeWakeup.project_id == scope.project_id,
            DirectorRuntimeWakeup.runtime_execution_id == execution_id,
            DirectorRuntimeWakeup.kind == "start",
            DirectorRuntimeWakeup.dedupe_key == f"start:{execution_id}",
        ))
        if payload is None:
            raise NotFoundError("Director workflow start receipt not found")
        request = RuntimeInput.model_validate(payload)
        if (
            request.scope != scope or request.turn_id != turn_id
            or request.runtime_execution_id != execution_id
        ):
            raise NotFoundError("Director workflow start receipt not found")
        return request

    @staticmethod
    def _turn_view(turn: DirectorTurn) -> RuntimeView:
        return RuntimeView.model_validate({
            "turn_id": turn.id, "runtime_execution_id": turn.runtime_execution_id,
            "engine_version": turn.engine_version,
            "state_schema_version": turn.state_schema_version,
            "revision": turn.runtime_revision or 1, "step_count": turn.step_count,
            "status": turn.status, "wait_reason": turn.wait_reason, "proposal_id": turn.proposal_id,
            "dispatched_command_key": turn.dispatched_command_key,
            "node_run_ids": turn.node_run_ids or [],
        })

    async def _bound_turn(
        self, scope: RuntimeScope, turn_id: UUID, execution_id: UUID,
    ) -> DirectorTurn:
        turn = await DirectorTurnService(self._session).get(
            project_id=scope.project_id, turn_id=turn_id,
        )
        if (
            turn.actor_id != scope.actor_id or turn.workspace_id != scope.workspace_id
            or turn.turn_kind != "workflow" or turn.runtime_execution_id != execution_id
        ):
            raise NotFoundError("Director runtime execution not found")
        return turn

    async def _restore_scope(self, scope: RuntimeScope) -> None:
        await select_access_scope(
            self._session, user_id=scope.actor_id,
            workspace_id=scope.workspace_id, project_id=scope.project_id,
        )

    async def _recover_lease(self, scope: RuntimeScope, lease: RuntimeLease) -> None:
        await self._session.rollback()
        await self._restore_scope(scope)
        try:
            await self._controls.release_waiting(lease)
            await self._session.commit()
            await self._restore_scope(scope)
        except (ConflictError, NotFoundError):
            await self._session.rollback()
            await self._restore_scope(scope)
