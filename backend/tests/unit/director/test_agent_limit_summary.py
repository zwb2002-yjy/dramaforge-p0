from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director.agent_harness import AgentLimits, DirectorAgentHarness, next_step_for_limit
from langgraph.checkpoint.memory import MemorySaver


async def test_tool_limit_returns_a_summary_and_a_next_step_without_another_call():
    model_calls = []
    tools_run = []

    async def model(messages, step):
        model_calls.append(step)
        return AgentModelResponse(
            text="已找到旧分镜中桥头的位置。",
            tool_calls=[
                AgentToolCall(name="shot_get", call_id=key, arguments={})
                for key in ("first", "second")
            ],
        )

    async def tool(call, step):
        tools_run.append(call.call_id)
        return {"ok": True}

    async def guard():
        pass

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(tool_calls=1),
        model=model, tool=tool, guard=guard,
    ).run(messages=[AgentMessage(role="user", content="核对旧分镜。")], checkpoint_key="summary")

    assert state["stop_reason"] == "tool_call_limit"
    assert "桥头" in state["answer"]
    assert "已取得 1 项工具结果" in state["answer"]
    assert next_step_for_limit(state["stop_reason"])
    assert model_calls == [1] and tools_run == ["first"]
