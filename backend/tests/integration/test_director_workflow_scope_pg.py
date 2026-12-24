"""Workflow lease fencing, scope, crash recovery and exact signal replay."""

import asyncio
import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.config import Settings
from app.contracts.director_runtime import ResumeSignal, RuntimeInput, RuntimeScope
from app.director.assistant_models import DirectorThread
from app.director.proposal_models import DirectorProposal
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.executor import DirectorRuntimeExecutor
from app.director.runtime.models import DirectorRuntimeControl, DirectorRuntimeSignalClaim
from app.director.runtime.routing import DirectorEngineRouter
from app.director.runtime.versions import WORKFLOW_STEPS
from app.director.runtime.wakeups import (
    DirectorRuntimeWakeupService,
    process_runtime_wakeup,
)
from app.director.turn_service import DirectorTurnService
from app.shared.errors import ConflictError, NotFoundError
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from pg_support import pytestmark as pytestmark
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.unit.test_director_workflow_steps import FakeRuntimeTools
from tests.unit.test_workbench_execution import _seed


@pytest.fixture(scope="module")
def event_loop_policy():
    if os.name == "nt":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.mark.asyncio
async def test_workflow_recovers_expired_signal_and_projects_original_receipt_once():
    dbname = f"dramaforge_d5_executor_{uuid4().hex[:8]}"
    await _create_database(dbname)
    admin_engine = create_async_engine(_async_url(dbname))
    app_engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False)
        async with admin_factory() as session:
            project, _binding, actor = await _seed(session)
            await session.commit()
        scope = RuntimeScope(
            workspace_id=project.workspace_id,
            project_id=project.id,
            actor_id=actor.id,
        )
        settings = Settings(
            database_url=_async_url(dbname),
        )
        recovery_started = asyncio.Event()
        release_recovery = asyncio.Event()
        hold_recovery = False

        class PausingTools(FakeRuntimeTools):
            async def submit_execution(self, **kwargs):
                receipt = await super().submit_execution(**kwargs)
                if hold_recovery:
                    recovery_started.set()
                    await release_recovery.wait()
                return receipt

        tools = PausingTools(project_id=project.id)

        async with app_factory() as session:
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            thread = DirectorThread(
                project_id=project.id,
                scope_type="project",
                scope_entity_id=project.id,
                title="D5 executor",
                created_by=actor.id,
            )
            session.add(thread)
            await session.flush()
            session.add(DirectorProposal(
                id=tools.proposal_id,
                project_id=project.id,
                thread_id=thread.id,
                scope_type="project",
                scope_entity_id=project.id,
                created_by=actor.id,
            ))
            turn, created = await DirectorTurnService(session).create_or_get(
                project=project,
                actor=actor,
                scope_type="project",
                scope_entity_id=project.id,
                request_key="d5:executor",
                context_snapshot={"goal": "bounded runtime"},
                intent_snapshot={"task": "test"},
                max_steps=6,
            )
            control = await DirectorEngineRouter(
                settings=settings,
                controls=DirectorRuntimeControlService(session),
            ).bind_new(turn, created=created)
            assert control.state_schema_version == WORKFLOW_STEPS
            execution_id = control.runtime_execution_id
            request = RuntimeInput(
                scope=scope,
                turn_id=turn.id,
                runtime_execution_id=execution_id,
                engine_version=control.engine_version,
                input_reference=project.id,
                authorization_ref=uuid4(),
                max_steps=6,
            )
            wakeup = await DirectorRuntimeWakeupService(session).enqueue_start(request)
            await session.commit()

        assert await process_runtime_wakeup(
            app_factory,
            wakeup_id=wakeup.id,
            executor_factory=lambda session, _wakeup: DirectorRuntimeExecutor(
                session, settings=settings, tools=tools, worker_id="worker-start",
                factory=app_factory,
            ),
        )
        async with app_factory() as session:
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            stored = await DirectorTurnService(session).get(
                project_id=project.id, turn_id=turn.id,
            )
            assert stored.status == "awaiting_user"
            waiting_revision = stored.runtime_revision
            assert waiting_revision is not None
            for foreign in (
                scope.model_copy(update={"actor_id": uuid4()}),
                scope.model_copy(update={"workspace_id": uuid4()}),
            ):
                with pytest.raises(NotFoundError):
                    await DirectorRuntimeExecutor(
                        session, settings=settings, tools=tools, worker_id="foreign",
                        factory=app_factory,
                    ).read(scope=foreign, turn_id=turn.id, runtime_execution_id=execution_id)
            projected_revision = stored.revision
            active = await session.get(DirectorRuntimeControl, execution_id)
            assert active.checkpoint_ref is None
            assert active.lease_owner is None and active.lease_epoch == 1

        decision_id = uuid4()
        tools.decisions[decision_id] = "accept"
        signal = ResumeSignal(
            scope=scope,
            turn_id=turn.id,
            signal_id=uuid4(),
            reason="user_decision",
            reference_id=decision_id,
            expected_revision=waiting_revision,
        )
        async with app_factory() as session:
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            controls = DirectorRuntimeControlService(session)
            crashed = await controls.claim(
                project_id=project.id,
                runtime_execution_id=execution_id,
                worker_id="worker-crashed",
            )
            assert await controls.claim_signal(signal=signal, lease=crashed)
            stale_ticket = await controls.begin_step(crashed)
            await session.commit()
            proposal = await tools.propose(request)
            assert proposal.command_key is not None
            original = await tools.submit_execution(
                request=request, proposal=proposal, command_key=proposal.command_key,
            )
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            await session.execute(
                update(DirectorRuntimeControl)
                .where(DirectorRuntimeControl.runtime_execution_id == execution_id)
                .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
            )
            await session.commit()

        async def recover():
            async with app_factory() as session:
                await select_access_scope(
                    session, user_id=actor.id, workspace_id=project.workspace_id,
                    project_id=project.id,
                )
                return await DirectorRuntimeExecutor(
                    session, settings=settings, tools=tools, worker_id="worker-recovery",
                    factory=app_factory,
                ).resume(signal=signal, runtime_execution_id=execution_id)

        hold_recovery = True
        async with asyncio.TaskGroup() as group:
            recovering = group.create_task(recover())
            await asyncio.wait_for(recovery_started.wait(), timeout=5)
            try:
                async with app_factory() as session:
                    await select_access_scope(
                        session, user_id=actor.id, workspace_id=project.workspace_id,
                        project_id=project.id,
                    )
                    with pytest.raises(ConflictError) as held:
                        await DirectorRuntimeExecutor(
                            session, settings=settings, tools=tools, worker_id="worker-contender",
                            factory=app_factory,
                        ).resume(signal=signal, runtime_execution_id=execution_id)
                    assert held.value.details["code"] == "DIRECTOR_RUNTIME_LEASE_HELD"
                    assert tools.submit_attempts == 2 and tools.production_creates == 1
            finally:
                release_recovery.set()
        submitted = recovering.result()

        async with app_factory() as session:
            await select_access_scope(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
            )
            assert submitted.status == "awaiting_execution"
            assert tools.production_creates == 1
            stored = await DirectorTurnService(session).get(
                project_id=project.id, turn_id=turn.id,
            )
            assert stored.runtime_revision == submitted.revision
            submitted_projection_revision = stored.revision
            assert submitted_projection_revision > projected_revision
            active = await session.get(DirectorRuntimeControl, execution_id)
            assert active.checkpoint_ref is None and active.lease_owner is None
            assert active.lease_epoch == crashed.epoch + 1
            assert submitted.node_run_ids == (original.node_run_id,)
            assert tools.submit_attempts == 2
            outcome = await session.get(
                DirectorRuntimeSignalClaim, (signal.signal_id, execution_id),
            )
            assert outcome.outcome == "applied" and outcome.request_hash
            assert outcome.applied_runtime_revision == submitted.revision
            assert outcome.lease_epoch == active.lease_epoch
            with pytest.raises(ConflictError) as refusal:
                await DirectorRuntimeControlService(session).commit_step(
                    stale_ticket, runtime_status="completed",
                )
            assert refusal.value.details["code"] == "DIRECTOR_RUNTIME_LEASE_STALE"

        async with app_factory() as session:
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            replay = await DirectorRuntimeExecutor(
                session, settings=settings, tools=tools, worker_id="worker-replay",
                factory=app_factory,
            ).resume(signal=signal, runtime_execution_id=execution_id)
            assert replay == submitted
            stored = await DirectorTurnService(session).get(
                project_id=project.id, turn_id=turn.id,
            )
            assert stored.revision == submitted_projection_revision
            assert tools.production_creates == 1
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()
        await _drop_database(dbname)
