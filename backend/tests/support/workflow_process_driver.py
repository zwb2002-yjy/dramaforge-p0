"""Child process for real database Workflow leases and abrupt exit boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import selectors
from typing import Literal
from uuid import UUID

from app.access.guard import select_access_scope
from app.config import Settings
from app.contracts.director_runtime import ResumeSignal, RuntimeInput
from app.contracts.production_commands import ExecutionReceipt
from app.contracts.production_facts import ExecutionFact
from app.director.runtime.executor import DirectorRuntimeExecutor
from app.director.runtime.ports import RuntimeDecisionFact, RuntimeProposalFact
from app.model_registry import load_all_models
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class DatabaseTools:
    def __init__(self, factory, request: RuntimeInput, spec: dict) -> None:
        self._factory = factory
        self._request = request
        self._spec = spec

    async def propose(self, request: RuntimeInput) -> RuntimeProposalFact:
        return RuntimeProposalFact(
            proposal_id=UUID(self._spec["proposal_id"]), proposal_version=1,
            command_key=f"approved:{request.authorization_ref}",
        )

    async def decision(self, signal: ResumeSignal) -> RuntimeDecisionFact:
        decision: Literal["accept", "reject"] = "accept"
        return RuntimeDecisionFact(decision=decision, decision_version=signal.expected_revision)

    async def submit_execution(
        self, *, request: RuntimeInput, proposal: RuntimeProposalFact, command_key: str,
    ) -> ExecutionReceipt:
        async with self._factory() as session:
            await select_access_scope(
                session, user_id=request.scope.actor_id, workspace_id=request.scope.workspace_id,
                project_id=request.scope.project_id,
            )
            await session.execute(text(
                "INSERT INTO fixture_command_receipts(command_key, node_run_id) "
                "VALUES (:key, :run) "
                "ON CONFLICT DO NOTHING"
            ), {"key": command_key, "run": UUID(self._spec["node_run_id"])})
            run_id = await session.scalar(text(
                "SELECT node_run_id FROM fixture_command_receipts WHERE command_key=:key"
            ), {"key": command_key})
            await session.commit()
        if self._spec.get("action") == "crash_after_submit":
            os._exit(76)
        return ExecutionReceipt(
            node_run_id=run_id, graph_id=UUID(self._spec["graph_id"]),
            graph_version_id=UUID(self._spec["graph_version_id"]), status="queued",
            plan_fingerprint="b" * 64,
        )

    async def execution_fact(self, signal: ResumeSignal) -> ExecutionFact:
        return ExecutionFact(
            id=UUID(self._spec["node_run_id"]), project_id=self._request.scope.project_id,
            shot_id=signal.reference_id, status="succeeded", stage="video",
            result_artifact_id=UUID(self._spec["artifact_id"]),
        )


async def _run(spec: dict) -> int:
    load_all_models()
    settings = Settings()
    request = RuntimeInput.model_validate(spec["request"])
    engine = create_async_engine(settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        await select_access_scope(
            session, user_id=request.scope.actor_id, workspace_id=request.scope.workspace_id,
            project_id=request.scope.project_id,
        )
        executor = DirectorRuntimeExecutor(
            session, settings=settings, tools=DatabaseTools(factory, request, spec),
            worker_id=f"process:{os.getpid()}", factory=factory,
        )
        action = spec["action"]
        if action == "start":
            view = await executor.start(request)
            assert view.status == "awaiting_user"
            code = 73
        else:
            view = await executor.resume(
                signal=ResumeSignal.model_validate(spec["signal"]),
                runtime_execution_id=request.runtime_execution_id,
            )
            if action == "resume_decision":
                assert view.status == "awaiting_execution"
                code = 74
            elif action == "resume_fact":
                assert view.status == "awaiting_user" and view.wait_reason == "confirm_candidate"
                code = 75
            elif action == "confirm":
                assert view.status == "completed"
                code = 77
            else:
                raise AssertionError(action)
    await engine.dispose()
    return code


if __name__ == "__main__":
    spec = json.loads(os.environ["WORKFLOW_DRIVER_SPEC"])
    with asyncio.Runner(
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    ) as runner:
        code = runner.run(_run(spec))
    os._exit(code)
