"""Directed stream replay and authorization without real models."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from uuid import UUID, uuid4

import pytest
from app.access.models import Workspace
from app.api.v1 import events
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse
from app.director import stream_emitter
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.invocation_models import DirectorInvocation
from app.director.personal_skill import DirectorPersonalSkillSave
from app.director.research_discussion import ResearchDiscussionRef
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope
from app.director.turn_models import DirectorTurn
from app.events.sse import DIRECTOR_TURN_EVENT, SseEnvelope
from app.shared.db import get_session
from app.shared.security import CSRF_COOKIE, CSRF_HEADER
from langgraph.checkpoint.memory import MemorySaver
from tests.unit.test_director_agent_service import (
    ScriptedModel,
    _memory_reply,
    _note,
    _selected_research_fixture,
    _visible_memory,
    accept_turn,
    submit,
)
from tests.unit.test_director_agent_service import agent_world as agent_world


class _Redis:
    def __init__(self) -> None:
        self.frames: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self.limits: list[tuple[object, ...]] = []
        self.first_delta = asyncio.Event()

    async def eval(self, _script, _keys, _topic, _key, data, *limits):
        self.limits.append(limits)
        frame = json.loads(data)
        await self.frames.put(frame)
        if frame["kind"] == "token_delta":
            self.first_delta.set()


@pytest.mark.parametrize(
    "context", ["plain", "local", "ui-local", "inherited", "skill", "research"],
)
async def test_live_model_text_requires_unrestricted_inputs(agent_world, monkeypatch, context):
    world = agent_world
    service = world.service
    thread = await service.open_thread(AgentThreadCreate())
    research = None
    ui_context = None
    if context in {"inherited", "skill"}:
        quote = "我偏好素雅画风"
        saved = await submit(world, thread.id, AgentRequest(
            content=quote, request_key="save-style",
        ), model=ScriptedModel(_memory_reply("已记下。", [
            _note("preference", "current_user", quote),
        ])))
        assert saved.memory_status == "updated"
        [note] = (await service.read_thread(thread.id))["memory"].items
        if context == "skill":
            await service.update_personal_creative_skill(
                expected_version=0, source=DirectorPersonalSkillSave(
                    source_thread_id=thread.id, source_preference_id=note.id, expected_version=0,
                ),
            )
        thread = await service.open_thread(AgentThreadCreate(
            scope_type="shot", scope_entity_id=world.shot_id,
        ))
    elif context in {"local", "ui-local"}:
        if context == "local":
            thread = await service.open_thread(AgentThreadCreate(
                scope_type="shot", scope_entity_id=world.shot_id,
            ))
        else:
            ui_context = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
        quote = "这个镜头采用克制构图"
        saved = await submit(world, thread.id, AgentRequest(
            content=quote, request_key="save-local-style",
            ui_context=ui_context,
            expected_versions={f"shot:{world.shot_id}": 1} if context == "local" else {},
        ), model=ScriptedModel(_memory_reply("已记下。", [
            _note("preference", "current_user", quote),
        ])))
        assert saved.memory_status == "updated"
    elif context == "research":
        _selected_research_fixture(monkeypatch)
        research = ResearchDiscussionRef(
            result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        )

    redis = _Redis()
    answer = "讨论答复正文"

    class StreamingModel(ScriptedModel):
        async def generate(self, **kwargs):
            response = await super().generate(**kwargs)
            if context == "skill":
                await service.update_personal_creative_skill(expected_version=1)
            if context in {"local", "ui-local"}:
                memory = _visible_memory(self)
                assert [item["quotes"] for item in memory["items"]] == [[quote]]
                assert memory["inherited_read_only"] == []
                async with world.factory.begin() as session:
                    turn = await session.get(DirectorTurn, kwargs["turn_id"])
                    assert turn.transport_status == "submission_started"
                    shot = await session.get(Shot, world.shot_id)
                    shot.version += 1
            await kwargs["on_answer_delta"](response.text)
            if context == "plain":
                # The user must see unrestricted text while the provider is still running.
                await asyncio.wait_for(redis.first_delta.wait(), 2)
            return response

    model = StreamingModel(AgentModelResponse(text=answer))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="讨论构图", request_key="stream-style",
        research_ref=research, ui_context=ui_context,
    ), model=model)
    stream = TurnStreamEmitter(redis, TurnStreamScope(
        service.workspace_id, service.project_id, service.actor_id, accepted.turn_id,
    ))
    result = await service.execute_queued(
        accepted.turn_id, model=model, checkpointer=MemorySaver(), stream=stream,
    )
    await stream.notify_changed()
    assert len(model.calls) == 1
    assert result.status == ("stale" if context in {"local", "ui-local", "skill"} else "completed")
    if context in {"local", "ui-local"}:
        assert result.stop_reason == "context_stale" and result.assistant_message_id is None
        async with world.factory() as session:
            invocation = await session.get(DirectorInvocation, model.calls[0]["invocation_id"])
            assert invocation.status == "completed" and invocation.turn_id == accepted.turn_id
            assert invocation.validated_output["text"] == answer
            assert invocation.response_summary["context_metrics"]["ttfb_ms"] >= 0
    frames = [redis.frames.get_nowait() for _ in range(redis.frames.qsize())]
    assert frames[-1]["kind"] == "state_changed"
    deltas = [frame["text"] for frame in frames if frame["kind"] == "token_delta"]
    assert deltas == ([answer] if context == "plain" else [])
    if context != "plain":
        assert answer not in json.dumps(frames, ensure_ascii=False)


async def test_answer_batch_flushes_while_waiting_and_precedes_state_change(monkeypatch):
    monkeypatch.setattr(stream_emitter, "ANSWER_BATCH_SECONDS", 0.01)
    scope = TurnStreamScope(uuid4(), uuid4(), uuid4(), uuid4())
    redis = _Redis()
    emitter = TurnStreamEmitter(redis, scope)

    await emitter.thinking(1)
    assert (await redis.frames.get())["kind"] == "thinking_step"
    await emitter.answer_delta("第一段")
    await emitter.answer_delta("第二段")
    assert redis.frames.empty()
    assert await asyncio.wait_for(redis.frames.get(), 1) == scope.data(
        kind="token_delta", text="第一段第二段",
    )
    await emitter.tool_call(1, "shot_get")
    assert (await redis.frames.get())["kind"] == "answer_reset"
    assert (await redis.frames.get())["kind"] == "tool_call"
    await emitter.answer_delta("最终答复")
    await emitter.notify_changed()
    assert (await redis.frames.get())["text"] == "最终答复"
    assert (await redis.frames.get())["kind"] == "state_changed"


async def test_each_append_carries_the_replay_answer_and_trace_limits():
    scope = TurnStreamScope(uuid4(), uuid4(), uuid4(), uuid4())
    redis = _Redis()
    emitter = TurnStreamEmitter(redis, scope)

    await emitter.tool_call(1, "shot_get")
    await emitter.tool_result(1, "shot_get", ok=True)
    # The script keeps the newest operations in the same projection as the answer.
    assert redis.limits == [
        (stream_emitter.REPLAY_SECONDS, stream_emitter.MAX_AGENT_ANSWER_BYTES,
         stream_emitter.TRACE_OPERATIONS),
    ] * 2


def test_snapshot_operations_are_read_back_or_left_empty():
    from app.director.stream_read import TurnStreamOperation, _operations

    kept = TurnStreamOperation(step=4, tool_name="shot_get", status="failed")
    assert _operations('[{"step": 4, "tool_name": "shot_get", "status": "failed"}]') == [kept]
    # No projection, an unreadable one or an invalid row leaves no history.
    assert _operations(None) == [] and _operations("not json") == []
    assert _operations('[{"step": 4, "tool_name": "shot_get"}, {"step": 0}]') == []


async def test_private_event_requires_actor_workspace_and_current_project_access(monkeypatch):
    from app.shared.errors import NotFoundError

    scope = TurnStreamScope(uuid4(), uuid4(), uuid4(), uuid4())
    frame = SseEnvelope("1", DIRECTOR_TURN_EVENT, scope.data(kind="token_delta"))
    checks = []

    async def verify(session, *, user_id, workspace_id, project_id):
        checks.append((user_id, workspace_id, project_id))
        if session == "revoked":
            raise NotFoundError("project not found")

    monkeypatch.setattr(events, "select_access_scope", verify)
    for workspace_id, actor_id in ((uuid4(), scope.actor_id), (scope.workspace_id, uuid4())):
        assert not await events._director_event_visible(
            None, frame, actor_id=actor_id, workspace_id=workspace_id,
        )
    assert checks == []
    assert await events._director_event_visible(
        None, frame, actor_id=scope.actor_id, workspace_id=scope.workspace_id,
    )
    assert checks == [(scope.actor_id, scope.workspace_id, scope.project_id)]
    assert not await events._director_event_visible(
        "revoked", frame, actor_id=scope.actor_id, workspace_id=scope.workspace_id,
    )


def _register(client) -> str:
    response = client.post("/api/v1/auth/register", json={
        "email": f"director-stream-{uuid4().hex}@example.com",
        "password": "password123",
        "display_name": "Director Stream",
    })
    assert response.status_code in {200, 201}
    workspace = client.get("/api/v1/workspaces").json()[0]["id"]
    client.headers["X-Workspace-Id"] = workspace
    return workspace


def _project(client, workspace: str) -> str:
    csrf = client.get("/api/v1/auth/csrf").json()["csrf_token"]
    response = client.post("/api/v1/projects", headers={CSRF_HEADER: csrf}, json={
        "work_type": "serial_comic", "name": f"Director Stream {uuid4().hex}",
        "aspect_ratio": "9:16",
        "workspace_id": workspace,
    })
    assert response.status_code in {200, 201}
    return response.json()["id"]


def test_stream_reads_durable_public_answer_and_preserves_workspace_and_read_only_boundary(client):
    workspace, turn_id, proposal_id = _register(client), uuid4(), uuid4()
    project = _project(client, workspace)
    other_project = _project(client, workspace)
    path = f"/api/v1/projects/{project}/director/turns/{turn_id}/live"

    async def seed():
        session_stream = client.app.dependency_overrides[get_session]()
        async with aclosing(session_stream):
            session = await anext(session_stream)
            owner = await session.get(Workspace, UUID(workspace))
            assert owner is not None
            thread = DirectorThread(
                project_id=UUID(project), scope_type="project", scope_entity_id=UUID(project),
                created_by=owner.owner_user_id,
            )
            session.add(thread)
            await session.flush()
            session.add(DirectorTurn(
                id=turn_id, workspace_id=UUID(workspace), project_id=UUID(project),
                actor_id=owner.owner_user_id, thread_id=thread.id, turn_kind="agent",
                scope_type="project", scope_entity_id=UUID(project), request_key=str(uuid4()),
                context_hash="a" * 64, status="completed", output_snapshot={
                    "proposal_ids": [str(proposal_id)], "internal": "private tool result",
                },
            ))
            session.add(DirectorMessage(
                project_id=UUID(project), thread_id=thread.id, turn_id=turn_id,
                ordinal=1, role="assistant", content="这是经授权的最终答复。",
                metadata_json={"private_memory": "private memory update"},
            ))
            await session.commit()

    asyncio.run(seed())
    client.cookies.delete(CSRF_COOKIE)
    response = client.get(path)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["text"] == "这是经授权的最终答复。"
    assert data["proposal_ids"] == [str(proposal_id)]
    assert "private" not in response.text
    assert client.post(path).status_code == 405
    assert client.get(path.replace(project, other_project)).status_code == 404
    _register(client)
    denied = client.get(path)
    assert denied.status_code in {403, 404}
    assert "最终答复" not in denied.text
