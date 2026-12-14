"""Directed stream replay and authorization without real models."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from uuid import UUID, uuid4

from app.access.models import Workspace
from app.api.v1 import events
from app.director import stream_emitter
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope
from app.director.turn_models import DirectorTurn
from app.events.sse import DIRECTOR_TURN_EVENT, SseEnvelope
from app.shared.db import get_session
from app.shared.security import CSRF_COOKIE, CSRF_HEADER


class _Redis:
    def __init__(self) -> None:
        self.frames: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self.limits: list[tuple[object, ...]] = []

    async def eval(self, _script, _keys, _topic, _key, data, *limits):
        self.limits.append(limits)
        await self.frames.put(json.loads(data))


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
