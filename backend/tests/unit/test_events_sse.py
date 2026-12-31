"""SSE workspace filtering tests."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from app.api.v1 import events
from app.events.sse import SseHub
from app.shared.security import SESSION_COOKIE, issue_session_token


def test_workspace_stream_excludes_other_workspace_and_unscoped_events() -> None:
    async def run() -> None:
        hub = SseHub()
        hub.publish(event="node.completed", data={"workspace_id": "workspace-a", "run": "a"})
        hub.publish(event="node.completed", data={"workspace_id": "workspace-b", "run": "b"})
        hub.publish(event="node.completed", data={"run": "unscoped"})

        stream = hub.stream(workspace_id="workspace-a")
        event = await anext(stream)
        assert event is not None
        assert event.data == {"workspace_id": "workspace-a", "run": "a"}
        await stream.aclose()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_heartbeat_does_not_consume_a_fact_and_closing_removes_the_waiter() -> None:
    hub = SseHub()
    stream = hub.stream(workspace_id="workspace-a", heartbeat_seconds=0.01)
    assert await anext(stream) is None
    first = hub.publish(event="production.facts.v1", data={"workspace_id": "workspace-a"})
    assert await anext(stream) == first
    second = hub.publish(event="production.facts.v1", data={"workspace_id": "workspace-a"})
    assert await anext(stream) == second
    polling = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert hub._waiters
    polling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await polling
    assert not hub._waiters


@pytest.mark.asyncio
async def test_publish_wakes_only_the_matching_workspace_subscribers() -> None:
    hub = SseHub()
    stream_a = hub.stream(workspace_id="workspace-a")
    stream_b = hub.stream(workspace_id="workspace-b")
    waiting_a = asyncio.create_task(anext(stream_a))
    waiting_b = asyncio.create_task(anext(stream_b))
    await asyncio.sleep(0)
    event_b = hub.publish(event="node.completed", data={"workspace_id": "workspace-b"})
    await asyncio.sleep(0)
    assert waiting_b.done() and not waiting_a.done()
    assert await waiting_b == event_b
    event_a = hub.publish(event="node.completed", data={"workspace_id": "workspace-a"})
    assert await waiting_a == event_a
    await stream_a.aclose()
    await stream_b.aclose()


@pytest.mark.asyncio
async def test_route_releases_database_and_checks_session_before_sending(monkeypatch) -> None:
    hub = SseHub()
    user, workspace = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
    secret = "local-session-test-key"
    request = SimpleNamespace(
        cookies={SESSION_COOKIE: issue_session_token(user_id=user.id, secret=secret)},
        is_disconnected=AsyncMock(return_value=False),
    )
    monkeypatch.setattr(events, "default_sse_hub", hub)
    session = AsyncMock()
    response = await events.event_stream(
        request,
        user,
        workspace,
        session,
        SimpleNamespace(session_secret=secret),
        last_event_id=None,
    )
    session.close.assert_awaited_once()
    assert await anext(response.body_iterator) == ": connected\n\n"
    hub.publish(event="production.facts.v1", data={"workspace_id": str(workspace.id)})
    assert "event: production.facts.v1" in await anext(response.body_iterator)

    def expired(*_args, **_kwargs):
        raise ValueError("expired")

    monkeypatch.setattr(events, "parse_session_token", expired)
    hub.publish(event="production.facts.v1", data={"workspace_id": str(workspace.id)})
    with pytest.raises(StopAsyncIteration):
        await anext(response.body_iterator)
