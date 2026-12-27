"""Real migration-head proof for Agent scope, journal uniqueness and Worker isolation."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.knowledge import KnowledgeService
from app.assets.knowledge_models import KnowledgeEntry
from app.assets.models import Episode, Scene, Shot
from app.assets.source_retrieval import SourceRetrieval
from app.config import Settings
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director import stream_emitter
from app.director.agent_audit import AgentToolAudit
from app.director.agent_contracts import AgentRequest, AgentThreadCreate, AgentTurnResult
from app.director.agent_harness import DirectorAgentHarness
from app.director.agent_service import DirectorAgentService
from app.director.agent_sources import (
    AgentSourceBasis,
    freeze_media_context_sources,
    read_source_basis,
    require_source_basis,
)
from app.director.agent_tools import ToolExecutor
from app.director.assistant_models import (
    DirectorInterjection,
    DirectorMessage,
    DirectorThread,
    DirectorToolCall,
)
from app.director.effect_metrics import percentile95
from app.director.interjections import DirectorInterjectionBody
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.runtime.models import DirectorRuntimeControl
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope
from app.director.stream_read import read_turn_stream_snapshot
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from app.model_registry import load_all_models
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
    _sync_url,
)
from pg_support import pytestmark as pytestmark
from redis.asyncio import Redis
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from tests.unit.test_director_agent_service import (
    ScriptedModel,
    _memory_reply,
    _note,
    _visible_memory,
)


@dataclass(frozen=True)
class Tenant:
    actor_id: UUID
    workspace_id: UUID
    project_id: UUID
    thread_id: UUID
    turn_id: UUID
    tool_id: UUID


@dataclass(frozen=True)
class AgentDatabase:
    engine: Engine
    tenants: tuple[Tenant, Tenant]


def _turn(tenant: Tenant, **changes) -> DirectorTurn:
    values = {
        "workspace_id": tenant.workspace_id,
        "project_id": tenant.project_id,
        "actor_id": tenant.actor_id,
        "thread_id": tenant.thread_id,
        "turn_kind": "agent",
        "scope_type": "project",
        "scope_entity_id": tenant.project_id,
        "request_key": uuid4().hex,
        "context_hash": "a" * 64,
        "status": "completed",
    }
    return DirectorTurn(**{**values, **changes})


def _tool(tenant: Tenant, **changes) -> DirectorToolCall:
    values = {
        "project_id": tenant.project_id,
        "turn_id": tenant.turn_id,
        "step": 1,
        "call_id": uuid4().hex,
        "tool_name": "project_get",
        "tool_version": "1",
        "schema_hash": "b" * 64,
        "args_hash": "c" * 64,
        "arguments": {},
        "result": {"ok": True},
        "status": "completed",
    }
    return DirectorToolCall(**{**values, **changes})


@pytest.fixture(scope="module")
def agent_database() -> Iterator[AgentDatabase]:
    # One test-owned database for this module; no shared quality fixture is changed.
    dbname = f"dramaforge_agent_{uuid4().hex[:8]}"
    asyncio.run(_create_database(dbname))
    engine = create_engine(_sync_url(dbname))
    try:
        _alembic(dbname)
        load_all_models()
        tenants = []
        with Session(engine, expire_on_commit=False) as session:
            for _index in range(2):
                actor = User(
                    email=f"agent-{uuid4().hex}@example.com",
                    display_name="Owner",
                    password_hash="isolated-test",
                )
                session.add(actor)
                session.flush()
                workspace = Workspace(owner_user_id=actor.id, name="Agent workspace")
                session.add(workspace)
                session.flush()
                project = Project(
                    workspace_id=workspace.id, name="Culture", aspect_ratio="16:9", budget_limit=0
                )
                session.add(project)
                session.flush()
                thread = DirectorThread(
                    project_id=project.id,
                    scope_type="project",
                    scope_entity_id=project.id,
                    created_by=actor.id,
                )
                session.add(thread)
                session.flush()
                tenant = Tenant(actor.id, workspace.id, project.id, thread.id, uuid4(), uuid4())
                # Identical request/call identities are valid in distinct scopes.
                session.add(_turn(tenant, id=tenant.turn_id, request_key="same-request"))
                session.flush()
                session.add(_tool(tenant, id=tenant.tool_id, call_id="same-call"))
                session.add(
                    DirectorMessage(
                        project_id=tenant.project_id,
                        thread_id=tenant.thread_id,
                        turn_id=tenant.turn_id,
                        ordinal=0,
                        role="user",
                        content="Read the project",
                        created_by=tenant.actor_id,
                    )
                )
                tenants.append(tenant)
            session.commit()
        yield AgentDatabase(engine, (tenants[0], tenants[1]))
    finally:
        engine.dispose()
        asyncio.run(_drop_database(dbname))


@pytest.mark.parametrize(
    "entity,constraint",
    [
        ("tool", "fk_director_tool_call_turn_scope"),
        ("message", "fk_director_message_turn_scope"),
        ("thread_link", "fk_director_turn_thread_scope"),
        ("origin", "fk_director_turn_origin_scope"),
    ],
)
def test_composite_scope_rejects_cross_project_links_even_for_admin(
    agent_database: AgentDatabase,
    entity: str,
    constraint: str,
) -> None:
    own, other = agent_database.tenants
    if entity == "tool":
        row = _tool(own, turn_id=other.turn_id)
    elif entity == "message":
        row = DirectorMessage(
            project_id=own.project_id,
            thread_id=own.thread_id,
            turn_id=other.turn_id,
            ordinal=1,
            role="assistant",
            content="forged",
        )
    elif entity == "thread_link":
        row = _turn(own, thread_id=other.thread_id)
    else:
        row = _turn(own, turn_kind="workflow", origin_agent_turn_id=other.turn_id)
    with Session(agent_database.engine) as session:
        session.add(row)
        with pytest.raises(IntegrityError) as rejected:
            session.flush()
        assert rejected.value.orig.sqlstate == "23503"
        assert rejected.value.orig.diag.constraint_name == constraint
        session.rollback()


@pytest.mark.parametrize(
    "entity,constraint",
    [
        ("request", "uq_director_turn_request"),
        ("tool", "uq_director_tool_call_id"),
        ("message", "uq_director_message_turn_ordinal"),
    ],
)
def test_duplicate_request_call_and_message_identity_cannot_create_second_fact(
    agent_database: AgentDatabase,
    entity: str,
    constraint: str,
) -> None:
    own = agent_database.tenants[0]
    if entity == "request":
        row = _turn(own, request_key="same-request")
    elif entity == "tool":
        row = _tool(own, call_id="same-call")
    else:
        row = DirectorMessage(
            project_id=own.project_id,
            thread_id=own.thread_id,
            turn_id=own.turn_id,
            ordinal=0,
            role="user",
            content="duplicate",
        )
    with Session(agent_database.engine) as session:
        session.add(row)
        with pytest.raises(IntegrityError) as rejected:
            session.flush()
        assert rejected.value.orig.sqlstate == "23505"
        assert rejected.value.orig.diag.constraint_name == constraint
        session.rollback()


async def test_tool_read_is_scoped_to_its_own_project_and_turn(agent_database):
    from app.access.guard import ProjectAccessGuard
    from app.shared.errors import ForbiddenError

    own, other = agent_database.tenants
    engine = create_async_engine(_async_url(agent_database.engine.url.database))
    try:
        async with AsyncSession(engine) as session:
            guard = ProjectAccessGuard(session)
            await guard.project(own.project_id, own.actor_id)
            with pytest.raises(ForbiddenError):
                await guard.project(other.project_id, own.actor_id)
            rows = await session.scalars(select(DirectorToolCall.id).where(
                DirectorToolCall.project_id == own.project_id,
                DirectorToolCall.turn_id == own.turn_id,
            ))
            assert set(rows) == {own.tool_id}
    finally:
        await engine.dispose()


async def test_recovery_scans_include_agent_lease_expiry_and_scope_every_turn(
    agent_database: AgentDatabase,
) -> None:
    own = agent_database.tenants[0]
    expired = datetime.now(UTC) - timedelta(minutes=10)
    expected: dict[str, set[UUID]] = {"recoverable": set(), "reconcilable": set()}
    excluded: set[UUID] = set()
    with Session(agent_database.engine, expire_on_commit=False) as session:
        for kind in ("agent", "workflow"):
            for scan in expected:
                turn = _turn(
                    own,
                    turn_kind=kind,
                    status="thinking" if scan == "recoverable" else "awaiting_user",
                    deadline=expired if scan == "recoverable" else None,
                    node_run_ids=[] if scan == "recoverable" else [str(uuid4())],
                    engine_version="isolated-test",
                    state_schema_version="isolated-test",
                    runtime_execution_id=uuid4(),
                    runtime_revision=1,
                )
                session.add(turn)
                session.flush()
                if kind == "agent" and scan == "reconcilable":
                    # Agent Turns never reconcile through the runtime checkpoint scan.
                    excluded.add(turn.id)
                else:
                    expected[scan].add(turn.id)
        # A live worker lease is not a recovery candidate; the Turn stays adoptable.
        leased = _turn(
            own,
            turn_kind="agent",
            status="thinking",
            deadline=None,
            agent_lease_token=uuid4(),
            agent_lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            agent_control_epoch=1,
        )
        session.add(leased)
        # A queued Agent Turn with a future deadline is executable, not recoverable.
        queued = _turn(
            own,
            turn_kind="agent",
            status="queued",
            deadline=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(queued)
        # Existing-style creation keeps workflow defaults without invented context.
        legacy = DirectorTurn(
            project_id=own.project_id,
            workspace_id=own.workspace_id,
            actor_id=own.actor_id,
            scope_type="project",
            scope_entity_id=own.project_id,
            request_key="legacy-default",
            context_hash="d" * 64,
            status="completed",
        )
        session.add(legacy)
        session.commit()
        session.refresh(legacy)
        assert legacy.turn_kind == "workflow" and legacy.agent_control_epoch == 0
        assert legacy.thread_id is None and legacy.runtime_execution_id is None
    from app.access.work_scopes import (
        list_reconcilable_director_turn_scopes,
        list_recoverable_director_turn_scopes,
    )

    engine = create_async_engine(_async_url(agent_database.engine.url.database))
    try:
        async with AsyncSession(engine) as session:
            scans = {
                "recoverable": await list_recoverable_director_turn_scopes(
                    session, limit=50, stale_before=expired,
                ),
                "reconcilable": await list_reconcilable_director_turn_scopes(session, limit=50),
            }
            for name, rows in scans.items():
                actual = {turn for turn, scope in rows if scope.project_id == own.project_id}
                assert expected[name] <= actual
                assert not actual.intersection(excluded)
                assert leased.id not in actual and queued.id not in actual
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class AgentRuntime:
    database: AgentDatabase
    engine: AsyncEngine
    factory: async_sessionmaker[AsyncSession]
    actor_id: UUID
    workspace_id: UUID
    project_id: UUID
    thread_id: UUID

    def service(self) -> DirectorAgentService:
        return DirectorAgentService(
            self.factory,
            actor_id=self.actor_id,
            workspace_id=self.workspace_id,
            project_id=self.project_id,
        )


@pytest.fixture
async def agent_runtime(agent_database: AgentDatabase) -> AsyncIterator[AgentRuntime]:
    # Each scenario owns a project/thread; existing migration/RLS scenarios stay untouched.
    with Session(agent_database.engine, expire_on_commit=False) as session:
        actor = User(
            email=f"runtime-{uuid4()}@example.com",
            display_name="Owner",
            password_hash="x",
        )
        session.add(actor)
        session.flush()
        workspace = Workspace(owner_user_id=actor.id, name="Runtime")
        session.add(workspace)
        session.flush()
        project = Project(
            workspace_id=workspace.id,
            name="Concurrent culture",
            aspect_ratio="16:9",
            budget_limit=0,
            allow_external_cloud=True,  # Model transports in this fixture are synthetic.
        )
        session.add(project)
        session.commit()
    dbname = agent_database.engine.url.database
    assert dbname is not None
    engine = create_async_engine(_async_url(dbname))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    service = DirectorAgentService(
        factory,
        actor_id=actor.id,
        workspace_id=workspace.id,
        project_id=project.id,
    )
    try:
        thread = await service.open_thread(AgentThreadCreate())
        yield AgentRuntime(
            agent_database,
            engine,
            factory,
            actor.id,
            workspace.id,
            project.id,
            thread.id,
        )
    finally:
        await engine.dispose()


class BarrierModel:
    resolution = {"model_id": "isolated-fake-text", "deployment_revision": "fixed"}

    def __init__(self, *responses: AgentModelResponse) -> None:
        self.responses = list(responses)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def generate(self, **_kwargs) -> AgentModelResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.responses[min(self.calls - 1, len(self.responses) - 1)]


async def test_parallel_reads_share_turn_receipts_without_losing_order(agent_runtime, monkeypatch):
    class TwoReads:
        resolution = {"model_id": "isolated-parallel-fixture", "deployment_revision": "fixed"}

        async def generate(self, *, messages, **_kwargs):
            receipts = [message for message in messages if message.role == "tool"]
            if receipts:
                assert [message.tool_call_id for message in receipts] == ["project", "scenes"]
                assert all(json.loads(message.content)["ok"] for message in receipts)
                return AgentModelResponse(text="项目与场景已核对。")
            return AgentModelResponse(tool_calls=[
                AgentToolCall(name="project_get", call_id="project", arguments={}),
                AgentToolCall(name="scenes_list", call_id="scenes", arguments={"limit": 1}),
            ])

    runtime = agent_runtime
    original_read = ToolExecutor._read
    original_tool_step = DirectorAgentHarness._tool_step
    group_ms: list[int] = []
    evidence: dict[str, object] = {}

    async def read_with_fixed_wait(self, definition, *args, **kwargs):
        # Model two independent reads with the same I/O in each configuration.
        await asyncio.sleep(0.06)
        return await original_read(self, definition, *args, **kwargs)

    async def timed_tool_step(self, state):
        started = perf_counter()
        result = await original_tool_step(self, state)
        group_ms.append(round((perf_counter() - started) * 1000))
        return result

    monkeypatch.setattr(ToolExecutor, "_read", read_with_fixed_wait)
    monkeypatch.setattr(DirectorAgentHarness, "_tool_step", timed_tool_step)
    for mode in ("serial", "parallel"):
        latencies: dict[str, list[int]] = {"project_get": [], "scenes_list": []}
        group_ms.clear()
        with monkeypatch.context() as config:
            if mode == "serial":
                config.setattr("app.director.agent_harness.INDEPENDENT_READS", frozenset())
            for index in range(5):
                response = await _submit(
                    runtime.service(), runtime.thread_id,
                    AgentRequest(content="核对项目和场景", request_key=f"{mode}-reads-{index}"),
                    model=TwoReads(),
                )
                assert response.status == "completed", response.stop_reason
                async with runtime.factory() as session:
                    receipts = list(await session.scalars(select(DirectorToolCall).where(
                        DirectorToolCall.turn_id == response.turn_id,
                    ).order_by(DirectorToolCall.step)))
                assert [(row.step, row.call_id) for row in receipts] == [
                    (1, "project"), (2, "scenes"),
                ]
                for row in receipts:
                    assert row.status == "completed"
                    assert row.result["observed_versions"] == {f"project:{runtime.project_id}": 1}
                    latencies[row.tool_name].append(row.result["latency_ms"])
        assert len(group_ms) == 5
        evidence[mode] = {
            "batch_p95_ms": percentile95(group_ms),
            "tool_p95_ms": {name: percentile95(values) for name, values in latencies.items()},
        }
    print(json.dumps(evidence))


async def test_effect_report_reads_scoped_receipts_and_backfills_only_single_calls(agent_runtime):
    runtime = agent_runtime
    script = Path(__file__).parents[3] / "scripts" / "agent_metrics_report.py"
    definition = importlib.util.spec_from_file_location("agent_metrics_report", script)
    assert definition is not None and definition.loader is not None
    metrics = importlib.util.module_from_spec(definition)
    definition.loader.exec_module(metrics)

    tenant, other = runtime.database.tenants
    async with runtime.factory.begin() as session:
        # The module fixture also owns an older receipt without a recorded duration.
        start = await session.scalar(select(func.now()))
        single = _turn(
            tenant, model_resolution={"text_context_budget": {"context_window_tokens": 1000}},
            intent_snapshot={"intent": "supplement", "goal_state": {}, "tools": ["project_get"]},
            response_summary={"model_calls": 1, "tool_calls": 1},
            token_usage={"prompt_tokens": 600},
        )
        multiple = _turn(
            tenant, model_resolution={"text_context_budget": {"context_window_tokens": 1000}},
            intent_snapshot={"intent": "create_goal", "tools": []},
            response_summary={"model_calls": 2, "tool_calls": 0},
            token_usage={"prompt_tokens": 600},
        )
        separate = _turn(other, response_summary={"model_calls": 1})
        session.add_all((single, multiple, separate))
        await session.flush()
        session.add(_tool(tenant, turn_id=single.id, result={
            "ok": True, "observed_versions": {f"project:{tenant.project_id}": 1},
            "provenance": {"risk": "READ"}, "latency_ms": 7,
        }))
        session.add(_tool(other, turn_id=separate.id, result={
            "ok": True, "observed_versions": {f"project:{other.project_id}": 1},
            "provenance": {"risk": "READ"}, "latency_ms": 120,
        }))

    database = runtime.database.engine.url.database
    assert database is not None
    async def read_report(since=start, limit=20):
        return await metrics.report(
            _async_url(database), tenant.project_id, since, limit, {"project_get": 10},
        )

    historical = await read_report(datetime.now(UTC) - timedelta(hours=1))
    assert historical["tool_latency"]["P8"] is None
    assert historical["tool_latency"]["missing_latency"]["project_get"] >= 1
    report = await read_report()
    rows = {row["turn_id"]: row for row in report["turns"]}
    assert str(separate.id) not in rows
    assert rows[str(single.id)]["facts_read"] == 1
    assert rows[str(single.id)]["utilization"] == 0.6
    assert rows[str(single.id)]["nonzero_tool_completion"] is True
    assert rows[str(multiple.id)]["nonzero_tool_completion"] is None
    assert rows[str(multiple.id)]["utilization"] is None
    assert report["tool_latency"]["P8"] is True

    async with runtime.factory.begin() as session:
        failed = _turn(
            tenant, intent_snapshot={"intent": "create_goal", "tools": ["project_get"]},
            response_summary={"tool_calls": 1},
        )
        late = _turn(tenant, response_summary={
            "tool_calls": 2,
            "context": {"prompt_tokens": 500, "window_tokens": 1000,
                        "prompt_bytes": 2000, "tools_schema_bytes": 200},
        })
        session.add_all([failed, late])
        await session.flush()
        versions = {f"project:{tenant.project_id}": 1}
        session.add(_tool(tenant, turn_id=failed.id, result={"ok": False, "latency_ms": 900}))
        session.add(_tool(
            tenant, turn_id=late.id, step=1, tool_name="project_delivery_plan_propose",
            result={"ok": True, "observed_versions": versions, "latency_ms": 4,
                    "provenance": {"risk": "PROPOSE"}, "data": {"plan_id": str(uuid4())}},
        ))
        session.add(_tool(tenant, turn_id=late.id, step=2, result={
            "ok": True, "observed_versions": versions,
            "provenance": {"risk": "READ"}, "latency_ms": 5,
        }))
    updated = await read_report()
    rows = {row["turn_id"]: row for row in updated["turns"]}
    assert rows[str(failed.id)]["nonzero_tool_completion"] is False
    assert rows[str(late.id)]["proposal_targets_read"] is False
    assert rows[str(late.id)]["proposal_reads"]["unread"] == 1
    assert updated["proposal_turns"] == {
        "total": 1, "in_bounds": 1, "context_unknown": 0,
        "prior_read_verified": 0, "unknown": 0, "in_bounds_but_unread": 1,
    }
    assert updated["tool_latency"]["P8"] is None
    assert updated["tool_latency"]["failures"] == {"project_get": 1}
    limited = await read_report(limit=1)
    assert limited["sample"] == {"returned": 1, "truncated": True}

    async with runtime.factory.begin() as session:
        five = _turn(tenant, response_summary={"tool_calls": 3})
        episode = Episode(project_id=tenant.project_id, episode_number=40)
        session.add_all([five, episode])
        await session.flush()
        scene = Scene(
            episode_id=episode.id, scene_number=1, location_name="Bridge", time_of_day="day",
        )
        session.add(scene)
        await session.flush()
        statuses = ("accepted", "accepted", "rejected", "stale")
        shots = [
            Shot(
                project_id=tenant.project_id, scene_id=scene.id,
                shot_number=index, sort_order=index, version=2, visual_description="Bridge",
                image_prompt="safe synthetic match" if index == 1 else "manual correction",
            )
            for index in range(1, 6)
        ]
        proposal = DirectorProposal(
            project_id=tenant.project_id, thread_id=tenant.thread_id, created_by=tenant.actor_id,
            scope_type="scene", scope_entity_id=scene.id,
        )
        session.add_all([*shots, proposal])
        await session.flush()
        items = [
            DirectorProposalItem(
                project_id=tenant.project_id, proposal_id=proposal.id, status=status,
                command="shot.update_image_prompt", expected_target_version=1,
                payload={"shot_id": str(shot.id), "image_prompt": "safe synthetic match"},
            )
            for shot, status in zip(shots[:4], statuses, strict=True)
        ]
        session.add_all(items)
        await session.flush()
        versions = {f"shot:{shot.id}": 1 for shot in shots}
        session.add_all([
            _tool(tenant, turn_id=five.id, tool_name="shots_list", result={
                "ok": True, "observed_versions": versions, "provenance": {"risk": "READ"},
            }),
            _tool(tenant, turn_id=five.id, step=2, tool_name="shot_prompt_propose", result={
                "ok": False, "error": {"code": "ShotPromptCoverageRequired"},
                "provenance": {"risk": "PROPOSE"},
            }),
            _tool(tenant, turn_id=five.id, step=3, tool_name="shot_prompt_propose", result={
                "ok": True, "observed_versions": versions, "provenance": {"risk": "PROPOSE"},
                "data": {
                    "target_shot_ids": [str(shot.id) for shot in shots[:4]],
                    "proposal_item_ids": [str(item.id) for item in items],
                    "kept_shots": [
                        {"shot_id": str(shots[4].id), "rationale": "private kept reason"},
                    ],
                },
            }),
        ])
    reviewed = await read_report()
    review = next(row for row in reviewed["turns"] if row["turn_id"] == str(five.id))
    assert review["proposal_targets_read"] is True and review["proposal_reads"]["targets"] == 4
    assert review["shot_prompt_review"] == {
        "kept": 1, "blocked": {"ShotPromptCoverageRequired": 1},
        "decisions": {"accepted": 2, "rejected": 1, "stale": 1},
        "accepted_current_prompt": {"matches": 1, "differs": 1},
    }
    rendered = json.dumps(reviewed, ensure_ascii=False)
    assert "private kept reason" not in rendered and "manual correction" not in rendered


async def _cancel_pending(*tasks: asyncio.Task) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _submit(
    service: DirectorAgentService,
    thread_id: UUID,
    request: AgentRequest,
    *,
    model: object,
    expect_created: bool = True,
) -> AgentTurnResult:
    """Accept durably, then adopt and execute as the single worker owner."""
    acceptance, created = await service.accept(thread_id, request, model=model)
    if expect_created:
        assert created
    return await service.execute_queued(
        acceptance.turn_id,
        model=model,
    )


@pytest.mark.parametrize("reads", [2, 32])
async def test_director_request_journal_bind_bytes(agent_runtime, reads):
    """Measure actual text/JSON parameters submitted by the short and long Worker turns."""
    runtime = agent_runtime
    async with runtime.factory.begin() as session:
        episode = Episode(project_id=runtime.project_id, episode_number=1)
        session.add(episode)
        await session.flush()
        scene = Scene(
            episode_id=episode.id, scene_number=1, location_name="Bridge", time_of_day="day",
        )
        session.add(scene)
        await session.flush()
        shots = [
            Shot(
                project_id=runtime.project_id, scene_id=scene.id,
                shot_number=number, sort_order=number,
                visual_description=f"Shot {number}. " + "Synthetic bridge-detail evidence. " * 13,
            )
            for number in range(1, reads + 1)
        ]
        session.add_all(shots)
        await session.flush()
        shot_ids = [shot.id for shot in shots]
    actions = [
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id=f"read-{number}", name="shot_get", arguments={"shot_id": str(shot_id)},
        )])
        for number, shot_id in enumerate(shot_ids, 1)
    ]
    model = ScriptedModel(*actions, AgentModelResponse(text="Review complete."))
    table_names = (
        "director_turns", "director_invocations", "director_tool_calls", "director_messages",
        "director_tool_contracts", "director_request_fragments",
    )
    text_bytes: Counter[str] = Counter()
    statements: Counter[str] = Counter()
    request_bytes: list[int] = []

    def count_parameters(_conn, _cursor, _statement, parameters, context, executemany):
        if not (context.isinsert or context.isupdate):
            return
        compiled = context.compiled
        table_name = getattr(getattr(compiled.statement, "table", None), "name", None)
        if table_name not in table_names:
            return
        statements[table_name] += 1
        for row in parameters if executemany else [parameters]:
            text_bytes[table_name] += sum(
                len(value.encode("utf-8")) for value in row if isinstance(value, str)
            )
            names = compiled.positiontup
            if table_name == "director_turns" and "response_summary" in names:
                summary = json.loads(row[names.index("response_summary")])
                assert "passes" not in summary.get("context", {})
            if table_name == "director_invocations" and "request_snapshot" in names:
                snapshot = row[names.index("request_snapshot")]
                assert isinstance(snapshot, str)
                request_bytes.append(len(snapshot.encode("utf-8")))

    event.listen(runtime.engine.sync_engine, "before_cursor_execute", count_parameters)
    try:
        result = await _submit(
            runtime.service(), runtime.thread_id,
            AgentRequest(content="Inspect the synthetic shots.", request_key="journal-bytes",
                         limits={"context_bytes": 128000}),
            model=model,
        )
    finally:
        event.remove(runtime.engine.sync_engine, "before_cursor_execute", count_parameters)
    assert (result.status, result.tool_calls, result.model_calls) == ("completed", reads, reads + 1)
    assert len(request_bytes) == reads + 1
    assert set(text_bytes) == set(table_names)
    async with runtime.factory() as session:
        journal = InvocationService(session)
        invocations = await journal.list_for_turn(
            project_id=runtime.project_id, turn_id=result.turn_id,
        )
        original_bytes = 0
        for row in invocations:
            original_bytes += len(json.dumps(await journal.read_request(row)).encode())
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None and turn.response_summary["context"]["pass_count"] == reads + 1
        control = await session.get(DirectorRuntimeControl, turn.runtime_execution_id)
        assert control is not None and control.checkpoint_ref is None
        bound = f"dramaforge:{turn.project_id}:{turn.id}:%"
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            assert await session.scalar(text(
                f"SELECT count(*) FROM director_runtime_checkpoints.{table} "
                "WHERE thread_id LIKE :key"
            ), {"key": bound}) == 0
        context = await journal.context_evidence(turn)
        assert context is not None
        assert [row["step"] for row in context["passes"]] == list(range(1, reads + 2))
    packed_bytes = (
        sum(request_bytes) + text_bytes["director_request_fragments"]
        + text_bytes["director_tool_contracts"]
    )
    if reads == 32:
        assert packed_bytes < original_bytes / 3
    print("Director Worker journal bytes:", json.dumps({
        "reads": reads, "statements": dict(statements), "text_json_bind_bytes": dict(text_bytes),
        "request_snapshot_bytes": sum(request_bytes),
        "reconstructed_inline_request_bytes": original_bytes,
        "request_and_contract_bind_bytes": packed_bytes,
        "first_request_bytes": request_bytes[0], "last_request_bytes": request_bytes[-1],
    }, sort_keys=True))


@pytest.fixture(scope="module")
def memory_pg_settings(agent_database: AgentDatabase) -> Iterator[Settings]:
    # The quality database creator owns the schema. Give the Agent worker
    # store the same disposable, non-owner login for this module's isolated database.
    dbname = agent_database.engine.url.database
    assert dbname is not None
    role = f"df_memory_{uuid4().hex}"
    password = uuid4().hex
    grants = (
        "USAGE ON SCHEMA public, app",
        "SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public",
        "USAGE ON ALL SEQUENCES IN SCHEMA public",
    )
    with agent_database.engine.begin() as connection:
        connection.exec_driver_sql(
            f"CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT PASSWORD '{password}'"
        )
        for grant in grants:
            connection.exec_driver_sql(f"GRANT {grant} TO {role}")
    try:
        target = _async_url(dbname).rsplit("@", 1)[-1]
        yield Settings(database_url=f"postgresql+asyncpg://{role}:{password}@{target}")
    finally:
        with agent_database.engine.begin() as connection:
            for grant in reversed(grants):
                connection.exec_driver_sql(f"REVOKE {grant} FROM {role}")
            connection.exec_driver_sql(f"DROP ROLE {role}")


@pytest.fixture
async def memory_runtime(agent_runtime, memory_pg_settings) -> AsyncIterator[AgentRuntime]:
    engine = create_async_engine(memory_pg_settings.database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            assert await session.scalar(text("""
                SELECT NOT r.rolsuper AND NOT r.rolbypassrls AND r.oid <> d.datdba
                   AND r.oid <> (SELECT relowner FROM pg_class
                                  WHERE oid = 'public.director_turns'::regclass)
                  FROM pg_roles r, pg_database d
                 WHERE r.rolname = current_user AND d.datname = current_database()
            """)) is True
        yield replace(agent_runtime, engine=engine, factory=factory)
    finally:
        await engine.dispose()


_FILM_RULE = "全片禁用钟楼航拍"
_NEW_RULE = "全片改为禁用俯拍水面"


async def _inherit_film_rule(runtime: AgentRuntime):
    shot_id = _seed_proposal_shot(runtime)
    service = runtime.service()
    child = await service.open_thread(AgentThreadCreate(scope_type="shot", scope_entity_id=shot_id))
    result = await _submit(service, runtime.thread_id, AgentRequest(
        content=_FILM_RULE, request_key="pin-rule",
        ui_context={"selected_refs": [{"kind": "shot", "id": shot_id}]},
    ), model=ScriptedModel(_memory_reply("已记下", [
        _note("constraint", "current_user", _FILM_RULE),
    ])))
    assert result.status == "completed" and result.memory_status == "updated"
    [rule] = (await service.read_thread(runtime.thread_id))["memory"].items
    assert (rule.status, rule.scope_type, rule.scope_entity_id) == (
        "active", "project", runtime.project_id,
    )
    assert rule.source_thread_id == runtime.thread_id and rule.quotes == [_FILM_RULE]
    return child.id, rule


async def _change_film_rule(runtime: AgentRuntime, item_id: str, change: str) -> None:
    if change == "forget":
        wording = "忘记钟楼的限制"
        response = _memory_reply("已忘记", forget=[{
            "item_id": item_id, "evidence": {"source": "current_user", "quote": wording},
        }])
    else:
        wording = _NEW_RULE
        response = _memory_reply("已替换", [
            _note("constraint", "current_user", wording, replaces=[item_id]),
        ])
    result = await _submit(runtime.service(), runtime.thread_id, AgentRequest(
        content=wording, request_key=f"parent-{change}",
    ), model=ScriptedModel(response))
    assert result.status == "completed" and result.memory_status == "updated"


def _read_response(tool: str, call_id: str, **arguments) -> AgentModelResponse:
    return AgentModelResponse(tool_calls=[
        AgentToolCall(name=tool, call_id=call_id, arguments=arguments),
    ])


async def _assert_fenced(runtime, turn_id, result, *, calls, reads):
    assert result.status == "stale" and result.stop_reason == "context_stale"
    assert not result.assistant_message_id and not result.proposal_ids
    async with runtime.factory() as session:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn.status == "stale" and "assistant_message_id" not in turn.output_snapshot
        assert await session.scalar(select(func.count(DirectorMessage.id)).where(
            DirectorMessage.turn_id == turn_id, DirectorMessage.role == "assistant",
        )) == 0
        for record, count in ((DirectorInvocation, calls), (DirectorToolCall, reads)):
            statuses = list(await session.scalars(select(record.status).where(
                record.turn_id == turn_id,
            )))
            assert statuses == ["completed"] * count


@pytest.mark.parametrize(("boundary", "change"), [
    ("accepted", "replace"), ("inflight", "forget"), ("read", "replace"),
])
async def test_inherited_rule_change_fences_shot_turn(
    memory_runtime, monkeypatch, boundary, change,
):
    runtime = memory_runtime
    child, rule = await _inherit_film_rule(runtime)
    ready, release = asyncio.Event(), asyncio.Event()

    class ChildModel(ScriptedModel):
        async def generate(self, **kwargs):
            answer = await super().generate(**kwargs)
            if boundary == "inflight":
                ready.set()
                await release.wait()
            return answer

    if boundary == "read":
        step = DirectorAgentHarness._tool_step

        async def pause_after_commit(self, state):
            result = await step(self, state)
            ready.set()
            await release.wait()
            return result

        monkeypatch.setattr(DirectorAgentHarness, "_tool_step", pause_after_commit)
    late = AgentModelResponse(text=f"迟到的答复包含{_FILM_RULE}")
    model = ChildModel(
        _read_response("history_search", "read-rule", query="钟楼") if boundary == "read" else late,
        late,
    )
    accepted, created = await runtime.service().accept(child, AgentRequest(
        content="核对本镜限制", request_key="child-turn",
    ), model=model)
    assert created
    async with runtime.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert turn.intent_snapshot["conversation_memory_selection"]["inherited_ids"] == [rule.id]

    async def execute():
        return await runtime.service().execute_queued(
            accepted.turn_id, model=model,
        )

    if boundary == "accepted":
        await _change_film_rule(runtime, rule.id, change)
        result = await execute()
    else:
        running = asyncio.create_task(execute())
        try:
            async with asyncio.timeout(20):
                await ready.wait()
                memory = _visible_memory(model)
                assert memory["inherited_read_only"] == [rule.id]
                [note] = memory["items"]
                assert note["id"] == rule.id and note["quotes"] == [_FILM_RULE]
                if boundary == "read":
                    async with runtime.factory() as session:
                        row = await session.scalar(select(DirectorToolCall).where(
                            DirectorToolCall.turn_id == accepted.turn_id,
                            DirectorToolCall.call_id == "read-rule",
                        ))
                        assert row.status == "completed" and row.result["ok"]
                        [hit] = row.result["data"]["hits"]
                        assert hit["excerpt"] == _FILM_RULE
                        assert hit["scope_type"] == "project"
                        assert hit["scope_entity_id"] == str(runtime.project_id)
                        assert hit["source_thread_id"] == str(runtime.thread_id)
                        assert hit["message_id"] == str(rule.evidence_message_ids[0])
                await _change_film_rule(runtime, rule.id, change)
                release.set()
                result = await running
        finally:
            release.set()
            await _cancel_pending(running)
    # A fresh worker observing the stale turn cannot publish or resubmit it.
    assert await execute() == result
    assert len(model.calls) == (0 if boundary == "accepted" else 1)
    await _assert_fenced(
        runtime, accepted.turn_id, result, calls=len(model.calls), reads=int(boundary == "read"),
    )
    fresh = ScriptedModel(
        _read_response("history_search", "search-again", query="钟楼"),
        AgentModelResponse(text="已重新核对"),
    )
    followup = await _submit(runtime.service(), child, AgentRequest(
        content="重新核对本镜要求", request_key="reread",
    ), model=fresh)
    assert followup.status == "completed" and len(fresh.calls) == 2
    assert all(_FILM_RULE not in row.content for call in fresh.calls for row in call["messages"])
    receipt = json.loads(fresh.calls[-1]["messages"][-1].content)
    assert receipt["ok"] and receipt["data"]["hits"] == []
    expected = [] if change == "forget" else [[_NEW_RULE]]
    assert [note["quotes"] for note in _visible_memory(fresh)["items"]] == expected


async def _halt_after_reads(runtime, thread_id, *responses):
    # A known refusal after completed reads is resumable with no ambiguous submission.
    model = ScriptedModel(*responses, ValidationAppError("synthetic rejection", details={
        "code": "DIRECTOR_AGENT_MODEL_FAILED", "provider_code": "quota_exhausted",
    }))
    service = runtime.service()
    accepted, created = await service.accept(thread_id, AgentRequest(
        content="查阅后继续讨论", request_key="checkpoint-source",
    ), model=model)
    assert created
    halted = await service.execute_queued(accepted.turn_id, model=model)
    assert halted.stop_reason == "quota_exhausted" and len(model.calls) == len(responses) + 1
    assert halted.halt_receipt and halted.halt_receipt.can_resume and halted.retry_candidate
    return halted, model


@pytest.mark.parametrize("when", ["before_retry", "before_restore"])
async def test_forgotten_ancestor_cannot_return_from_read_continuation(
    memory_runtime, when,
):
    runtime = memory_runtime
    child, rule = await _inherit_film_rule(runtime)
    halted, source = await _halt_after_reads(
        runtime, child,
        _read_response("history_search", "find-rule", query="钟楼"),
    )
    [hit] = json.loads(source.calls[-1]["messages"][-1].content)["data"]["hits"]
    assert hit["excerpt"] == _FILM_RULE and hit["message_id"] == str(rule.evidence_message_ids[0])
    resumed = ScriptedModel(AgentModelResponse(text="不应收到旧回执"))

    async def retry():
        return await runtime.service().retry_failed(
            halted.turn_id, expected_revision=halted.version, request_key="checkpoint-retry",
            model=resumed,
        )

    if when == "before_retry":
        await _change_film_rule(runtime, rule.id, "forget")
        with pytest.raises(ConflictError) as refusal:
            await retry()
        assert refusal.value.details["code"] == "CONTEXT_STALE"
        assert refusal.value.details["request_accepted"] is False
        async with runtime.factory() as session:
            assert await session.scalar(select(DirectorTurn.id).where(
                DirectorTurn.thread_id == child, DirectorTurn.request_key == "checkpoint-retry",
            )) is None
    else:
        retry_turn, created = await retry()
        assert created and retry_turn.turn_id != halted.turn_id
        await _change_film_rule(runtime, rule.id, "forget")
        result = await runtime.service().execute_queued(
                retry_turn.turn_id, model=resumed,
            )
        await _assert_fenced(runtime, retry_turn.turn_id, result, calls=0, reads=0)
    assert not resumed.calls
    async with runtime.factory() as session:
        original = await session.get(DirectorTurn, halted.turn_id)
        assert original.status == "failed" and original.revision == halted.version
        assert await session.scalar(select(func.count(DirectorToolCall.id)).where(
            DirectorToolCall.turn_id == halted.turn_id,
        )) == 1


@pytest.fixture
async def library_lookup(memory_runtime):
    runtime = memory_runtime
    topic = "燕尾榫"
    passage = f"{topic}修缮档案记载，隐蔽的燕尾榫上刻有松纹。"
    async with runtime.factory.begin() as session:
        actor = await session.get(User, runtime.actor_id)
        receipt = await KnowledgeService(session, actor=actor).create_entry(
            workspace_id=runtime.workspace_id, kind="summary", title=f"{topic}修缮纪要",
            body={"text": passage}, allowed_uses=None, public_source_notes=[], source_links=[],
            operation="publish", request_key="checkpoint-library", allow_ai=True,
        )

    async def revoke(turn_id):
        # Check a separately committed receipt, then change the original authorization.
        async with runtime.factory.begin() as session:
            row = await session.scalar(select(DirectorToolCall).where(
                DirectorToolCall.turn_id == turn_id, DirectorToolCall.call_id == "lookup",
            ))
            assert row.status == "completed" and row.result["ok"]
            [found] = row.result["data"]["items"]
            assert found["text"] == passage
            assert found["citation"]["doc_id"] == str(receipt.entry_id)
            entry = await session.get(KnowledgeEntry, receipt.entry_id)
            assert entry.allow_ai
            entry.allow_ai = False

    lookup = _read_response(
        "knowledge_search", "lookup", query=topic, scope="institution", top_k=1,
    )
    return passage, lookup, revoke


@pytest.mark.parametrize("when", ["after_read", "inflight", "before_restore"])
async def test_revoked_library_passage_never_reaches_another_model_call(
    memory_runtime, library_lookup, monkeypatch, when,
):
    runtime = memory_runtime
    passage, lookup, revoke = library_lookup
    if when != "before_restore":
        service = runtime.service()

        class LibraryModel(ScriptedModel):
            async def generate(self, **kwargs):
                response = await super().generate(**kwargs)
                if when == "inflight" and len(self.calls) == 2:
                    await revoke(accepted.turn_id)
                return response

        model = LibraryModel(lookup, AgentModelResponse(text=f"根据资料，{passage}"))
        accepted, created = await service.accept(runtime.thread_id, AgentRequest(
            content="查阅榫卯修缮档案", request_key="library-before-send",
        ), model=model)
        assert created
        step = DirectorAgentHarness._tool_step

        async def revoke_after_commit(self, state):
            result = await step(self, state)
            await revoke(accepted.turn_id)
            return result

        if when == "after_read":
            monkeypatch.setattr(DirectorAgentHarness, "_tool_step", revoke_after_commit)
        result = await service.execute_queued(
            accepted.turn_id, model=model,
        )
        assert len(model.calls) == (1 if when == "after_read" else 2)
        if when == "inflight":
            assert passage in model.calls[1]["messages"][-1].content
        await _assert_fenced(runtime, accepted.turn_id, result, calls=len(model.calls), reads=1)
        return

    halted, source = await _halt_after_reads(
        runtime, runtime.thread_id,
        _read_response("project_get", "safe-project"), lookup,
    )
    assert passage in source.calls[-1]["messages"][-1].content
    model = ScriptedModel(AgentModelResponse(text="仅根据当前仍然允许的项目回执继续。"))
    retry, created = await runtime.service().retry_failed(
        halted.turn_id, expected_revision=halted.version, request_key="library-restore",
        model=model,
    )
    assert created
    await revoke(halted.turn_id)
    result = await runtime.service().execute_queued(
            retry.turn_id, model=model,
        )
    assert result.status == "completed" and len(model.calls) == 1
    messages = model.calls[0]["messages"]
    assert all(passage not in row.content for row in messages)
    [safe] = json.loads(messages[0].content)["completed_reads"]
    assert safe["tool"] == "project_get" and safe["result"]["id"] == str(runtime.project_id)
    async with runtime.factory() as session:
        assert await session.scalar(select(func.count(DirectorToolCall.id)).where(
            DirectorToolCall.turn_id == retry.turn_id,
        )) == 0
        invocation = await session.scalar(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == retry.turn_id,
        ))
        assert not read_source_basis(invocation.request_snapshot["source_basis"]).library_refs


@pytest.mark.skipif(not os.environ.get("TEST_DIRECTOR_REDIS_URL"), reason="isolated Redis required")
@pytest.mark.parametrize("withdraw", [True, False])
async def test_library_answer_waits_for_settlement_in_stream_and_snapshot(
    memory_runtime, library_lookup, monkeypatch, withdraw,
):
    runtime = memory_runtime
    passage, lookup, revoke = library_lookup
    answer = AgentModelResponse(text=f"根据资料，{passage}", usage={"completion_tokens": 23})
    settings = Settings(app_env="development", redis_url=os.environ["TEST_DIRECTOR_REDIS_URL"])
    topic = f"dramaforge:test:director:{uuid4().hex}"
    monkeypatch.setattr(stream_emitter, "DIRECTOR_TURN_STREAM", topic)

    async def snapshot():
        async with runtime.factory() as session:
            return await read_turn_stream_snapshot(session, scope=scope, settings=settings)

    class LibraryModel(ScriptedModel):
        async def generate(self, **kwargs):
            response = await super().generate(**kwargs)
            if len(self.calls) == 2:
                await kwargs["on_answer_delta"]("根据资料，")
                if withdraw:
                    await revoke(accepted.turn_id)
                await kwargs["on_answer_delta"](passage)
                self.live = await snapshot()
            return response

    model = LibraryModel(lookup, answer)
    service = runtime.service()
    accepted, created = await service.accept(runtime.thread_id, AgentRequest(
        content="查阅榫卯修缮档案", request_key="library-stream",
    ), model=model)
    assert created
    scope = TurnStreamScope(
        runtime.workspace_id, runtime.project_id, runtime.actor_id, accepted.turn_id,
    )
    async with Redis.from_url(settings.redis_url, decode_responses=True) as redis:
        try:
            stream = TurnStreamEmitter(redis, scope)
            result = await service.execute_queued(
                accepted.turn_id, model=model, stream=stream,
            )
            await stream.notify_changed()  # Drain even a delta queued just before model return.
            frames = [json.loads(row["payload"]) for _, row in await redis.xrange(topic)]
            kinds = [frame["kind"] for frame in frames]
            assert {"thinking_step", "tool_call", "tool_result", "metrics"} <= set(kinds)
            assert kinds[-1] == "state_changed" and "token_delta" not in kinds
            assert passage not in json.dumps(frames, ensure_ascii=False)
            assert await redis.hget(scope.answer_key, "text") is None
            assert model.live.status == "thinking" and model.live.text is None
            [operation] = model.live.operations
            assert (operation.tool_name, operation.status) == ("knowledge_search", "completed")
            final = await snapshot()
            assert final.status == ("stale" if withdraw else "completed")
            assert final.text == (None if withdraw else answer.text)
        finally:
            await redis.delete(topic, scope.answer_key)

    assert await runtime.service().execute_queued(
        accepted.turn_id, model=model,
    ) == result
    assert len(model.calls) == 2 and passage in model.calls[1]["messages"][-1].content
    async with runtime.factory() as session:
        invocation = await session.get(DirectorInvocation, model.calls[1]["invocation_id"])
        assert invocation.turn_id == accepted.turn_id and invocation.status == "completed"
        assert invocation.validated_output["text"] == answer.text
        assert invocation.token_usage == answer.usage
        assert invocation.response_summary["context_metrics"]["ttfb_ms"] >= 0
    if withdraw:
        await _assert_fenced(runtime, accepted.turn_id, result, calls=2, reads=1)


async def test_history_search_recalls_chinese_transcript_outside_the_prompt(agent_runtime):
    runtime = agent_runtime
    service = runtime.service()
    async with runtime.factory() as session:
        expected_at = None
        for index in range(23):
            turn_id = uuid4()
            started = datetime(2026, 11, 9, tzinfo=UTC) + timedelta(minutes=index)
            session.add(DirectorTurn(
                id=turn_id, actor_id=runtime.actor_id, workspace_id=runtime.workspace_id,
                project_id=runtime.project_id, thread_id=runtime.thread_id, turn_kind="agent",
                scope_type="project", scope_entity_id=runtime.project_id, status="completed",
                request_key=f"search-history-{index}", context_hash="b" * 64,
                response_summary={"source_basis": AgentSourceBasis().model_dump(mode="json")},
                created_at=started,
            ))
            await session.flush()
            for ordinal, role in enumerate(("user", "assistant")):
                message = DirectorMessage(
                    id=uuid4(), project_id=runtime.project_id, thread_id=runtime.thread_id,
                    turn_id=turn_id, role=role, ordinal=ordinal,
                    content=("上一轮我否决了航拍镜头，请保留石桥原有拱洞。"
                             if (index, ordinal) == (0, 0) else f"讨论记录 {index}-{ordinal}"),
                )
                session.add(message)
                if (index, ordinal) == (0, 0):
                    expected_turn, expected_message, expected_at = turn_id, message.id, started
        await session.commit()

    class SearchModel:
        resolution = {"model_id": "isolated-history-fixture", "deployment_revision": "fixed"}

        async def generate(self, *, messages, **_kwargs):
            receipt = next((m for m in messages if m.role == "tool"), None)
            if receipt is not None:
                result = json.loads(receipt.content)
                assert result["ok"], result
                assert result["data"]["hits"] == [{
                    "turn_id": str(expected_turn), "message_id": str(expected_message),
                    "source_thread_id": str(runtime.thread_id),
                    "scope_type": "project", "scope_entity_id": str(runtime.project_id),
                    "role": "user", "excerpt": "上一轮我否决了航拍镜头，请保留石桥原有拱洞。",
                    # A hit also says when its turn started.
                    "at": expected_at.astimezone(UTC).isoformat(),
                }]
                return AgentModelResponse(text=f"你否决了航拍镜头。出处 {expected_message}")
            assert all("否决了航拍镜头" not in message.content for message in messages)
            return AgentModelResponse(tool_calls=[AgentToolCall(
                name="history_search", call_id="search", arguments={"query": "航拍镜头"},
            )])

    result = await _submit(
        service, runtime.thread_id, AgentRequest(
            content="之前否决的是哪种镜头？请找与航拍有关的记录。",
            request_key="use-history-search",
        ), model=SearchModel(),
    )
    assert result.status == "completed", result.stop_reason


async def test_director_cites_only_current_authorized_chinese_library_passages(agent_runtime):
    runtime = agent_runtime
    public_text = "老桥志记载，石拱桥每年春末由镇民合力修缮。"
    private_text = "老桥老桥老桥禁止送入模型的内部档案内容。"
    async with runtime.factory() as session, session.begin():
        actor = await session.get(User, runtime.actor_id)
        project = await session.get(Project, runtime.project_id)
        assert actor is not None and project is not None
        project.allow_external_cloud = True  # The synthetic model exercises the cloud path.
        knowledge = KnowledgeService(session, actor=actor)
        entries = []
        for allowed, text in ((True, public_text), (False, private_text)):
            title = "老桥修缮纪要" if allowed else "只供本地查看的老桥档案"
            receipt = await knowledge.create_entry(
                workspace_id=runtime.workspace_id, kind="summary", title=title,
                body={"text": text}, allowed_uses=None,
                public_source_notes=[], source_links=[], operation="publish",
                request_key=f"director-library-{'public' if allowed else 'private'}",
                allow_ai=allowed,
            )
            entries.append(receipt.entry_id)

    class LibraryModel:
        resolution = BarrierModel.resolution
        calls = 0
        passage = None
        tool_result = None
        instructed = False

        async def generate(self, *, messages, tools, **_kwargs):
            self.calls += 1
            assert any(tool["function"]["name"] == "knowledge_search" for tool in tools)
            assert all(private_text not in message.content for message in messages)
            if self.calls == 1:
                self.instructed = any(
                    "first call knowledge_search" in message.content for message in messages
                )
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="find-bridge", name="knowledge_search",
                    arguments={"query": "老桥", "scope": "institution", "top_k": 4},
                )])
            assert messages[-1].role == "tool"
            self.tool_result = json.loads(messages[-1].content)
            [item] = self.tool_result["data"]["items"]
            assert item["text"] == public_text
            self.passage = item["citation"]
            return AgentModelResponse(text=json.dumps({
                "protocol": "dramaforge_reply_v1",
                "answer": "石拱桥每年春末由镇民合力修缮。",
                "citations": [self.passage["chunk_id"], str(uuid4())],
            }, ensure_ascii=False))

    model = LibraryModel()
    service = runtime.service()
    result = await _submit(service, runtime.thread_id, AgentRequest(
        content="查查资料，老桥是什么时候修缮的？",
        request_key="director-library-search",
    ), model=model)
    assert result.status == "completed", (result.stop_reason, model.calls, model.tool_result)
    assert model.calls == 2 and model.instructed
    assert model.passage["doc_id"] == str(entries[0])
    assert model.passage["locator"] == "第 1 段"
    thread = await service.read_thread(runtime.thread_id)
    assert thread["messages"][-1]["citations"] == [model.passage]
    async with runtime.factory() as session, session.begin():
        turn = await session.get(DirectorTurn, result.turn_id)
        project = await session.get(Project, runtime.project_id)
        assert turn is not None and project is not None
        original = read_source_basis(turn.response_summary["source_basis"])
        [grant] = await freeze_media_context_sources(
            session, basis=original, project=project, actor_id=runtime.actor_id,
            thread_id=runtime.thread_id,
        )
        assert grant.origin_turn_id == result.turn_id
        assert grant.access is not None and grant.access.kind == "library"
        assert str(grant.access.chunk_id) == model.passage["chunk_id"]
        assert await freeze_media_context_sources(
            session, basis=original, project=project, actor_id=runtime.actor_id,
            thread_id=runtime.thread_id, purpose="render",
        ) == (grant,)

    async with runtime.factory() as session, session.begin():
        entry = await session.get(KnowledgeEntry, entries[0])
        actor = await session.get(User, runtime.actor_id)
        assert entry is not None and actor is not None
        await KnowledgeService(session, actor=actor).append_revision(
            entry.id, expected_version=entry.version, title="老桥修葺新目录",
            body={"text": public_text}, tags=["桥梁"], allowed_uses=None,
            public_source_notes=None, source_links=[], operation="publish",
            request_key="director-library-title-and-tags-edit",
        )
    old_citation = model.passage
    assert (await service.read_thread(runtime.thread_id))["messages"][-1]["citations"] == [
        old_citation,
    ]
    async with runtime.factory() as session:
        library = SourceRetrieval(
            session, actor_id=runtime.actor_id, workspace_id=runtime.workspace_id,
            project_id=runtime.project_id,
        )
        old_id = UUID(old_citation["chunk_id"])
        original = await library.read_cited_chunk(
            old_id, expected_hash=old_citation["content_hash"],
        )
        assert original.text == public_text
        assert str(original.revision_id) == old_citation["revision_id"]
        [current] = await library.search("老桥", scope="institution", audience="director")
        assert current.title == "老桥修葺新目录"
        assert current.chunk_id != old_id
        with pytest.raises(NotFoundError):
            await library.read_chunk(old_id, audience="director")

    async with runtime.factory() as session, session.begin():
        entry = await session.get(KnowledgeEntry, entries[0])
        assert entry is not None
        entry.allow_ai = False
    assert (await service.read_thread(runtime.thread_id))["messages"][-1]["citations"] == []
    async with runtime.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        project = await session.get(Project, runtime.project_id)
        assert turn is not None and project is not None
        basis = read_source_basis(turn.response_summary["source_basis"])
        assert basis.library_refs[0].doc_id == entries[0]
        with pytest.raises(ValidationAppError):
            await freeze_media_context_sources(
                session, basis=basis, project=project, actor_id=runtime.actor_id,
                thread_id=runtime.thread_id,
            )
        with pytest.raises(ValidationAppError):
            await require_source_basis(
                session, basis=basis, project=project, actor_id=runtime.actor_id,
                thread_id=runtime.thread_id, model_resolution=turn.model_resolution,
            )


@pytest.mark.asyncio
async def test_real_agent_concurrent_admission_has_one_model_submission(
    agent_runtime: AgentRuntime,
) -> None:
    runtime = agent_runtime
    first, second = runtime.service(), runtime.service()
    request = AgentRequest(content="Help plan the cultural film", request_key="concurrent-once")
    model = BarrierModel(AgentModelResponse(text="We can start from your source materials."))
    admission_requests = 0
    both_requested_lock = asyncio.Event()

    def observe_project_locks(_conn, _cursor, statement, _params, _context, _many):
        nonlocal admission_requests
        if "FROM projects" in statement and "FOR UPDATE" in statement:
            admission_requests += 1
            if admission_requests >= 2:
                both_requested_lock.set()

    event.listen(runtime.engine.sync_engine, "before_cursor_execute", observe_project_locks)
    tasks: list[asyncio.Task] = []
    try:
        async with asyncio.timeout(20):
            # Hold the real project row until both independent app connections request it.
            # This deterministically exercises first-admission serialization, not only replay.
            with runtime.database.engine.connect() as blocker:
                transaction = blocker.begin()
                try:
                    blocker.execute(
                        select(Project.id)
                        .where(
                            Project.id == runtime.project_id,
                        )
                        .with_for_update()
                    )
                    tasks = [
                        asyncio.create_task(
                            _submit(
                                service,
                                runtime.thread_id,
                                request,
                                model=model,
                                expect_created=False,
                            )
                        )
                        for service in (first, second)
                    ]
                    await both_requested_lock.wait()
                finally:
                    transaction.rollback()
            await model.started.wait()
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == 1 and len(pending) == 1
            receipt = next(iter(done)).result()
            assert receipt.status == "thinking" and model.calls == 1
            with pytest.raises(ConflictError):
                await second.accept(
                    runtime.thread_id,
                    request.model_copy(update={"content": "A different request"}),
                    model=model,
                )
            with pytest.raises(ConflictError):
                await second.accept(
                    runtime.thread_id,
                    request.model_copy(update={"request_key": "concurrent-other"}),
                    model=model,
                )
            # Reads complete from another connection while the model remains suspended.
            current = await second.read_turn(receipt.turn_id)
            assert current.transport_status == "submission_started"
            model.release.set()
            results = await asyncio.gather(*tasks)
            assert {item.turn_id for item in results} == {receipt.turn_id}
            assert any(item.status == "completed" for item in results)
            assert model.calls == 1
        with Session(runtime.database.engine) as session:
            assert (
                session.scalar(
                    select(func.count(DirectorTurn.id)).where(
                        DirectorTurn.project_id == runtime.project_id,
                    )
                )
                == 1
            )
            assert (
                session.scalar(
                    select(func.count(DirectorInvocation.id)).where(
                        DirectorInvocation.project_id == runtime.project_id,
                    )
                )
                == 1
            )
            assert (
                session.scalar(
                    select(func.count(DirectorMessage.id)).where(
                        DirectorMessage.project_id == runtime.project_id,
                        DirectorMessage.role == "user",
                    )
                )
                == 1
            )
    finally:
        model.release.set()
        await _cancel_pending(*tasks)
        event.remove(runtime.engine.sync_engine, "before_cursor_execute", observe_project_locks)


@pytest.mark.asyncio
async def test_concurrent_interjections_enter_the_active_model_once_in_receipt_order(
    agent_runtime: AgentRuntime,
) -> None:
    runtime = agent_runtime
    service = runtime.service()
    initial = AgentRequest(content="整理石桥影片", request_key="interjections-initial")

    class InterjectedModel(BarrierModel):
        def __init__(self) -> None:
            super().__init__(AgentModelResponse(text="还没读到补充。"))
            self.user_passes: list[list[str]] = []

        async def generate(self, **kwargs):
            self.user_passes.append([
                message.content for message in kwargs["messages"] if message.role == "user"
            ])
            if len(self.user_passes) == 1:
                return await super().generate(**kwargs)
            assert len(self.user_passes) == 2, "an unexpected supplement caused another send"
            return AgentModelResponse(text="已收到两条补充。")

    model = InterjectedModel()
    accepted, created = await service.accept(runtime.thread_id, initial, model=model)
    assert created
    turn_id = accepted.turn_id
    worker = asyncio.create_task(service.execute_queued(
        turn_id, model=model,
    ))
    first = DirectorInterjectionBody(
        thread_id=runtime.thread_id, request_key="steer-first", content="保留石桥入口。",
    )
    second = DirectorInterjectionBody(
        thread_id=runtime.thread_id, request_key="steer-second", content="不要加旁白。",
    )
    payloads = (first, second, first)
    requested = 0
    waiting = asyncio.Event()

    def observe_turn_locks(_conn, _cursor, statement, _params, _context, _many):
        nonlocal requested
        if "FROM director_turns" in statement and "FOR UPDATE" in statement:
            requested += 1
            if requested == len(payloads):
                waiting.set()

    contenders: list[asyncio.Task] = []
    try:
        async with asyncio.timeout(20):
            await model.started.wait()
            event.listen(runtime.engine.sync_engine, "before_cursor_execute", observe_turn_locks)
            try:
                # Hold the actual turn row until the independent sessions contend for it.
                with runtime.database.engine.connect() as blocker, blocker.begin():
                    blocker.execute(
                        select(DirectorTurn.id).where(DirectorTurn.id == turn_id).with_for_update()
                    )
                    contenders = [
                        asyncio.create_task(runtime.service().interject(turn_id, body))
                        for body in payloads
                    ]
                    await waiting.wait()
                    assert not any(task.done() for task in contenders)
                first_receipt, second_receipt, replay = await asyncio.gather(*contenders)
            finally:
                event.remove(
                    runtime.engine.sync_engine, "before_cursor_execute", observe_turn_locks,
                )

            assert replay == first_receipt and not replay.consumed and not second_receipt.consumed
            assert {first_receipt.sequence, second_receipt.sequence} == {1, 2}
            ordered = sorted(
                [(first_receipt.sequence, first.content, first_receipt.message_id),
                 (second_receipt.sequence, second.content, second_receipt.message_id)]
            )
            model.release.set()
            settled = await worker
            assert settled.status == "completed" and settled.assistant_message_id is not None
            assert model.user_passes == [
                [initial.content], [initial.content, *(content for _, content, _ in ordered)],
            ]
            consumed = await service.interject(turn_id, first)
            assert consumed.consumed and consumed.message_id == first_receipt.message_id
            with pytest.raises(ConflictError) as closed:
                await service.interject(turn_id, first.model_copy(update={"request_key": "late"}))
            assert closed.value.details["code"] == "DIRECTOR_INTERJECTION_CLOSED"

        async with runtime.factory() as session:
            rows = list(await session.scalars(
                select(DirectorInterjection)
                .where(DirectorInterjection.turn_id == turn_id)
                .order_by(DirectorInterjection.sequence)
            ))
            assert [(row.sequence, row.message_id) for row in rows] == [
                (sequence, message_id) for sequence, _, message_id in ordered
            ]
            assert all(row.consumed_at is not None for row in rows)
            answer = await session.get(DirectorMessage, settled.assistant_message_id)
            assert answer is not None and answer.content == "已收到两条补充。"
            assert await session.scalar(
                select(func.count(DirectorInvocation.id)).where(
                    DirectorInvocation.turn_id == turn_id,
                )
            ) == 2
            assert await session.scalar(
                select(func.count(NodeRun.id)).where(NodeRun.project_id == runtime.project_id)
            ) == 0
    finally:
        model.release.set()
        await _cancel_pending(worker, *contenders)


async def test_agent_stop_survives_fresh_reader_and_late_read_receipt(
    agent_runtime: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = agent_runtime
    entered = asyncio.Event()
    release = asyncio.Event()
    original_execute = ToolExecutor.execute

    async def suspended_read(self, **kwargs):
        if kwargs["context"].project_id == runtime.project_id:
            entered.set()
            await release.wait()
        return await original_execute(self, **kwargs)

    monkeypatch.setattr(ToolExecutor, "execute", suspended_read)
    model = BarrierModel(
        AgentModelResponse(
            tool_calls=[
                AgentToolCall(call_id="read-project", name="project_get", arguments={}),
            ]
        )
    )
    model.release.set()
    request = AgentRequest(content="Inspect this project", request_key="stop-read")
    running = asyncio.create_task(
        _submit(runtime.service(), runtime.thread_id, request, model=model)
    )
    try:
        async with asyncio.timeout(20):
            # ToolCall running has committed; the original handler cannot clean up.
            await entered.wait()
            with Session(runtime.database.engine) as session:
                turn = session.scalar(
                    select(DirectorTurn).where(
                        DirectorTurn.project_id == runtime.project_id,
                    )
                )
                assert turn is not None
                turn_id, revision = turn.id, turn.revision
                audit = session.scalar(
                    select(DirectorToolCall).where(
                        DirectorToolCall.turn_id == turn_id,
                    )
                )
                assert audit is not None and audit.status == "running"
            stopped = await runtime.service().stop(
                turn_id,
                expected_revision=revision,
                request_key="stop-once",
            )
            fresh = runtime.service()
            restored = await fresh.read_turn(turn_id)
            replay = await fresh.replay(runtime.thread_id, request)
            assert stopped.status == restored.status == "cancelled"
            assert replay is not None and replay.turn_id == turn_id
            fresh_receipt = await fresh.read_request(runtime.thread_id, request.request_key)
            assert fresh_receipt.turn.status == "cancelled"
            assert not running.done()  # Cleanup is proven without assistance from the live handler.
            with Session(runtime.database.engine) as session:
                audit = session.scalar(
                    select(DirectorToolCall).where(
                        DirectorToolCall.turn_id == turn_id,
                    )
                )
                assert audit is not None and audit.status == "cancelled"
                before_hash = audit.result["result_hash"]
                assert audit.result["ok"] is False and len(before_hash) == 64
            release.set()
            result = await running
            assert result.status == "cancelled" and result.assistant_message_id is None
            assert model.calls == 1
        with Session(runtime.database.engine) as session:
            audit = session.scalar(
                select(DirectorToolCall).where(
                    DirectorToolCall.turn_id == turn_id,
                )
            )
            assert audit is not None and audit.status == "cancelled"
            assert audit.result["result_hash"] == before_hash
            assert audit.result["late_outcome"]["ok"] is True
            assert (
                session.scalar(
                    select(func.count(NodeRun.id)).where(
                        NodeRun.project_id == runtime.project_id,
                    )
                )
                == 0
            )
            # This module's isolated database has no media operations; checking
            # all rows also catches an orphan operation without a NodeRun.
            assert session.scalar(select(func.count(ProviderOperation.id))) == 0
    finally:
        release.set()
        await _cancel_pending(running)


@pytest.mark.asyncio
async def test_expired_agent_recovery_and_late_model_result_do_not_deadlock_or_resubmit(
    agent_runtime: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = agent_runtime
    model = BarrierModel(AgentModelResponse(text="A late model answer."))
    request = AgentRequest(content="Plan the film", request_key="expired-model")
    running = asyncio.create_task(
        _submit(runtime.service(), runtime.thread_id, request, model=model)
    )
    recovery_locked = asyncio.Event()
    release_recovery = asyncio.Event()
    late_turn_lock_requested = asyncio.Event()
    fresh = runtime.service()
    from app.director import agent_service

    original_recover = agent_service.recover_expired
    recovered_invocation_states: list[str] = []

    async def paused_recovery(session, *, project_id, turn):
        recovery_locked.set()  # read_turn already owns the actual PG Turn row lock.
        await release_recovery.wait()
        await original_recover(session, project_id=project_id, turn=turn)
        recovered_invocation_states.extend(
            await session.scalars(
                select(DirectorInvocation.status).where(DirectorInvocation.turn_id == turn.id),
            )
        )

    def observe_late_turn_lock(_conn, _cursor, statement, _params, _context, _many):
        if (
            recovery_locked.is_set()
            and "FROM director_turns" in statement
            and "FOR UPDATE" in statement
        ):
            late_turn_lock_requested.set()

    monkeypatch.setattr(agent_service, "recover_expired", paused_recovery)
    recovery = None
    listener_added = False
    try:
        async with asyncio.timeout(20):
            await model.started.wait()
            with Session(runtime.database.engine) as session:
                turn = session.scalar(
                    select(DirectorTurn).where(
                        DirectorTurn.project_id == runtime.project_id,
                    )
                )
                assert turn is not None and turn.transport_status == "submission_started"
                turn_id = turn.id
                control = session.get(DirectorRuntimeControl, turn.runtime_execution_id)
                assert control is not None and control.lease_owner is not None
                control.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                session.commit()
            recovery = asyncio.create_task(fresh.read_turn(turn_id))
            await recovery_locked.wait()
            event.listen(
                runtime.engine.sync_engine,
                "before_cursor_execute",
                observe_late_turn_lock,
            )
            listener_added = True
            model.release.set()
            await late_turn_lock_requested.wait()
            # A reversed Invocation -> Turn completion lock would deadlock here.
            release_recovery.set()
            restored, result = await asyncio.gather(recovery, running)
            assert restored.status == result.status == "failed"
            assert recovered_invocation_states == ["unknown_submission"]
            assert result.stop_reason == "unknown_submission"
            assert result.assistant_message_id is None
            replay_acceptance, created = await runtime.service().accept(
                runtime.thread_id, request, model=model
            )
            assert created is False and replay_acceptance.turn_id == turn_id
            replayed = await runtime.service().execute_queued(
                turn_id, model=model
            )
            assert replayed.status == "failed" and model.calls == 1
        with Session(runtime.database.engine) as session:
            invocations = list(
                session.scalars(
                    select(DirectorInvocation).where(
                        DirectorInvocation.turn_id == turn_id,
                    )
                )
            )
            assert len(invocations) == 1 and invocations[0].status == "completed"
            assert invocations[0].validated_output["text"] == "A late model answer."
            assert (
                session.scalar(
                    select(func.count(DirectorToolCall.id)).where(
                        DirectorToolCall.turn_id == turn_id,
                    )
                )
                == 0
            )
            assert (
                session.scalar(
                    select(func.count(DirectorMessage.id)).where(
                        DirectorMessage.turn_id == turn_id,
                        DirectorMessage.role == "assistant",
                    )
                )
                == 0
            )
    finally:
        model.release.set()
        release_recovery.set()
        await _cancel_pending(*([running, recovery] if recovery is not None else [running]))
        if listener_added:
            event.remove(
                runtime.engine.sync_engine,
                "before_cursor_execute",
                observe_late_turn_lock,
            )


@pytest.mark.asyncio
async def test_agent_stop_marks_inflight_model_unknown_without_reviving_on_late_result(
    agent_runtime: AgentRuntime,
) -> None:
    runtime = agent_runtime
    model = BarrierModel(AgentModelResponse(text="This answer arrived after stop."))
    request = AgentRequest(content="Analyze this film", request_key="stop-model")
    running = asyncio.create_task(
        _submit(runtime.service(), runtime.thread_id, request, model=model)
    )
    try:
        async with asyncio.timeout(20):
            await model.started.wait()
            with Session(runtime.database.engine) as session:
                turn = session.scalar(
                    select(DirectorTurn).where(
                        DirectorTurn.project_id == runtime.project_id,
                    )
                )
                assert turn is not None
                turn_id, revision = turn.id, turn.revision
            await runtime.service().stop(
                turn_id,
                expected_revision=revision,
                request_key="stop-inflight-model",
            )
            saved = await runtime.service().read_turn(turn_id)
            assert saved.status == "cancelled" and saved.transport_status == "unknown_submission"
            assert not running.done()
            with Session(runtime.database.engine) as session:
                assert (
                    session.scalar(
                        select(DirectorInvocation.status).where(
                            DirectorInvocation.turn_id == turn_id,
                        )
                    )
                    == "unknown_submission"
                )
            model.release.set()
            result = await running
            assert result.status == "cancelled" and result.assistant_message_id is None
            replay_acceptance, created = await runtime.service().accept(
                runtime.thread_id, request, model=model
            )
            assert created is False and replay_acceptance.turn_id == turn_id
            replayed = await runtime.service().execute_queued(
                turn_id, model=model
            )
            assert replayed.status == "cancelled" and model.calls == 1
        with Session(runtime.database.engine) as session:
            invocation = session.scalar(
                select(DirectorInvocation).where(
                    DirectorInvocation.turn_id == turn_id,
                )
            )
            assert invocation is not None and invocation.status == "completed"
            assert invocation.validated_output["text"] == "This answer arrived after stop."
            assert (
                session.scalar(
                    select(func.count(DirectorMessage.id)).where(
                        DirectorMessage.turn_id == turn_id,
                        DirectorMessage.role == "assistant",
                    )
                )
                == 0
            )
    finally:
        model.release.set()
        await _cancel_pending(running)


def _seed_proposal_shot(runtime: AgentRuntime) -> UUID:
    with Session(runtime.database.engine, expire_on_commit=False) as session:
        episode = Episode(project_id=runtime.project_id, episode_number=1)
        session.add(episode)
        session.flush()
        scene = Scene(
            episode_id=episode.id,
            scene_number=1,
            location_name="Historic bridge",
            time_of_day="day",
        )
        session.add(scene)
        session.flush()
        shot = Shot(
            project_id=runtime.project_id,
            scene_id=scene.id,
            shot_number=1,
            visual_description="Original bridge",
            image_prompt="Original prompt",
        )
        session.add(shot)
        session.commit()
        return shot.id


def _proposal_responses(shot_id: UUID) -> tuple[AgentModelResponse, AgentModelResponse]:
    return (
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="read-proposal-shot",
            name="shot_get",
            arguments={"shot_id": str(shot_id)},
        )]),
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="propose-atomic",
            name="shot_prompt_propose",
            arguments={"shots": [{
                "shot_id": str(shot_id),
                "expected_version": 1,
                "image_prompt": "Keep the documented bridge arches.",
                "rationale": "Preserve historical evidence.",
            }]},
        )]),
    )


def _assert_no_media_or_shot_mutation(runtime: AgentRuntime, shot_id: UUID) -> None:
    with Session(runtime.database.engine) as session:
        shot = session.get(Shot, shot_id)
        assert shot is not None and shot.version == 1 and shot.image_prompt == "Original prompt"
        assert (
            session.scalar(
                select(func.count(NodeRun.id)).where(
                    NodeRun.project_id == runtime.project_id,
                )
            )
            == 0
        )
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.asyncio
async def test_cancelling_proposal_before_receipt_rolls_back_all_proposal_facts(
    agent_runtime: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = agent_runtime
    shot_id = _seed_proposal_shot(runtime)
    service = runtime.service()
    model = BarrierModel(*_proposal_responses(shot_id))
    model.release.set()
    request = AgentRequest(
        content="Suggest a bridge prompt",
        request_key="cancel-proposal-transaction",
    )
    proposal_flushed = asyncio.Event()
    release_proposal = asyncio.Event()
    finish_entered = asyncio.Event()
    release_finish = asyncio.Event()
    original_complete = AgentToolAudit.complete
    original_finish = service._lifecycle.finish
    observed_turn_id: UUID | None = None

    async def pause_receipt(self, **kwargs):
        nonlocal observed_turn_id
        if kwargs["project_id"] == runtime.project_id and kwargs["call_id"] == "propose-atomic":
            observed_turn_id = kwargs["turn_id"]
            # These are flushed real PG rows in the still-uncommitted proposal transaction.
            for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                assert (
                    await self._session.scalar(
                        select(func.count(row_type.id)).where(
                            row_type.project_id == runtime.project_id,
                        )
                    )
                    == (2 if row_type is DirectorToolCall else 1)
                )
            proposal_flushed.set()
            await release_proposal.wait()
        return await original_complete(self, **kwargs)

    async def pause_finish(*args, **kwargs):
        # This callback begins only after the proposal session has rolled back on cancellation.
        finish_entered.set()
        await release_finish.wait()
        return await original_finish(*args, **kwargs)

    monkeypatch.setattr(AgentToolAudit, "complete", pause_receipt)
    monkeypatch.setattr(service._lifecycle, "finish", pause_finish)
    running = asyncio.create_task(
        _submit(service, runtime.thread_id, request, model=model)
    )
    try:
        async with asyncio.timeout(20):
            await proposal_flushed.wait()
            assert observed_turn_id is not None
            with Session(runtime.database.engine) as session:
                # A second connection cannot see any partial proposal or receipt.
                for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                    assert (
                        session.scalar(
                            select(func.count(row_type.id)).where(
                                row_type.project_id == runtime.project_id,
                            )
                        )
                        == (1 if row_type is DirectorToolCall else 0)
                    )
            running.cancel()
            await finish_entered.wait()
            fresh = runtime.service()
            current = await fresh.read_turn(observed_turn_id)
            stopped = await fresh.stop(
                observed_turn_id,
                expected_revision=current.revision,
                request_key="stop-after-proposal-rollback",
            )
            assert stopped.status == "cancelled"
            replay = await fresh.replay(runtime.thread_id, request)
            assert replay is not None and replay.turn_id == observed_turn_id
            receipt = await fresh.read_request(runtime.thread_id, request.request_key)
            assert receipt.turn.status == "cancelled" and receipt.turn.proposal_ids == []
            release_finish.set()
            with pytest.raises(asyncio.CancelledError):
                await running
            again = await _submit(
                runtime.service(), runtime.thread_id, request, model=model, expect_created=False
            )
            assert again.status == "cancelled" and again.proposal_ids == [] and model.calls == 2
        with Session(runtime.database.engine) as session:
            for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                assert (
                    session.scalar(
                        select(func.count(row_type.id)).where(
                            row_type.project_id == runtime.project_id,
                        )
                    )
                    == (1 if row_type is DirectorToolCall else 0)
                )
            invocation_statuses = list(session.scalars(
                select(DirectorInvocation.status).where(
                    DirectorInvocation.project_id == runtime.project_id,
                )
            ))
            assert invocation_statuses == ["completed", "completed"]
        _assert_no_media_or_shot_mutation(runtime, shot_id)
    finally:
        release_proposal.set()
        release_finish.set()
        await _cancel_pending(running)


@pytest.mark.asyncio
async def test_stop_after_proposal_commit_preserves_one_pending_proposal_and_receipt(
    agent_runtime: AgentRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = agent_runtime
    shot_id = _seed_proposal_shot(runtime)
    service = runtime.service()
    model = BarrierModel(*_proposal_responses(shot_id))
    model.release.set()
    request = AgentRequest(content="Suggest a bridge prompt", request_key="committed-proposal-stop")
    finish_entered = asyncio.Event()
    release_finish = asyncio.Event()
    original_finish = service._lifecycle.finish

    async def pause_finish(*args, **kwargs):
        # The proposal tool returned only after its receipt/proposal transaction committed.
        finish_entered.set()
        await release_finish.wait()
        return await original_finish(*args, **kwargs)

    monkeypatch.setattr(service._lifecycle, "finish", pause_finish)
    running = asyncio.create_task(
        _submit(service, runtime.thread_id, request, model=model)
    )
    try:
        async with asyncio.timeout(20):
            await finish_entered.wait()
            with Session(runtime.database.engine) as session:
                turn = session.scalar(
                    select(DirectorTurn).where(
                        DirectorTurn.project_id == runtime.project_id,
                    )
                )
                assert turn is not None and turn.status == "thinking"
                turn_id, proposal_id = turn.id, turn.proposal_id
                assert proposal_id is not None
                audit = session.scalar(
                    select(DirectorToolCall).where(
                        DirectorToolCall.turn_id == turn_id,
                        DirectorToolCall.call_id == "propose-atomic",
                    )
                )
                assert audit is not None and audit.status == "completed" and audit.result["ok"]
                receipt_hash = audit.result["result_hash"]
                assert audit.result["data"]["proposal_ids"] == [str(proposal_id)]
                proposal = session.get(DirectorProposal, proposal_id)
                assert proposal is not None and proposal.status == "pending"
            fresh = runtime.service()
            current = await fresh.read_turn(turn_id)
            stopped = await fresh.stop(
                turn_id,
                expected_revision=current.revision,
                request_key="stop-after-proposal-commit",
            )
            assert stopped.status == "cancelled" and stopped.proposal_ids == [proposal_id]
            release_finish.set()
            result = await running
            assert result.status == "cancelled" and result.proposal_ids == [proposal_id]
            replay_acceptance, created = await runtime.service().accept(
                runtime.thread_id, request, model=model
            )
            assert created is False and replay_acceptance.turn_id == turn_id
            replayed = await runtime.service().execute_queued(
                turn_id, model=model
            )
            assert replayed.status == "cancelled" and replayed.proposal_ids == [proposal_id]
            assert model.calls == 2
        with Session(runtime.database.engine) as session:
            for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                assert (
                    session.scalar(
                        select(func.count(row_type.id)).where(
                            row_type.project_id == runtime.project_id,
                        )
                    )
                    == (2 if row_type is DirectorToolCall else 1)
                )
            proposal = session.get(DirectorProposal, proposal_id)
            item = session.scalar(
                select(DirectorProposalItem).where(
                    DirectorProposalItem.proposal_id == proposal_id,
                )
            )
            audit = session.scalar(
                select(DirectorToolCall).where(
                    DirectorToolCall.turn_id == turn_id,
                    DirectorToolCall.call_id == "propose-atomic",
                )
            )
            assert proposal is not None and proposal.status == "pending"
            assert item is not None and item.status == "pending"
            assert audit is not None and audit.status == "completed"
            assert audit.result["result_hash"] == receipt_hash
            assert (
                session.scalar(
                    select(func.count(DirectorMessage.id)).where(
                        DirectorMessage.turn_id == turn_id,
                        DirectorMessage.role == "assistant",
                    )
                )
                == 0
            )
        _assert_no_media_or_shot_mutation(runtime, shot_id)
    finally:
        release_finish.set()
        await _cancel_pending(running)
