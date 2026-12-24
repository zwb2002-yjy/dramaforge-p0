"""Abrupt process exits preserve Workflow waits and the original production receipt."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
from app.contracts.director_runtime import RuntimeScope
from app.director.assistant_models import DirectorThread
from app.director.proposal_models import DirectorProposal
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.models import DirectorRuntimeSignalClaim
from app.director.runtime.versions import WORKFLOW_STEPS, engine_version
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from pg_support import _admin_url, _alembic, _async_url, _create_database, _drop_database
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.unit.test_director_workflow_steps import _request, _signal
from tests.unit.test_workbench_execution import _seed


async def test_process_exit_at_each_wait_and_after_submit_retains_one_original_receipt():
    dbname = f"dramaforge_workflow_process_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        _alembic(dbname)
        async with factory() as session:
            project, _binding, actor = await _seed(session)
            scope = RuntimeScope(
                workspace_id=project.workspace_id, project_id=project.id, actor_id=actor.id,
            )
            turn, _ = await DirectorTurnService(session).create_or_get(
                project=project, actor=actor, scope_type="project", scope_entity_id=project.id,
                request_key="crash-workflow", context_snapshot={"goal": "bounded workflow"},
                max_steps=6,
            )
            control = await DirectorRuntimeControlService(session).bind(
                project_id=project.id, turn_id=turn.id,
                engine_version=engine_version(WORKFLOW_STEPS),
                state_schema_version=WORKFLOW_STEPS,
            )
            request = _request(scope, turn.id).model_copy(update={
                "runtime_execution_id": control.runtime_execution_id,
            })
            await DirectorRuntimeWakeupService(session).enqueue_start(request)
            await session.commit()
        spec = {
            "request": request.model_dump(mode="json"),
            **{key: str(uuid4()) for key in (
                "proposal_id", "node_run_id", "graph_id", "graph_version_id", "artifact_id",
            )},
        }
        async with factory() as session:
            thread = DirectorThread(
                project_id=scope.project_id, scope_type="project", scope_entity_id=scope.project_id,
                title="Process restart", created_by=scope.actor_id,
            )
            session.add(thread)
            await session.flush()
            session.add(DirectorProposal(
                id=UUID(spec["proposal_id"]), project_id=scope.project_id, thread_id=thread.id,
                scope_type="project", scope_entity_id=scope.project_id, created_by=scope.actor_id,
            ))
            await session.commit()
        connection = await asyncpg.connect(f"{_admin_url().rsplit('/', 1)[0]}/{dbname}")
        try:
            await connection.execute(
                "CREATE TABLE fixture_command_receipts "
                "(command_key text PRIMARY KEY, node_run_id uuid NOT NULL)"
            )
        finally:
            await connection.close()

        def driver(action, signal=None):
            payload = {**spec, "action": action}
            if signal is not None:
                payload["signal"] = signal.model_dump(mode="json")
            return subprocess.run(
                [sys.executable, "-m", "tests.support.workflow_process_driver"],
                cwd=Path(__file__).resolve().parents[2],
                env={**os.environ, "DATABASE_URL": _async_url(dbname),
                     "WORKFLOW_DRIVER_SPEC": json.dumps(payload)},
                capture_output=True, text=True, timeout=45,
            )

        async def read_turn():
            async with factory() as session:
                return await session.get(DirectorTurn, turn.id)

        started = driver("start")
        assert started.returncode == 73, started.stderr
        waiting = await read_turn()
        assert waiting.status == "awaiting_user" and waiting.wait_reason == "proposal_decision"
        decision = _signal(scope, turn.id, reason="user_decision", reference_id=uuid4(),
                           revision=waiting.runtime_revision)
        crashed = driver("crash_after_submit", decision)
        assert crashed.returncode == 76, crashed.stderr
        original_wait = await read_turn()
        assert original_wait.runtime_revision == waiting.runtime_revision
        connection = await asyncpg.connect(f"{_admin_url().rsplit('/', 1)[0]}/{dbname}")
        try:
            assert await connection.fetchval("SELECT count(*) FROM fixture_command_receipts") == 1
            await connection.execute(
                "UPDATE director_runtime_controls SET lease_expires_at='2000-01-01' "
                "WHERE runtime_execution_id=$1", request.runtime_execution_id,
            )
        finally:
            await connection.close()
        resumed = driver("resume_decision", decision)
        assert resumed.returncode == 74, resumed.stderr
        duplicate = driver("resume_decision", decision)
        assert duplicate.returncode == 74, duplicate.stderr
        execution = await read_turn()
        assert execution.node_run_ids == [spec["node_run_id"]]
        fact = _signal(scope, turn.id, reason="production_fact", reference_id=uuid4(),
                       revision=execution.runtime_revision)
        reconciled = driver("resume_fact", fact)
        assert reconciled.returncode == 75, reconciled.stderr
        candidate = await read_turn()
        assert candidate.status == "awaiting_user" and candidate.wait_reason == "confirm_candidate"
        confirm = _signal(scope, turn.id, reason="user_decision", reference_id=uuid4(),
                          revision=candidate.runtime_revision)
        finished = driver("confirm", confirm)
        assert finished.returncode == 77, finished.stderr
        replayed = driver("confirm", confirm)
        assert replayed.returncode == 77, replayed.stderr
        final = await read_turn()
        assert final.status == "completed" and final.wait_reason == "candidate_confirmed"
        async with factory() as session:
            claims = list(await session.scalars(select(DirectorRuntimeSignalClaim)))
            assert len(claims) == 3 and all(row.outcome == "applied" for row in claims)
        connection = await asyncpg.connect(f"{_admin_url().rsplit('/', 1)[0]}/{dbname}")
        try:
            assert await connection.fetchval("SELECT count(*) FROM fixture_command_receipts") == 1
            assert await connection.fetchval(
                "SELECT count(*) FROM director_runtime_controls WHERE checkpoint_ref IS NOT NULL"
            ) == 0
        finally:
            await connection.close()
    finally:
        await engine.dispose()
        await _drop_database(dbname)
