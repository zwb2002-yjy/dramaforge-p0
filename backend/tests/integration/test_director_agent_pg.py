"""Real migration-head proof for Agent scope, journal uniqueness and Worker isolation."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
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
from app.contracts.agent import AgentModelResponse, AgentToolCall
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
from app.director.assistant_models import DirectorMessage, DirectorThread, DirectorToolCall
from app.director.effect_metrics import percentile95
from app.director.invocation_models import DirectorInvocation
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.runtime.models import DirectorRuntimeControl
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.model_registry import load_all_models
from langgraph.checkpoint.memory import MemorySaver
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
    _sync_url,
)
from pg_support import pytestmark as pytestmark
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session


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

    def __init__(self, response: AgentModelResponse) -> None:
        self.response = response
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def generate(self, **_kwargs) -> AgentModelResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.response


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
        single = _turn(
            tenant, model_resolution={"text_context_budget": {"context_window_tokens": 1000}},
            response_summary={"model_calls": 1}, token_usage={"prompt_tokens": 600},
        )
        multiple = _turn(
            tenant, model_resolution={"text_context_budget": {"context_window_tokens": 1000}},
            response_summary={"model_calls": 2}, token_usage={"prompt_tokens": 600},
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
    report = await metrics.report(
        _async_url(database), tenant.project_id,
        datetime.now(UTC) - timedelta(hours=1), 20, {"project_get": 10},
    )
    rows = {row["turn_id"]: row for row in report["turns"]}
    assert str(separate.id) not in rows
    assert rows[str(single.id)]["facts_read"] == 1
    assert rows[str(single.id)]["utilization"] == 0.6
    assert rows[str(multiple.id)]["utilization"] is None
    assert report["tool_latency"]["P8"] is True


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
        checkpointer=MemorySaver(),
    )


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
                turn_id, model=model, checkpointer=MemorySaver()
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
                turn_id, model=model, checkpointer=MemorySaver()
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


def _proposal_response(shot_id: UUID) -> AgentModelResponse:
    return AgentModelResponse(
        tool_calls=[
            AgentToolCall(
                call_id="propose-atomic",
                name="shot_prompt_propose",
                arguments={
                    "shot_id": str(shot_id),
                    "expected_version": 1,
                    "image_prompt": "Keep the documented bridge arches.",
                    "rationale": "Preserve historical evidence.",
                },
            )
        ]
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
    model = BarrierModel(_proposal_response(shot_id))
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
                    == 1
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
                        == 0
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
            assert again.status == "cancelled" and again.proposal_ids == [] and model.calls == 1
        with Session(runtime.database.engine) as session:
            for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                assert (
                    session.scalar(
                        select(func.count(row_type.id)).where(
                            row_type.project_id == runtime.project_id,
                        )
                    )
                    == 0
                )
            invocation = session.scalar(
                select(DirectorInvocation).where(
                    DirectorInvocation.project_id == runtime.project_id,
                )
            )
            assert invocation is not None and invocation.status == "completed"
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
    model = BarrierModel(_proposal_response(shot_id))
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
                turn_id, model=model, checkpointer=MemorySaver()
            )
            assert replayed.status == "cancelled" and replayed.proposal_ids == [proposal_id]
            assert model.calls == 1
        with Session(runtime.database.engine) as session:
            for row_type in (DirectorProposal, DirectorProposalItem, DirectorToolCall):
                assert (
                    session.scalar(
                        select(func.count(row_type.id)).where(
                            row_type.project_id == runtime.project_id,
                        )
                    )
                    == 1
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
