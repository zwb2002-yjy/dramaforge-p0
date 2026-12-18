"""The authenticated Stop can commit before a waiting Director sends any text."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from app.director.invocation_models import DirectorInvocation
from app.director.text_gate import TEXT_CONNECTION_CONCURRENCY, text_submission_gate
from app.director.turn_models import DirectorTurn
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from tests.fixtures.director_http_pg import (
    HttpAgent,
    _accept,
    _agent_scope,
    _execute,
    _open_thread,
)
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database


async def test_postgres_http_stop_wins_before_waiting_text_has_a_submission_marker(
    http_agent: HttpAgent, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = http_agent
    thread = await _open_thread(agent)
    accepted = await _accept(agent, thread, {
        "content": "Read the current shot.", "request_key": "text-slot-stop-pg",
    })
    turn_id = UUID(accepted["turn_id"])
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        gate = text_submission_gate(turn.model_resolution)

    for _ in range(TEXT_CONNECTION_CONCURRENCY):
        await gate.acquire()
    waiting = asyncio.Event()
    acquire = gate.acquire

    async def observed_acquire() -> bool:
        waiting.set()
        return await acquire()

    monkeypatch.setattr(gate, "acquire", observed_acquire)
    worker = asyncio.create_task(_execute(agent, str(turn_id)))
    marker_query = select(DirectorInvocation.status).where(DirectorInvocation.turn_id == turn_id)
    try:
        await asyncio.wait_for(waiting.wait(), timeout=10)
        async with agent.factory() as session:
            await _agent_scope(agent, session)
            turn = await session.get(DirectorTurn, turn_id)
            assert turn is not None
            revision = turn.revision
            marker = await session.scalar(marker_query)
        # Must commit in its own HTTP/PG transaction before the worker gets a slot.
        stopped = await asyncio.wait_for(agent.client.post(
            f"/api/v1/projects/{agent.project_id}/director/agent/turns/{turn_id}/stop",
            json={"expected_revision": revision, "request_key": "stop-while-slot-waits"},
            headers=agent.headers,
        ), timeout=10)
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == "cancelled"
    finally:
        for _ in range(TEXT_CONNECTION_CONCURRENCY):
            gate.release()
    result = await asyncio.wait_for(worker, timeout=10)
    assert result["status"] == "cancelled"
    assert result["transport_status"] != "unknown_submission"
    assert marker is None and not agent.chat.requests
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        assert await session.scalar(marker_query) is None
