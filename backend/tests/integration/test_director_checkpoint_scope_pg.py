"""D5 PostgreSQL proof for the migrated, project-scoped checkpoint store."""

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
from app.director.runtime.checkpoint import checkpoint_dsn, scoped_checkpointer
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.executor import DirectorRuntimeExecutor
from app.director.runtime.langgraph_adapter import LangGraphDirectorRuntime
from app.director.runtime.models import DirectorRuntimeControl, DirectorRuntimeSignalClaim
from app.director.runtime.ports import RuntimeProposalFact
from app.director.runtime.routing import DirectorEngineRouter
from app.director.runtime.versions import WORKFLOW_STEPS
from app.director.runtime.wakeups import (
    DirectorRuntimeWakeupService,
    process_runtime_wakeup,
)
from app.director.turn_service import DirectorTurnService
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from pg_support import pytestmark as pytestmark
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.unit.test_langgraph_director_runtime import (
    FakeResumeClaims,
    FakeRuntimeTools,
    _request,
)
from tests.unit.test_workbench_execution import _seed


@pytest.fixture(scope="module")
def event_loop_policy():
    if os.name == "nt":
        return asyncio.WindowsSelectorEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.mark.asyncio
async def test_migrated_checkpoint_schema_is_compatible_and_project_scoped():
    dbname = f"dramaforge_d5_checkpoint_{uuid4().hex[:8]}"
    await _create_database(dbname)
    try:
        _alembic(dbname)

        project_a = uuid4()
        project_b = uuid4()
        scope_a = RuntimeScope(
            workspace_id=uuid4(), project_id=project_a, actor_id=uuid4(),
        )
        scope_b = RuntimeScope(
            workspace_id=uuid4(), project_id=project_b, actor_id=uuid4(),
        )
        turn_id = uuid4()
        settings = Settings(
            director_runtime_engine="langgraph",
            database_url=_async_url(dbname),
        )

        tools_a = FakeRuntimeTools(project_id=project_a)
        async with scoped_checkpointer(settings, project_id=project_a) as saver_a:
            runtime_a = LangGraphDirectorRuntime(
                checkpointer=saver_a,
                tools=tools_a,
                resume_claims=FakeResumeClaims(),
            )
            waiting_a = await runtime_a.start(_request(scope_a, turn_id))
            assert waiting_a.status == "awaiting_user"

        tools_b = FakeRuntimeTools(project_id=project_b)
        async with scoped_checkpointer(settings, project_id=project_b) as saver_b:
            isolated_b = LangGraphDirectorRuntime(
                checkpointer=saver_b,
                tools=tools_b,
                resume_claims=FakeResumeClaims(),
            )
            with pytest.raises(NotFoundError):
                await isolated_b.read(scope=scope_a, turn_id=turn_id)
            waiting_b = await isolated_b.start(_request(scope_b, turn_id))
            assert waiting_b.status == "awaiting_user"

        async with scoped_checkpointer(settings, project_id=project_a) as saver_a:
            reconnected_a = LangGraphDirectorRuntime(
                checkpointer=saver_a,
                tools=tools_a,
                resume_claims=FakeResumeClaims(),
            )
            assert await reconnected_a.read(scope=scope_a, turn_id=turn_id) == waiting_a
            with pytest.raises(NotFoundError):
                await reconnected_a.read(scope=scope_b, turn_id=turn_id)

    finally:
        await _drop_database(dbname)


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
            director_runtime_engine="langgraph",
            database_url=_async_url(dbname),
        )
        class AuthorizedTools(FakeRuntimeTools):
            async def propose(self, request: RuntimeInput) -> RuntimeProposalFact:
                assert request.authorization_ref is not None
                return (await super().propose(request)).model_copy(update={
                    "command_key": f"approved:{request.authorization_ref}",
                })

        tools = AuthorizedTools(project_id=project.id)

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

        async with app_factory() as session:
            await select_access_scope(
                session,
                user_id=actor.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            submitted = await DirectorRuntimeExecutor(
                session, settings=settings, tools=tools, worker_id="worker-recovery",
                factory=app_factory,
            ).resume(signal=signal, runtime_execution_id=execution_id)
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


def test_checkpoint_dsn_rejects_invalid_or_caller_owned_options():
    with pytest.raises(ValidationAppError):
        checkpoint_dsn(Settings(database_url=""))
    with pytest.raises(ValidationAppError) as forbidden:
        checkpoint_dsn(Settings(
            database_url="postgresql://user:pass@localhost/db?options=-c%20search_path%3Dpublic"
        ))
    assert forbidden.value.details["code"] == "DIRECTOR_CHECKPOINT_OPTIONS_FORBIDDEN"


def test_checkpoint_dsn_keeps_database_identity_and_tls_configuration():
    dsn = checkpoint_dsn(Settings(
        database_url=(
            "postgresql+asyncpg://application:safe%2Bpassword@postgres/workbench"
            "?application_name=api"
        ),
        database_ssl=True,
    ))
    assert conninfo_to_dict(dsn) == {
        "user": "application",
        "password": "safe+password",
        "host": "postgres",
        "dbname": "workbench",
        "sslmode": "require",
        "application_name": "dramaforge-director-checkpoint",
        "options": "-c search_path=director_runtime_checkpoints",
    }
