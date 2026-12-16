"""Task roots survive bounded history and only explicit output changes replace them."""

import json

import pytest
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorMessage
from app.director.task_root import starts_replacement_task
from app.director.turn_models import DirectorTurn
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, _memory_reply, _note, submit
from tests.unit.test_director_agent_service import agent_world as agent_world


@pytest.mark.parametrize("message", [
    "不做预告片了，改正片，按完整故事展开。",
    "改为正片，按完整故事展开。",
    "取消预告片，制作完整影片。",
])
def test_explicit_replacement_with_a_different_deliverable_starts_a_new_task_root(message):
    assert starts_replacement_task("制作一支两分钟的预告片，避免提前透露结局。", message)


@pytest.mark.parametrize("message", [
    "预告片不要旁白，突出环境音。",
    "不需要字幕，但预告片继续保留。",
    "不要正片，继续保留预告片。",
    "把预告片改为三分钟。",
    "先做海报，预告片继续。",
    "暂时不讨论正片，预告片继续。",
    "不要字幕了，继续制作正片。",
])
def test_task_root_does_not_change_for_a_detail_edit_or_an_unrelated_negation(message):
    assert not starts_replacement_task("制作一支两分钟的预告片。", message)


def test_english_replacement_and_overlapping_deliverable_names():
    assert starts_replacement_task("Make a trailer", "Switch to a feature film")
    assert starts_replacement_task("制作预告短片", "不做预告短片，改为正片")
    assert not starts_replacement_task("制作预告短片", "预告短片不要字幕")


async def test_task_root_survives_more_than_twenty_turns_and_archives_the_old_root(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = await submit(world, thread.id, AgentRequest(
        content="制作预告片，避免提前透露结局。", request_key="root-original",
    ), model=ScriptedModel(AgentModelResponse(text="已收到")))
    async with world.factory() as session:
        original_turn = await session.get(DirectorTurn, original.turn_id)
        original_root = original_turn.task_root_message_id
    assert original_root is not None
    last_model = None
    for index in range(21):
        last_model = ScriptedModel(AgentModelResponse(text="继续讨论"))
        result = await submit(world, thread.id, AgentRequest(
            content=f"继续第{index + 1}步，保持当前方案。", request_key=f"root-follow-{index}",
        ), model=last_model)
        assert result.status == "completed"
    async with world.factory() as session:
        current = await session.get(DirectorTurn, result.turn_id)
        assert current.task_root_message_id == original_root
        assert current.response_summary["history_selection"]["window_omitted_groups"] > 0
    assert last_model is not None
    compressed = [
        json.loads(message.content)["history_compaction"]
        for message in last_model.calls[0]["messages"]
        if message.role == "system" and '"history_compaction"' in message.content
    ]
    assert compressed and compressed[0]["directory"]["task_root"] == {
        "message_id": str(original_root), "content": "制作预告片，避免提前透露结局。",
    }
    replacement = "不做预告片了，改正片，保留北岸灯塔。"
    changed = await submit(world, thread.id, AgentRequest(
        content=replacement, request_key="root-replace",
    ), model=ScriptedModel(_memory_reply("转向正片", [
        _note("constraint", "current_user", replacement),
    ])))
    assert changed.status == "completed" and changed.memory_status == "updated"
    [note] = (await world.service.read_thread(thread.id))["memory"].items
    assert note.quotes == [replacement]

    detail = ScriptedModel(AgentModelResponse(text="保留环境音"))
    next_turn = await submit(world, thread.id, AgentRequest(
        content="正片不要旁白，突出环境音。", request_key="root-detail",
    ), model=detail)
    assert next_turn.status == "completed"
    async with world.factory() as session:
        changed_turn = await session.get(DirectorTurn, changed.turn_id)
        following = await session.get(DirectorTurn, next_turn.turn_id)
        root = await session.get(DirectorMessage, changed_turn.task_root_message_id)
        original_turn = await session.get(DirectorTurn, original.turn_id)
        assert root.turn_id == changed.turn_id
        assert following.task_root_message_id == root.id != original_root
        assert original_turn.task_root_message_id == original_root
        assert await session.scalar(select(DirectorMessage.content).where(
            DirectorMessage.id == original_root,
        )) == "制作预告片，避免提前透露结局。"
    [directory] = [
        json.loads(message.content)["history_compaction"]["directory"]
        for message in detail.calls[0]["messages"]
        if message.role == "system" and '"history_compaction"' in message.content
    ]
    assert directory["task_root"] == {"message_id": str(root.id), "content": replacement}
    assert str(original_root) not in json.dumps(directory)

    forget = "请忘记刚才保留的那条要求。"
    forgotten = await submit(world, thread.id, AgentRequest(
        content=forget, request_key="root-forget",
    ), model=ScriptedModel(_memory_reply("已忘记", forget=[{
        "item_id": note.id, "evidence": {"source": "current_user", "quote": forget},
    }])))
    assert forgotten.status == "completed" and forgotten.memory_status == "updated"
    assert (await world.service.read_thread(thread.id))["memory"].items == []

    follow = ScriptedModel(AgentModelResponse(tool_calls=[
        AgentToolCall(name="history_search", call_id="root-search", arguments={"query": "灯塔"}),
        AgentToolCall(name="director_history_read", call_id="root-page", arguments={}),
    ]), AgentModelResponse(text="已核对当前讨论。"))
    after = await submit(world, thread.id, AgentRequest(
        content="请查阅历史，继续当前任务。", request_key="root-after-forget",
    ), model=follow)
    assert after.status == "completed" and len(follow.calls) == 2
    for call in follow.calls:
        assert all("北岸灯塔" not in message.content for message in call["messages"])
        [directory] = [
            json.loads(message.content)["history_compaction"]["directory"]
            for message in call["messages"]
            if message.role == "system" and '"history_compaction"' in message.content
        ]
        assert "task_root" not in directory
    receipts = {
        message.tool_call_id: json.loads(message.content)
        for message in follow.calls[1]["messages"] if message.role == "tool"
    }
    assert receipts["root-search"]["ok"] and receipts["root-search"]["data"]["hits"] == []
    assert receipts["root-page"]["ok"]


@pytest.mark.parametrize("damage", ["content", "actor", "suppressed"])
async def test_task_root_never_bypasses_quote_identity_or_memory_suppression(agent_world, damage):
    from dataclasses import replace

    from app.access.models import Project
    from app.director.memory_records import MemorySelection

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    result = await submit(world, thread.id, AgentRequest(
        content="制作一支预告片。", request_key=f"root-protection-{damage}",
    ), model=ScriptedModel(AgentModelResponse(text="已收到")))
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        root = await session.get(DirectorMessage, turn.task_root_message_id)
        memory = MemorySelection(None, None, ())
        if damage == "content":
            root.content = "制作正片"
        elif damage == "actor":
            root.created_by = None
        else:
            memory = replace(memory, suppressed={f"{root.id}:0": [(0, len(root.content))]})
        await session.flush()
        project = await session.get(Project, turn.project_id)
        quote, sources = await world.service._context.task_root(
            session, turn=turn, project=project, memory=memory,
        )
        assert quote is None and not sources.has_sources
