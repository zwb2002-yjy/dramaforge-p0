"""Directed stream replay and authorization without real models."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from uuid import UUID, uuid4

from app.access.models import Workspace
from app.director import stream_emitter
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.stream_emitter import TurnStreamScope, TurnStreamSnapshot, stream_turn
from app.director.turn_models import DirectorTurn
from app.events.sse import SseEnvelope
from app.shared.db import get_session
from app.shared.security import CSRF_COOKIE, CSRF_HEADER


class _ReplayBus:
    def __init__(self, scope: TurnStreamScope) -> None:
        self.scope = scope
        self.messages: asyncio.Queue[str] = asyncio.Queue()
        self.buffer: list[SseEnvelope] = []
        self.answer: str | None = None

    @asynccontextmanager
    async def pubsub(self):
        yield self

    async def subscribe(self, channel: str) -> None:
        assert channel == self.scope.channel

    async def get_message(self, **_kwargs):
        return {"data": await self.messages.get()}

    def push(self, event: str, **data: object) -> SseEnvelope:
        sequence = int(self.buffer[-1].id) + 1 if self.buffer else 1
        envelope = SseEnvelope(str(sequence), event, self.scope.data(**data))
        self.buffer.append(envelope)
        if event == "token_delta":
            self.answer = (self.answer or "") + str(data["text"])
        self.messages.put_nowait(str(sequence))
        return envelope

    async def window(self, redis, scope, cursor):
        assert redis is self and scope == self.scope
        first = int(self.buffer[0].id) if self.buffer else None
        last = int(self.buffer[-1].id) if self.buffer else None
        return stream_emitter._ReplayWindow(
            first, last, [e for e in self.buffer if cursor is not None and int(e.id) > cursor],
            self.answer,
        )


async def test_first_status_tools_and_deltas_replay_once_then_end_on_durable_state(monkeypatch):
    scope = TurnStreamScope(uuid4(), uuid4())
    bus = _ReplayBus(scope)
    monkeypatch.setattr(stream_emitter, "_read_window", bus.window)
    state = TurnStreamSnapshot("queued", None, "已收到")

    async def snapshot():
        return state

    async with aclosing(stream_turn(bus, scope, initial=state, read_snapshot=snapshot)) as stream:
        initial = await anext(stream)
        assert initial.event == "turn_snapshot" and initial.data["status"] == "queued"
        first = bus.push("thinking_step", step=1)
        call = bus.push("tool_call", tool_name="inspect_shot")
        result = bus.push("tool_result", tool_name="inspect_shot", status="completed")
        delta = bus.push("token_delta", text="第一段")
        assert [await anext(stream) for _ in range(4)] == [first, call, result, delta]

    followup = bus.push("token_delta", text="第二段")
    async with aclosing(stream_turn(
        bus, scope, initial=state, read_snapshot=snapshot, cursor=int(delta.id),
    )) as resumed:
        assert await anext(resumed) == followup
        state = TurnStreamSnapshot("completed", "第一段第二段", None)
        bus.messages.put_nowait("state")
        terminal = await asyncio.wait_for(anext(resumed), 5)
        assert terminal.event == "turn_done"
        assert terminal.data["text"] == "第一段第二段"
        assert int(terminal.id) > int(followup.id)


async def test_reconnect_before_replay_window_gets_full_replacement(monkeypatch):
    scope = TurnStreamScope(uuid4(), uuid4())
    bus = _ReplayBus(scope)
    monkeypatch.setattr(stream_emitter, "_read_window", bus.window)
    old = bus.push("token_delta", text="已经发送的")
    latest = bus.push("token_delta", text="安全答案")
    del bus.buffer[0]
    state = TurnStreamSnapshot("thinking", None, None)

    async def snapshot():
        return state

    async with aclosing(stream_turn(
        bus, scope, initial=state, read_snapshot=snapshot, cursor=int(old.id),
    )) as stream:
        replacement = await anext(stream)
    assert replacement.event == "turn_snapshot"
    assert replacement.id == latest.id
    assert replacement.data["text"] == "已经发送的安全答案"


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
    path = f"/api/v1/projects/{project}/director/turns/{turn_id}/stream"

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
    assert response.status_code == 200 and response.headers["x-accel-buffering"] == "no"
    assert "event: turn_done" in response.text
    data_line = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    data = json.loads(data_line)
    assert data["text"] == "这是经授权的最终答复。"
    assert data["proposal_ids"] == [str(proposal_id)]
    assert "private" not in response.text
    assert client.post(path).status_code == 405
    assert client.get(path.replace(project, other_project)).status_code == 404
    _register(client)
    denied = client.get(path)
    assert denied.status_code in {403, 404}
    assert "最终答复" not in denied.text
