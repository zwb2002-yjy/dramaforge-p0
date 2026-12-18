import json

from app.contracts.agent import AgentMessage
from app.director.agent_context import fit_agent_context


def test_context_estimate_compacts_old_turns_and_preserves_the_current_request():
    current = "请保留这次请求中指定的原建筑位置。"
    messages = [AgentMessage(role="system", content="只使用经过授权的资料。")]
    for site in ("钟楼", "石桥", "山门"):
        messages += [
            AgentMessage(role="user", content=f"核对{site}。" + "旧对话。" * 650),
            AgentMessage(role="assistant", content=f"留待核对{site}位置。" + "旧回复。" * 450),
        ]
    messages.append(AgentMessage(role="user", content=current))

    context = fit_agent_context(messages=messages, tools=[], max_bytes=64000, max_input_tokens=800)

    assert context.estimated_input_tokens <= 800
    assert context.omitted_history_groups == 3
    assert context.messages[0] == messages[0]
    assert context.messages[-1].content == current
    summary = json.loads(context.messages[1].content)["history_compaction"]
    assert any("山门" in turn["user"] for turn in summary["summarized_turns"])
    assert "旧对话。" * 650 not in context.request_json
    assert len(context.original_messages) == len(messages)
