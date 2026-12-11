"""Fenced execution of one LangGraph step across durable boundaries."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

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
from app.director.runtime.checkpoint import scoped_checkpointer
from app.director.runtime.checkpoint_refs import (
    checkpoint_problem,
    epoch_key,
    fork_committed_checkpoint,
    read_reference,
)
from app.director.runtime.control import DirectorRuntimeControlService, RuntimeLease, database_time
from app.director.runtime.domain_tools import DirectorDomainRuntimeTools
from app.director.runtime.fence import lock_workflow_scope
from app.director.runtime.heartbeat import LeaseHeartbeat
from app.director.runtime.langgraph_adapter import LangGraphDirectorRuntime
from app.director.runtime.ports import DirectorRuntimeToolPort
from app.director.runtime.projector import DirectorRuntimeProjector
from app.director.runtime.versions import WORKFLOW_V2, bound_state
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES, DirectorTurnService
from app.shared.errors import ConflictError, NotFoundError


class _AcceptedResumeClaim:
    """The business journal was committed before entering the graph."""

    def __init__(self, signal_id: UUID) -> None:
        self._signal_id = signal_id

    async def claim(self, signal: ResumeSignal) -> bool:
        if signal.signal_id != self._signal_id:
            raise ConflictError(
                "Director runtime received an unjournaled signal",
                details={"code": "DIRECTOR_RESUME_SIGNAL_UNJOURNALED"},
            )
        return True


class DirectorRuntimeExecutor:
    """Own app/checkpoint transaction ordering for a single worker operation."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        tools: DirectorRuntimeToolPort,
        worker_id: str,
        factory: Callable[[], AsyncSession] | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._tools = tools
        self._worker_id = worker_id
        self._factory = factory
        self._controls = DirectorRuntimeControlService(session)
        self._projector = DirectorRuntimeProjector(session)

    async def start(self, request: RuntimeInput) -> RuntimeView:
        turn = await self._bound_turn(
            scope=request.scope,
            turn_id=request.turn_id,
            runtime_execution_id=request.runtime_execution_id,
        )
        if bound_state(turn) == WORKFLOW_V2:
            return await self._execute_v2(turn, request)
        if turn.status == "queued":
            await DirectorTurnService(self._session).claim(
                project_id=turn.project_id,
                turn_id=turn.id,
                expected_revision=turn.revision,
            )
            await self._session.commit()
            await self._restore_scope(request.scope)
        lease = await self._claim(request.scope, request.runtime_execution_id)
        # Short admission: the control lock is released before the graph runs.
        ticket = await self._controls.begin_step(lease)
        await self._session.commit()
        await self._restore_scope(request.scope)
        try:
            async with scoped_checkpointer(
                self._settings, project_id=request.scope.project_id,
            ) as saver:
                runtime = LangGraphDirectorRuntime(
                    checkpointer=saver,
                    tools=self._tools,
                    resume_claims=_AcceptedResumeClaim(UUID(int=0)),
                )
                view = await runtime.start(request)
            # Short publication: refused outright when a stop or control write
            # won the race while the step was running.
            await self._controls.commit_step(ticket, runtime_status=view.status)
            await self._projector.project(view)
            await self._session.commit()
            await self._restore_scope(request.scope)
            return view
        except Exception:
            await self._recover_lease(request.scope, lease)
            raise

    async def resume(
        self, *, signal: ResumeSignal, runtime_execution_id: UUID,
    ) -> RuntimeView:
        turn = await self._bound_turn(
            scope=signal.scope,
            turn_id=signal.turn_id,
            runtime_execution_id=runtime_execution_id,
        )
        if bound_state(turn) == WORKFLOW_V2:
            return await self._execute_v2(turn, signal)
        lease = await self._claim(signal.scope, runtime_execution_id)
        async with scoped_checkpointer(
            self._settings, project_id=signal.scope.project_id,
        ) as saver:
            observer = LangGraphDirectorRuntime(
                checkpointer=saver,
                tools=self._tools,
                resume_claims=_AcceptedResumeClaim(signal.signal_id),
            )
            before = await observer.read(scope=signal.scope, turn_id=signal.turn_id)
        if before.runtime_execution_id != runtime_execution_id:
            await self._recover_lease(signal.scope, lease)
            raise NotFoundError("Director runtime execution not found")
        if before.revision != signal.expected_revision:
            duplicate = (
                before.revision > signal.expected_revision
                and await self._controls.signal_claimed(
                    signal=signal, runtime_execution_id=runtime_execution_id,
                )
            )
            if duplicate:
                await self._projector.project(before)
                await self._controls.settle(lease, runtime_status=before.status)
                await self._session.commit()
                await self._restore_scope(signal.scope)
                return before
            await self._recover_lease(signal.scope, lease)
            raise ConflictError(
                "Director runtime revision changed",
                details={
                    "code": "DIRECTOR_RUNTIME_REVISION_CONFLICT",
                    "revision": before.revision,
                },
            )
        claimed = await self._controls.claim_signal(signal=signal, lease=lease)
        await self._session.commit()
        await self._restore_scope(signal.scope)
        ticket = await self._controls.begin_step(lease)
        await self._session.commit()
        await self._restore_scope(signal.scope)
        try:
            async with scoped_checkpointer(
                self._settings, project_id=signal.scope.project_id,
            ) as saver:
                runtime = LangGraphDirectorRuntime(
                    checkpointer=saver,
                    tools=self._tools,
                    resume_claims=_AcceptedResumeClaim(signal.signal_id),
                )
                current = await runtime.read(scope=signal.scope, turn_id=signal.turn_id)
                if current.runtime_execution_id != runtime_execution_id:
                    raise NotFoundError("Director runtime execution not found")
                if current.revision < signal.expected_revision:
                    raise ConflictError(
                        "Director runtime signal is ahead of its checkpoint",
                        details={"code": "DIRECTOR_RUNTIME_REVISION_CONFLICT"},
                    )
                view = (
                    await runtime.resume(signal)
                    if current.revision == signal.expected_revision
                    else current
                )
                if not claimed and view.revision == signal.expected_revision:
                    raise ConflictError(
                        "Claimed Director signal has no checkpoint result",
                        details={"code": "DIRECTOR_RESUME_SIGNAL_INCOMPLETE"},
                    )
            await self._controls.commit_step(ticket, runtime_status=view.status)
            await self._projector.project(view)
            await self._session.commit()
            await self._restore_scope(signal.scope)
            return view
        except Exception:
            await self._recover_lease(signal.scope, lease)
            raise

    async def stop(
        self, *, request: StopRequest, runtime_execution_id: UUID,
    ) -> RuntimeView:
        turn = await self._bound_turn(
            scope=request.scope,
            turn_id=request.turn_id,
            runtime_execution_id=runtime_execution_id,
        )
        if bound_state(turn) == WORKFLOW_V2:
            if turn.status not in TERMINAL_TURN_STATUSES:
                raise ConflictError(
                    "Director stop has no committed intent",
                    details={"code": "DIRECTOR_RUNTIME_STOP_NOT_ACCEPTED"},
                )
            return self._turn_view(turn)
        await self._controls.request_stop(
            project_id=request.scope.project_id,
            runtime_execution_id=runtime_execution_id,
        )
        await self._session.commit()
        await self._restore_scope(request.scope)
        try:
            async with scoped_checkpointer(
                self._settings, project_id=request.scope.project_id,
            ) as saver:
                runtime = LangGraphDirectorRuntime(
                    checkpointer=saver,
                    tools=self._tools,
                    resume_claims=_AcceptedResumeClaim(UUID(int=0)),
                )
                view = await runtime.request_stop(request)
        except NotFoundError as exc:
            # Stop can win the race before the start wakeup writes checkpoint 1.
            # The API atomically cancels the Turn and journals this wakeup, so an
            # absent graph is a completed stop rather than a retryable failure.
            await self._session.rollback()
            await self._restore_scope(request.scope)
            turn = await self._bound_turn(
                scope=request.scope,
                turn_id=request.turn_id,
                runtime_execution_id=runtime_execution_id,
            )
            if turn.status != "cancelled":
                raise
            if turn.engine_version is None or turn.state_schema_version is None:
                raise ConflictError(
                    "Director runtime binding is incomplete",
                    details={"code": "DIRECTOR_ENGINE_BINDING_INVALID"},
                ) from exc
            return RuntimeView(
                turn_id=turn.id,
                runtime_execution_id=runtime_execution_id,
                engine_version=turn.engine_version,
                state_schema_version=turn.state_schema_version,
                revision=request.expected_revision,
                step_count=turn.step_count,
                status="cancelled",
                wait_reason=turn.wait_reason,
                proposal_id=turn.proposal_id,
                dispatched_command_key=turn.dispatched_command_key,
                node_run_ids=tuple(UUID(str(value)) for value in (turn.node_run_ids or [])),
            )
        await self._projector.project(view)
        await self._session.commit()
        await self._restore_scope(request.scope)
        return view

    async def read(
        self, *, scope: RuntimeScope, turn_id: UUID, runtime_execution_id: UUID,
    ) -> RuntimeView:
        turn = await self._bound_turn(
            scope=scope,
            turn_id=turn_id,
            runtime_execution_id=runtime_execution_id,
        )
        if bound_state(turn) == WORKFLOW_V2:
            if turn.status in TERMINAL_TURN_STATUSES:
                return self._turn_view(turn)
            ref = read_reference(await self._controls.for_turn(turn))
            if ref is None:
                raise checkpoint_problem()
            await self._session.commit()
            async with scoped_checkpointer(self._settings, project_id=scope.project_id) as saver:
                runtime = LangGraphDirectorRuntime(
                    checkpointer=saver, tools=self._tools,
                    resume_claims=_AcceptedResumeClaim(UUID(int=0)), state_schema=WORKFLOW_V2,
                )
                view = await runtime.read(scope=scope, turn_id=turn_id, reference=ref)
            await self._restore_scope(scope)
            return view
        async with scoped_checkpointer(self._settings, project_id=scope.project_id) as saver:
            runtime = LangGraphDirectorRuntime(
                checkpointer=saver,
                tools=self._tools,
                resume_claims=_AcceptedResumeClaim(UUID(int=0)),
            )
            view = await runtime.read(scope=scope, turn_id=turn_id)
        if view.runtime_execution_id != runtime_execution_id:
            raise NotFoundError("Director runtime execution not found")
        return view

    async def _execute_v2(
        self, turn: DirectorTurn, request: RuntimeInput | ResumeSignal,
    ) -> RuntimeView:
        scope = request.scope
        assert turn.runtime_execution_id is not None
        execution_id = turn.runtime_execution_id
        turn_id = turn.id
        if turn.status in TERMINAL_TURN_STATUSES:
            return self._turn_view(turn)
        if self._factory is None:
            raise RuntimeError("v2 Director execution requires an independent session factory")
        control = await self._controls.for_turn(turn)
        ref = read_reference(control)
        if isinstance(request, RuntimeInput) and ref is not None:
            return await self.read(scope=scope, turn_id=turn_id, runtime_execution_id=execution_id)
        signal = request if isinstance(request, ResumeSignal) else None
        turn = await lock_workflow_scope(
            self._session, scope, turn_id=turn_id, execution_id=execution_id,
            observing_production=signal is not None,
        )
        if turn.status == "queued":
            await DirectorTurnService(self._session).claim(
                project_id=turn.project_id, turn_id=turn.id, expected_revision=turn.revision,
                now=await database_time(self._session),
            )
        ttl = timedelta(seconds=self._settings.director_runtime_lease_seconds)
        lease = await self._controls.claim(
            project_id=scope.project_id, runtime_execution_id=execution_id,
            worker_id=self._worker_id, ttl=ttl,
        )
        ticket = await self._controls.begin_step(lease)
        ref = read_reference(await self._controls.for_turn(turn))
        settled = False
        if signal is not None:
            if ref is None or signal.expected_revision > ref.runtime_revision:
                raise checkpoint_problem()
            await self._controls.claim_signal(signal=signal, lease=lease)
            settled = (
                await self._controls.signal_outcome(
                    signal=signal, runtime_execution_id=execution_id,
                )
            ) is not None
        await self._session.commit()

        heartbeat = LeaseHeartbeat(self._factory, scope=scope, lease=lease, settings=self._settings)
        if isinstance(self._tools, DirectorDomainRuntimeTools):
            self._tools.bind_lease(lease, heartbeat)
        own_thread = epoch_key(
            project=scope.project_id, turn=turn_id, execution=execution_id, epoch=lease.epoch,
        )
        candidate = None
        obsolete = False
        try:
            async with heartbeat.running(), scoped_checkpointer(
                self._settings, project_id=scope.project_id,
            ) as saver:
                runtime = LangGraphDirectorRuntime(
                    checkpointer=saver, tools=self._tools,
                    resume_claims=_AcceptedResumeClaim(signal.signal_id if signal else UUID(int=0)),
                    state_schema=WORKFLOW_V2, checkpoint_key=own_thread,
                )
                if ref is not None:
                    before = await runtime.read(scope=scope, turn_id=turn_id, reference=ref)
                    obsolete = signal is not None and before.revision > signal.expected_revision
                    if not settled and not obsolete and signal is not None:
                        await fork_committed_checkpoint(saver, ref, thread_id=own_thread)
                        heartbeat.check()
                        view = await runtime.resume(signal)
                        candidate = await runtime.candidate(
                            scope=scope, turn_id=turn_id, epoch=lease.epoch,
                        )
                    else:
                        view = before
                else:
                    assert isinstance(request, RuntimeInput)
                    heartbeat.check()
                    view = await runtime.start(request)
                    candidate = await runtime.candidate(
                        scope=scope, turn_id=turn_id, epoch=lease.epoch,
                    )
            heartbeat.check()
            await self._restore_scope(scope)
            await lock_workflow_scope(
                self._session, scope, turn_id=turn_id, execution_id=execution_id,
                observing_production=signal is not None or bool(view.node_run_ids),
            )
            await self._controls.commit_step(
                ticket, runtime_status=view.status, checkpoint_ref=candidate,
            )
            if candidate is not None:
                await self._projector.project(view)
            if signal is not None and not settled:
                await self._controls.settle_signal(
                    signal=signal, runtime_execution_id=execution_id,
                    revision=view.revision, obsolete=obsolete,
                )
            await self._session.commit()
            await self._restore_scope(scope)
            return view
        except Exception:
            await self._recover_lease(scope, lease)
            raise

    @staticmethod
    def _turn_view(turn: DirectorTurn) -> RuntimeView:
        assert turn.runtime_execution_id is not None
        assert turn.engine_version is not None and turn.state_schema_version is not None
        return RuntimeView.model_validate(dict(
            turn_id=turn.id, runtime_execution_id=turn.runtime_execution_id,
            engine_version=turn.engine_version, state_schema_version=turn.state_schema_version,
            revision=turn.runtime_revision or 1, step_count=turn.step_count,
            status=turn.status, wait_reason=turn.wait_reason, proposal_id=turn.proposal_id,
            dispatched_command_key=turn.dispatched_command_key,
            node_run_ids=tuple(UUID(str(value)) for value in (turn.node_run_ids or ())),
        ))

    async def _claim(self, scope: RuntimeScope, runtime_execution_id: UUID) -> RuntimeLease:
        lease = await self._controls.claim(
            project_id=scope.project_id,
            runtime_execution_id=runtime_execution_id,
            worker_id=self._worker_id,
            ttl=timedelta(minutes=5),
        )
        await self._session.commit()
        await self._restore_scope(scope)
        return lease

    async def _bound_turn(
        self, *, scope: RuntimeScope, turn_id: UUID, runtime_execution_id: UUID,
    ) -> DirectorTurn:
        turn = await DirectorTurnService(self._session).get(
            project_id=scope.project_id, turn_id=turn_id,
        )
        if (
            turn.turn_kind == "agent"
            or turn.workspace_id != scope.workspace_id
            or turn.actor_id != scope.actor_id
            or turn.runtime_execution_id != runtime_execution_id
        ):
            raise NotFoundError("Director runtime execution not found")
        return turn

    async def _restore_scope(self, scope: RuntimeScope) -> None:
        await select_access_scope(
            self._session,
            user_id=scope.actor_id,
            workspace_id=scope.workspace_id,
            project_id=scope.project_id,
        )

    async def _recover_lease(self, scope: RuntimeScope, lease: RuntimeLease) -> None:
        await self._session.rollback()
        await self._restore_scope(scope)
        try:
            await self._controls.release_waiting(lease)
            await self._session.commit()
            await self._restore_scope(scope)
        except Exception:
            await self._session.rollback()
            await self._restore_scope(scope)


__all__ = ["DirectorRuntimeExecutor"]
