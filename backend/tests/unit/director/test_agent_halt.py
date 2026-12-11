from __future__ import annotations

import asyncio
import json

from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director import agent_harness
from app.director.agent_harness import AgentLimits, DirectorAgentHarness
from langgraph.checkpoint.memory import MemorySaver
from tests.unit.test_director_agent_harness import FakeModel, _allow, _inputs


async def test_no_progress_stops_waiting_tool_and_checkpoints_prior_fact(monkeypatch):
    monkeypatch.setattr(agent_harness, "NO_PROGRESS_SECONDS", 0.1)
    names = ["shot_get", "assets_list", "project_get"]
    model = FakeModel([AgentModelResponse(tool_calls=[
        AgentToolCall(name=name, call_id=name, arguments={}) for name in names
    ])])

    async def tool(call, step):
        if call.name == "assets_list":
            await asyncio.Event().wait()
        assert call.name == "shot_get"
        return {"ok": True, "data": {"shot_number": 7, "dialogue": "private-reference-dialogue"}}

    saver = MemorySaver()
    harness = DirectorAgentHarness(
        checkpointer=saver, limits=AgentLimits(), model=model, tool=tool, guard=_allow,
        tools=[{"type": "function", "function": {"name": name}} for name in names],
    )
    state = await harness.run(messages=_inputs(), checkpoint_key="stalled")
    saved = await saver.aget_tuple({"configurable": {"thread_id": "stalled"}})

    assert state["stop_reason"] == "no_progress"
    receipt = state["halt_receipt"]
    assert receipt == saved.checkpoint["channel_values"]["halt_receipt"]
    assert receipt["phase"] == "tools"
    assert receipt["completed_tools"] == {"shot_get": 1}
    assert receipt["not_completed"] == receipt["not_executed"] == 1
    assert "private-reference-dialogue" not in str(receipt)
    tool_messages = [
        json.loads(row["content"]) for row in state["messages"] if row["role"] == "tool"
    ]
    assert [row.get("execution_status") for row in tool_messages] == [
        None, "not_completed", "not_executed",
    ]


async def test_no_progress_clock_resets_after_a_distinct_read_result():
    now = 0
    attempted = []

    async def model(messages, step):
        nonlocal now
        attempted.append(step)
        now += 100
        if step == 3:
            return AgentModelResponse(text="核对结束。")
        return AgentModelResponse(tool_calls=[
            AgentToolCall(name="shot_get", call_id=str(step), arguments={"shot": step})
        ])

    async def tool(call, step):
        return {"ok": True, "data": {"shot_number": step}}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool,
        guard=_allow, clock=lambda: now,
    ).run(messages=_inputs(), checkpoint_key="distinct-results")

    assert state["stop_reason"] == "completed"
    assert attempted == [1, 2, 3]
