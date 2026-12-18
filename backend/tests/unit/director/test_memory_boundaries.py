"""Memory settlement and recall through the Director service, with a scripted upstream."""

import json

import pytest
from app.access.models import Project
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorMessage
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError
from tests.unit.test_director_agent_service import (
    ScriptedModel,
    _memory_reply,
    _note,
    _visible_memory,
    read_shot,
    submit,
)
from tests.unit.test_director_agent_service import agent_world as agent_world


async def _pin(world, thread, key, quote, *, ui=None, **relationship):
    return await submit(world, thread.id, AgentRequest(
        content=quote, request_key=key, ui_context=ui,
    ), model=ScriptedModel(_memory_reply("收到。", [
        _note("constraint", "current_user", quote, **relationship),
    ])))


async def test_changed_focus_rejects_memory_update_but_keeps_answer(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    quote = "本镜只听风声"

    class EditShotWhileAnswering(ScriptedModel):
        async def generate(self, **kwargs):
            async with world.factory.begin() as session:
                shot = await session.get(Shot, world.shot_id)
                shot.version += 1
            return await super().generate(**kwargs)

    result = await submit(world, thread.id, AgentRequest(
        content=quote, request_key="late-scoped-note",
    ), model=EditShotWhileAnswering(_memory_reply("收到。", [
        _note("constraint", "current_user", quote),
    ])))

    assert result.status == "completed" and result.memory_status == "invalid"
    async with world.factory() as session:
        message = await session.get(DirectorMessage, result.assistant_message_id)
        assert message.content == "收到。"
        assert "conversation_memory" not in message.metadata_json


async def _forget(world, thread, identity):
    text = "请忘记钟声的限制"
    result = await submit(world, thread.id, AgentRequest(
        content=text, request_key="forget",
    ), model=ScriptedModel(_memory_reply("已忘记", forget=[{
        "item_id": identity, "evidence": {"source": "current_user", "quote": text},
    }])))
    assert result.memory_status == "updated"
    return result


async def _recall(world, thread, query, *, ui=None):
    model = ScriptedModel(AgentModelResponse(tool_calls=[
        AgentToolCall(name="history_search", call_id="search", arguments={"query": query}),
        AgentToolCall(name="director_history_read", call_id="page", arguments={}),
    ]), AgentModelResponse(text="检查完成。"))
    result = await submit(world, thread.id, AgentRequest(
        content="回看当前要求", request_key="recall", ui_context=ui,
    ), model=model)
    assert result.status == "completed" and len(model.calls) == 2
    receipts = {
        message.tool_call_id: json.loads(message.content)
        for message in model.calls[1]["messages"] if message.role == "tool"
    }
    assert receipts["page"]["ok"]
    if _visible_memory(model)["historical_update_restricted"]:
        assert not receipts["search"]["ok"]
        assert receipts["search"]["error"]["code"] == "ToolPermissionDenied"
    else:
        assert receipts["search"]["ok"] and receipts["search"]["data"]["hits"] == []
    return model


async def test_accepted_discussion_stays_on_its_object_in_the_project_thread(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        scene_ui = {"selected_refs": [{"kind": "scene", "id": shot.scene_id}]}
    shot_ui = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}

    suggestion = "可以用空桥作为转场。"
    proposed = await submit(world, thread.id, AgentRequest(
        content="给我一个转场建议", request_key="scene-suggest", ui_context=scene_ui,
    ), model=ScriptedModel(AgentModelResponse(text=suggestion)))
    assert proposed.status == "completed"
    acceptance = "同意本场用这个建议"
    accepted = await submit(world, thread.id, AgentRequest(
        content=acceptance, request_key="scene-accept", ui_context=scene_ui,
    ), model=ScriptedModel(_memory_reply("已记录本场的讨论决定。", [{
        "kind": "accepted_discussion", "evidence": [
            {"source": "h1", "quote": suggestion},
            {"source": "current_user", "quote": acceptance},
        ],
    }])))
    assert accepted.memory_status == "updated"
    rule = "本场禁止苦情结尾"
    assert (await _pin(world, thread, "scene-rule", rule, ui=scene_ui)).memory_status == "updated"

    child = await _recall(world, thread, "空桥", ui=shot_ui)
    assert [(note["kind"], note["quotes"]) for note in _visible_memory(child)["items"]] == [
        ("constraint", [rule]),
    ]
    assert all(suggestion not in m.content and acceptance not in m.content
               for call in child.calls for m in call["messages"])

    same_object = ScriptedModel(AgentModelResponse(text="继续讨论本场。"))
    result = await submit(world, thread.id, AgentRequest(
        content="回看本场决定", request_key="scene-revisit", ui_context=scene_ui,
    ), model=same_object)
    assert result.status == "completed"
    assert [(note["kind"], note["quotes"]) for note in _visible_memory(same_object)["items"]] == [
        ("accepted_discussion", [suggestion, acceptance]),
        ("constraint", [rule]),
    ]


@pytest.mark.parametrize("origin", ["current_answer", "h1"])
async def test_child_cannot_repin_an_inherited_quote_through_an_answer(agent_world, origin):
    world = agent_world
    project = await world.service.open_thread(AgentThreadCreate())
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    rule = "全片禁用钟声"
    assert (await _pin(world, project, "parent", rule)).memory_status == "updated"
    [parent] = (await world.service.read_thread(project.id))["memory"].items
    if origin == "h1":
        first = await submit(world, child.id, AgentRequest(
            content="回顾声音要求", request_key="first",
        ), model=ScriptedModel(AgentModelResponse(text=rule)))
        assert first.status == "completed"
    echo = ScriptedModel(_memory_reply(f"记下了，{rule}。", [_note("suggestion", origin, rule)]))
    result = await submit(world, child.id, AgentRequest(
        content="再核对一遍", request_key="echo",
    ), model=echo)
    assert _visible_memory(echo)["inherited_read_only"] == [parent.id]
    assert result.status == "completed" and result.memory_status == "invalid"
    async with world.factory() as db:
        row = await db.get(DirectorMessage, result.assistant_message_id)
        assert "conversation_memory" not in row.metadata_json
        turn = await db.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["reasons"] == ["root_turn_unavailable"]
    await _forget(world, project, parent.id)
    fresh = await _recall(world, child, "钟声")
    assert not _visible_memory(fresh)["items"]
    assert all(rule not in m.content for call in fresh.calls for m in call["messages"])


@pytest.mark.parametrize("change", ["forget", "replace"])
async def test_parent_change_hides_derived_answer_but_keeps_child_user_rule(agent_world, change):
    world = agent_world
    project = await world.service.open_thread(AgentThreadCreate())
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    rule = "全片禁用钟声"
    assert (await _pin(world, project, "parent", rule)).memory_status == "updated"
    [parent] = (await world.service.read_thread(project.id))["memory"].items
    paraphrase = "钟楼敲响的声音也要删掉"
    local = "本镜采用逆光"
    result = await submit(world, child.id, AgentRequest(
        content=local, request_key="local",
    ), model=ScriptedModel(_memory_reply(paraphrase, [
        _note("suggestion", "current_answer", paraphrase),
        _note("constraint", "current_user", local),
    ])))
    assert result.memory_status == "updated"
    disclosure = (await world.service.read_thread(child.id))["memory"]
    assert [item.quotes for item in disclosure.items] == [[paraphrase], [local]]
    if change == "forget":
        await _forget(world, project, parent.id)
    else:
        updated = await _pin(world, project, "replace", "全片改为禁用旁白", replaces=[parent.id])
        assert updated.memory_status == "updated"
    fresh = await _recall(world, child, "钟楼")
    for call in fresh.calls:
        assert all(rule not in m.content and paraphrase not in m.content for m in call["messages"])
    assert [local] in [note["quotes"] for note in _visible_memory(fresh)["items"]]
    [retained] = (await world.service.read_thread(child.id))["memory"].items
    assert retained.quotes == [local] and retained.status == "active"


async def _rules(world):
    thread = await world.service.open_thread(AgentThreadCreate())
    ui = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
    for key, quote in (("film", "全片不要苦情结尾"), ("scene", "本场只听脚步声")):
        assert (await _pin(world, thread, key, quote, ui=ui)).memory_status == "updated"
    film, scene = (await world.service.read_thread(thread.id))["memory"].items
    return thread, ui, film, scene


@pytest.mark.parametrize(("wording", "target"), [
    ("这一镜可以有一声钟响", None),
    ("这一镜可以有一声钟响", "scene"),
    ("这一镜只加一声钟响", "scene"),
    ("这一镜能否破例加钟声？", "scene"),
    ("仅此镜破例加一声钟响", None),
    ("仅此镜破例加一声钟响", "film"),
    ("仅此镜改用逆光", "scene"),
    ("仅此镜逆光，这一镜可以有一声钟响", "scene"),
])
async def test_local_conflict_needs_the_right_rule_and_user_confirmation(
    agent_world, wording, target,
):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    relation = {"exception_to": {"scene": scene.id, "film": film.id}[target]} if target else {}
    result = await _pin(world, thread, "unconfirmed", wording, ui=ui, **relation)
    assert result.status == "completed" and result.memory_status == "invalid"
    assert result.memory_issue == "exception_unconfirmed"
    assert (await world.service.read_thread(thread.id))["memory"].items == [film, scene]


@pytest.mark.parametrize("wording", [
    "本镜采用逆光", "仅此镜保留近景", "这一镜不要旁白", "本镜只留脚步声", "本镜加重脚步声",
])
async def test_compatible_local_directions_need_no_exception(agent_world, wording):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    result = await _pin(world, thread, "compatible", wording, ui=ui)
    assert result.memory_status == "updated"
    items = (await world.service.read_thread(thread.id))["memory"].items
    assert items[:2] == [film, scene]
    assert items[2].quotes == [wording] and items[2].exception_to is None


@pytest.mark.parametrize(("original", "quote"), [
    ("能否仅此镜破例加钟声？", "仅此镜破例加钟声"),
    ("不要仅此镜破例加钟声", "仅此镜破例加钟声"),
    ("不要在此镜破例加钟声", "此镜破例加钟声"),
    ("不允许在此镜破例加钟声", "此镜破例加钟声"),
    ("别在此镜破例加钟声", "此镜破例加钟声"),
    ("不要再在此镜破例加钟声", "此镜破例加钟声"),
])
async def test_truncated_quote_cannot_turn_a_question_or_denial_into_consent(
    agent_world, original, quote,
):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    result = await submit(world, thread.id, AgentRequest(
        content=original, request_key="trimmed", ui_context=ui,
    ), model=ScriptedModel(_memory_reply("需要核对。", [
        _note("constraint", "current_user", quote, exception_to=scene.id),
    ])))
    assert result.memory_issue == "exception_unconfirmed"
    assert (await world.service.read_thread(thread.id))["memory"].items == [film, scene]


@pytest.mark.parametrize("child_first", [True, False])
async def test_same_response_cannot_bypass_the_parent_check_by_reordering(agent_world, child_first):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    ui = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
    scene, shot = "本场只听脚步声", "这一镜可以有一声钟响"
    notes = [_note("constraint", "current_user", text) for text in (scene, shot)]
    result = await submit(world, thread.id, AgentRequest(
        content=f"{scene}，{shot}", request_key="batch", ui_context=ui,
    ), model=ScriptedModel(_memory_reply("请核对范围。", notes[::-1] if child_first else notes)))
    assert result.memory_issue == "exception_unconfirmed"
    assert (await world.service.read_thread(thread.id))["memory"] is None


@pytest.mark.parametrize("bound", [True, False])
async def test_scope_only_confirmation_needs_its_original_question(agent_world, bound):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    ui = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
    assert (await _pin(world, thread, "scene", "本场只听脚步声", ui=ui)).memory_status == "updated"
    [scene] = (await world.service.read_thread(thread.id))["memory"].items
    request = "这一镜可以有一声钟响"
    reply = "只在这一镜破例"
    question = await submit(world, thread.id, AgentRequest(
        content=request, request_key="ask", ui_context=ui,
    ), model=ScriptedModel(AgentModelResponse(text=json.dumps({
        "protocol": "dramaforge_reply_v1", "answer": "只改这一镜还是改整场？",
        "question": {"options": [reply, "改整场"]},
    }, ensure_ascii=False))))
    assert question.status == "completed" and question.assistant_message_id
    result = await submit(world, thread.id, AgentRequest(
        content=reply, request_key="choose", ui_context=ui,
        question_message_id=question.assistant_message_id if bound else None,
    ), model=ScriptedModel(_memory_reply("收到。", [{
        "kind": "constraint", "exception_to": scene.id, "evidence": [
            {"source": "h2", "quote": request}, {"source": "current_user", "quote": reply},
        ],
    }])))
    items = (await world.service.read_thread(thread.id))["memory"].items
    if bound:
        assert result.memory_status == "updated"
        assert items[1].exception_to == scene.id and items[1].quotes == [request, reply]
    else:
        assert result.memory_issue == "exception_unconfirmed" and items == [scene]


async def test_unresolved_conflict_is_not_reimported_by_history(agent_world):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    direction = "这一镜改用苦情结尾"
    rejected = await _pin(world, thread, "conflict", direction, ui=ui)
    assert rejected.memory_issue == "exception_unconfirmed"
    fresh = await _recall(world, thread, "改用苦情", ui=ui)
    assert all(direction not in m.content for call in fresh.calls for m in call["messages"])
    page = await world.service.read_thread(thread.id)
    assert page["memory"].items == [film, scene]
    assert direction in [message["content"] for message in page["messages"]]


async def test_an_unrelated_local_direction_does_not_authorize_replacement(agent_world):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    result = await _pin(world, thread, "unrelated", "本场改用逆光", ui=ui, replaces=[scene.id])
    assert result.memory_status == "invalid"
    assert (await world.service.read_thread(thread.id))["memory"].items == [film, scene]


@pytest.mark.parametrize("wording", [
    "不要把本场只听脚步声改成只留雨声",
    "别把本场只听脚步声改成只留雨声",
    "不要再把本场只听脚步声改成只留雨声",
    "本场改为只留雨声吗",
])
async def test_denied_or_questioned_correction_cannot_replace_a_rule(agent_world, wording):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    result = await _pin(world, thread, "denied", wording, ui=ui, replaces=[scene.id])
    assert result.memory_status == "invalid"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["reasons"] == ["replacement_unavailable"]
    assert (await world.service.read_thread(thread.id))["memory"].items == [film, scene]


async def test_replacement_evidence_must_come_from_the_correction(agent_world):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    changed, unrelated = "本场改为只留雨声", "本场使用逆光"
    result = await submit(world, thread.id, AgentRequest(
        content=f"{changed}，{unrelated}", request_key="mixed", ui_context=ui,
    ), model=ScriptedModel(_memory_reply("收到。", [
        _note("constraint", "current_user", unrelated, replaces=[scene.id]),
    ])))
    assert result.memory_status == "invalid"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["reasons"] == ["replacement_unavailable"]
    assert (await world.service.read_thread(thread.id))["memory"].items == [film, scene]


@pytest.mark.parametrize(("wording", "revised"), [
    ("本场改为只留雨声", "本场改为只留雨声"),
    ("把“本场只听脚步声”改成“本场只留雨声”", "把“本场只听脚步声”改成“本场只留雨声”"),
    ("请纠正本场的创作参考「本场只听脚步声」，改为：本场保留环境氛围", "本场保留环境氛围"),
])
async def test_only_the_named_rule_can_be_replaced(agent_world, wording, revised):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    light = "本场使用逆光"
    assert (await _pin(world, thread, "light", light, ui=ui)).memory_status == "updated"
    retained = (await world.service.read_thread(thread.id))["memory"].items[-1]
    for key, targets in (("wrong", [retained.id]), ("extra", [scene.id, retained.id])):
        rejected = await submit(world, thread.id, AgentRequest(
            content=wording, request_key=key, ui_context=ui,
        ), model=ScriptedModel(_memory_reply("收到。", [
            _note("constraint", "current_user", revised, replaces=targets),
        ])))
        assert rejected.memory_status == "invalid"
        assert (await world.service.read_thread(thread.id))["memory"].items == [
            film, scene, retained,
        ]
    if wording == revised:
        rejected = await _pin(world, thread, "none", revised, ui=ui)
        assert rejected.memory_status == "invalid"
    result = await submit(world, thread.id, AgentRequest(
        content=wording, request_key="right", ui_context=ui,
    ), model=ScriptedModel(_memory_reply("收到。", [
        _note("constraint", "current_user", revised, replaces=[scene.id]),
    ])))
    assert result.memory_status == "updated"
    items = (await world.service.read_thread(thread.id))["memory"].items
    assert items[:2] == [film, retained] and items[2].quotes == [revised]


async def test_shot_exception_qualifies_the_actual_inherited_rule(agent_world):
    world = agent_world
    project, ui, _, scene = await _rules(world)
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    result = await _pin(world, child, "implicit", "本镜加入钟声")
    assert result.memory_issue == "exception_unconfirmed"
    approved = await _pin(world, child, "explicit", "只在本镜加钟声", exception_to=scene.id)
    assert approved.memory_status == "updated"
    [exception] = (await world.service.read_thread(child.id))["memory"].items
    assert exception.status == "active" and exception.exception_to == scene.id
    changed = await _pin(world, project, "change", "本场改为只留风声", ui=ui, replaces=[scene.id])
    assert changed.memory_status == "updated"
    [stale] = (await world.service.read_thread(child.id))["memory"].items
    assert stale.status == "stale" and stale.stale_reason == "exception_parent_changed"
    model = await _recall(world, child, "钟声")
    assert all("钟声" not in m.content for call in model.calls for m in call["messages"])


async def test_parent_correction_expires_only_the_confirmed_exception(agent_world):
    world = agent_world
    thread, ui, film, scene = await _rules(world)
    light = "本镜保留逆光"
    assert (await _pin(world, thread, "light", light, ui=ui)).memory_status == "updated"
    bell = "仅此镜破例加一声钟响"
    result = await _pin(world, thread, "exception", bell, ui=ui, exception_to=scene.id)
    assert result.memory_status == "updated"
    items = (await world.service.read_thread(thread.id))["memory"].items
    assert items[:2] == [film, scene] and items[-1].exception_to == scene.id
    revised = "本场改为只留雨声"
    update = await _pin(world, thread, "correct", revised, ui=ui, replaces=[scene.id])
    assert update.memory_status == "updated"
    fresh = await _recall(world, thread, "钟响", ui=ui)
    assert all(bell not in m.content for call in fresh.calls for m in call["messages"])
    assert [item["quotes"] for item in _visible_memory(fresh)["items"]] == [
        film.quotes, [light], [revised],
    ]
    stale = (await world.service.read_thread(thread.id))["memory"].items[-1]
    assert stale.id == items[-1].id and stale.stale_reason == "exception_parent_changed"


@pytest.mark.parametrize("focused", [False, True], ids=["project", "shot-ui"])
async def test_project_thread_preference_survives_unrelated_shot_edit(agent_world, focused):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    quote = "我偏好全片使用自然光"
    context = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]} if focused else None
    remembered = await submit(world, thread.id, AgentRequest(
        content=quote, request_key="thread-preference", ui_context=context,
        memory_scope="project" if focused else None,
        expected_versions={f"shot:{world.shot_id}": 1} if focused else {},
    ), model=ScriptedModel(
        read_shot(world.shot_id),
        _memory_reply("收到。", [_note("preference", "current_user", quote)]),
    ))
    assert remembered.memory_status == "updated"
    async with world.factory.begin() as session:
        row = await session.get(DirectorMessage, remembered.assistant_message_id)
        [note] = row.metadata_json["conversation_memory"]["entries"]
        assert note["stability"] == "thread" and note["scope_type"] == "project"
        project = await session.get(Project, world.service.project_id)
        assert note["observed_versions"] == {f"project:{project.id}": project.version}
        shot = await session.get(Shot, world.shot_id)
        shot.version += 1
        # Simulate an unrelated edit that also advances the coarse project revision.
        project.version += 1
    following = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    result = await submit(world, thread.id, AgentRequest(
        content="继续讨论全片风格", request_key="after-edit", ui_context=context,
    ), model=following)
    assert result.status == "completed"
    [visible] = _visible_memory(following)["items"]
    assert visible["id"] == note["id"] and visible["quotes"] == [quote]


@pytest.mark.parametrize(
    "damage", ["three-records", "four-records", "malformed-order", "missing-message", "repair"],
)
async def test_fallback_recovers_only_proven_survivors_within_three_records(agent_world, damage):
    from app.director.memory_records import _hash

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    survivor = "全片使用自然光"
    secret = "全片禁用旧城钟声"
    first = await submit(world, thread.id, AgentRequest(
        content=f"{survivor}，{secret}", request_key="start",
    ), model=ScriptedModel(_memory_reply("收到。", [
        _note("constraint", "current_user", survivor),
        _note("constraint", "current_user", secret),
    ])))
    assert first.memory_status == "updated"
    kept, removed = (await world.service.read_thread(thread.id))["memory"].items
    forgotten = await _forget(world, thread, removed.id)
    updates = [forgotten]
    if damage in {"three-records", "four-records"}:
        followups = ["全片采用低饱和色调", "全片使用固定机位", "全片保留胶片颗粒"]
        for index, wording in enumerate(followups[:3 if damage == "four-records" else 2]):
            update = await _pin(world, thread, f"add-{index}", wording)
            assert update.memory_status == "updated"
            updates.append(update)
    async with world.factory.begin() as session:
        for update in updates:
            row = await session.get(DirectorMessage, update.assistant_message_id)
            if damage in {"missing-message", "repair"}:
                await session.delete(row)
            elif damage == "malformed-order":
                raw = {**row.metadata_json["conversation_memory"], "suppression_order": []}
                row.metadata_json = {"conversation_memory": raw}
                turn = await session.get(DirectorTurn, update.turn_id)
                audit = {**turn.response_summary["memory_update"], "record_hash": _hash(raw)}
                turn.response_summary = {**turn.response_summary, "memory_update": audit}
            else:
                row.metadata_json = {}
    if damage == "repair":
        repair = await _pin(world, thread, "repair", "全片保留胶片颗粒")
        assert repair.memory_status == "updated"
        async with world.factory.begin() as session:
            row = await session.get(DirectorMessage, repair.assistant_message_id)
            row.metadata_json = {}
    expected_ids = [] if damage == "four-records" else [kept.id]
    disclosure = (await world.service.read_thread(thread.id))["memory"]
    assert [item.id for item in disclosure.items] == expected_ids
    model = await _recall(world, thread, "旧城")
    assert [item["id"] for item in _visible_memory(model)["items"]] == expected_ids
    assert all(secret not in m.content for call in model.calls for m in call["messages"])


async def test_history_search_reads_parent_conversations_with_origin(agent_world):
    world = agent_world
    project = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        assert shot is not None
        scene_id = shot.scene_id
    scene = await world.service.open_thread(AgentThreadCreate(
        scope_type="scene", scope_entity_id=scene_id,
    ))
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    film_quote = "全片禁用旧城钟声"
    scene_quote = "本场只听脚步声"
    child_quote = "本镜采用逆光"
    assert (await _pin(world, project, "parent-film", film_quote)).memory_status == "updated"
    assert (await _pin(world, scene, "parent-scene", scene_quote)).memory_status == "updated"
    assert (await _pin(world, child, "local-shot", child_quote)).memory_status == "updated"

    async def search(thread, query, key):
        model = ScriptedModel(AgentModelResponse(tool_calls=[
            AgentToolCall(name="history_search", call_id="search", arguments={"query": query}),
        ]), AgentModelResponse(text="检查完成。"))
        result = await submit(world, thread.id, AgentRequest(
            content="回看当前要求", request_key=key,
        ), model=model)
        assert result.status == "completed"
        receipt = {
            message.tool_call_id: json.loads(message.content)
            for message in model.calls[1]["messages"] if message.role == "tool"
        }["search"]
        assert receipt["ok"], receipt
        return receipt["data"]["hits"]

    film_hits = await search(child, "旧城", "search-film")
    assert [
        (hit["source_thread_id"], hit["scope_type"], hit["scope_entity_id"], hit["excerpt"])
        for hit in film_hits
    ] == [(str(project.id), "project", str(world.service.project_id), film_quote)]
    scene_hits = await search(child, "脚步声", "search-scene")
    assert [
        (hit["source_thread_id"], hit["scope_type"], hit["scope_entity_id"])
        for hit in scene_hits
    ] == [(str(scene.id), "scene", str(scene_id))]
    # Parent conversations never search downward into child notes.
    assert await search(project, "逆光", "search-child-from-parent") == []
    own_hits = await search(child, "逆光", "search-own")
    assert [
        (hit["source_thread_id"], hit["scope_type"]) for hit in own_hits
    ] == [(str(child.id), "shot")]


async def test_promote_scoped_note_to_project_and_withdraw(agent_world):
    world = agent_world
    project = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        assert shot is not None
        scene_id = shot.scene_id
    scene = await world.service.open_thread(AgentThreadCreate(
        scope_type="scene", scope_entity_id=scene_id,
    ))
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    quote = "本场只听脚步声"
    assert (await _pin(world, scene, "scene-rule", quote)).memory_status == "updated"
    [note] = (await world.service.read_thread(scene.id))["memory"].items
    assert note.promotion_eligible and not note.promoted

    promoted = await world.service.promote_thread_memory(scene.id, note.id)
    assert [
        (item.quotes, item.scope_type, item.promoted, item.promotion_eligible)
        for item in promoted.items
    ] == [([quote], "scene", True, False)]
    repeated = await world.service.promote_thread_memory(scene.id, note.id)
    assert [item.id for item in repeated.items] == [note.id]

    project_memory = (await world.service.read_thread(project.id))["memory"]
    assert [
        (item.quotes, item.scope_type, item.promoted) for item in project_memory.items
    ] == [([quote], "project", True)]
    child_model = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    child_result = await submit(world, child.id, AgentRequest(
        content="继续讨论本场", request_key="child-after-promote",
    ), model=child_model)
    assert child_result.status == "completed"
    assert [
        (item["quotes"], item["scope_type"]) for item in _visible_memory(child_model)["items"]
    ] == [([quote], "project")]

    withdrawn = await world.service.withdraw_thread_memory_promotion(scene.id, note.id)
    assert withdrawn.items[0].promoted is False and withdrawn.items[0].promotion_eligible is True
    assert (await world.service.read_thread(project.id))["memory"] is None
    child_after = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    await submit(world, child.id, AgentRequest(
        content="继续讨论本场", request_key="child-after-withdraw",
    ), model=child_after)
    assert [
        (item["quotes"], item["scope_type"]) for item in _visible_memory(child_after)["items"]
    ] == [([quote], "scene")]


@pytest.mark.parametrize("change", ["promote", "withdraw"])
@pytest.mark.parametrize("during", ["model", "tool"])
async def test_inflight_project_turn_rechecks_rule_promotions(
    agent_world, monkeypatch, change, during,
):
    from app.director.assistant_models import DirectorToolCall
    from app.director.proposal_bridge import ProposalBridge
    from sqlalchemy import select

    world = agent_world
    project_thread = await world.service.open_thread(AgentThreadCreate())
    scoped = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    quote = "本镜禁用旧城钟声"
    assert (await _pin(world, scoped, "promotion-root", quote)).memory_status == "updated"
    [note] = (await world.service.read_thread(scoped.id))["memory"].items
    assert note.promotion_eligible
    if change == "withdraw":
        await world.service.promote_thread_memory(scoped.id, note.id)

    async def change_promotion():
        if change == "withdraw":
            await world.service.withdraw_thread_memory_promotion(scoped.id, note.id)
        else:
            await world.service.promote_thread_memory(scoped.id, note.id)

    if during == "tool":
        execute = ProposalBridge.tool_step

        async def finish_read(self, context, lease, call, step):
            result = await execute(self, context, lease, call, step)
            assert result["ok"]
            await change_promotion()
            return result

        monkeypatch.setattr(ProposalBridge, "tool_step", finish_read)

    class ReturnAfterChange(ScriptedModel):
        async def generate(self, **kwargs):
            first = not self.calls
            response = await super().generate(**kwargs)
            if first and during == "model":
                await change_promotion()
            return response

    model = ReturnAfterChange(
        read_shot(world.shot_id, "read-before-memory-change"),
        AgentModelResponse(text="旧选择不应继续发布。"),
    )
    result = await submit(world, project_thread.id, AgentRequest(
        content="查看这个镜头，不更改作品。", request_key="promotion-inflight",
    ), model=model)
    expected = [quote] if change == "withdraw" else []
    assert [item["quotes"][0] for item in _visible_memory(model)["items"]] == expected
    assert result.status == "stale" and result.stop_reason == "context_stale", result
    assert result.assistant_message_id is None and len(model.calls) == 1
    assert not result.proposal_ids
    async with world.factory() as session:
        rows = list(await session.scalars(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == result.turn_id,
        )))
        # A read committed before the rule changed remains an honest historical receipt.
        assert len(rows) == (1 if during == "tool" else 0)
    finished = (await world.service.read_thread(project_thread.id))["messages"]
    assert all("旧选择不应继续发布" not in item["content"] for item in finished)


async def test_rule_snapshot_is_scoped_to_actor_and_project_even_when_empty(agent_world):
    from uuid import uuid4

    from app.director.memory_promotions import promotion_snapshot

    world = agent_world
    actor, project = world.service.actor_id, world.service.project_id
    other_actor = uuid4()
    scoped = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    quote = "此镜不配旁白"
    assert (await _pin(world, scoped, "isolated-rule", quote)).memory_status == "updated"
    [note] = (await world.service.read_thread(scoped.id))["memory"].items

    async def all_scopes():
        async with world.factory() as session:
            own = await promotion_snapshot(session, actor_id=actor, project_id=project)
            bystander = await promotion_snapshot(session, actor_id=other_actor, project_id=project)
            other = await promotion_snapshot(
                session, actor_id=actor, project_id=world.other_project_id,
            )
        return own, bystander, other

    own, bystander, other = await all_scopes()
    assert own[0] == bystander[0] == other[0] == frozenset()
    assert len({own[1], bystander[1], other[1]}) == 3
    await world.service.promote_thread_memory(scoped.id, note.id)
    updated, same_bystander, same_other = await all_scopes()
    assert updated[0] == frozenset({note.id}) and updated[1] != own[1]
    assert (same_bystander, same_other) == (bystander, other)
    await world.service.withdraw_thread_memory_promotion(scoped.id, note.id)
    assert await all_scopes() == (own, bystander, other)


async def test_legacy_accepted_turn_still_checks_original_memory_identity(agent_world):
    from tests.unit.test_director_agent_service import accept_turn, execute

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="继续当前讨论。"))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="继续讨论。", request_key="legacy-memory-snapshot",
    ), model=model)
    async with world.factory.begin() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        frozen = dict(turn.intent_snapshot)
        selection = dict(frozen["conversation_memory_selection"])
        assert len(selection.pop("promotion_fingerprint")) == 64
        frozen["conversation_memory_selection"] = selection
        turn.intent_snapshot = frozen
    assert (await execute(world, accepted, model=model)).status == "completed"
    assert len(model.calls) == 1


async def test_only_direct_user_rules_can_be_promoted(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    answer = "建议本镜逆光。"
    result = await submit(world, thread.id, AgentRequest(
        content="给我一个建议", request_key="suggestion",
    ), model=ScriptedModel(_memory_reply(answer, [
        _note("suggestion", "current_answer", answer),
    ])))
    assert result.memory_status == "updated"
    [note] = (await world.service.read_thread(thread.id))["memory"].items
    assert note.quotes == [answer] and not note.promotion_eligible
    with pytest.raises(ValidationAppError) as rejected:
        await world.service.promote_thread_memory(thread.id, note.id)
    assert rejected.value.details["code"] == "MEMORY_PROMOTION_UNAVAILABLE"


async def test_corrupt_record_restarts_only_from_new_user_evidence(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    secret = "全片禁用旧城钟声"
    assert (await _pin(world, thread, "old", secret)).memory_status == "updated"
    [old] = (await world.service.read_thread(thread.id))["memory"].items
    forgotten = await _forget(world, thread, old.id)
    async with world.factory.begin() as db:
        message = await db.get(DirectorMessage, forgotten.assistant_message_id)
        message.metadata_json = {"conversation_memory": {"entries": []}}
    invented = await submit(world, thread.id, AgentRequest(
        content="请重新整理", request_key="invented",
    ), model=ScriptedModel(_memory_reply(secret, [_note("suggestion", "current_answer", secret)])))
    assert invented.memory_status == "invalid"
    quote = "请记住全片使用自然光"
    recovered = await _pin(world, thread, "fresh", quote)
    assert recovered.memory_status == "updated"
    async with world.factory() as db:
        message = await db.get(DirectorMessage, recovered.assistant_message_id)
        record = message.metadata_json["conversation_memory"]
        assert record["historical_update_restricted"] is True
        [entry] = record["entries"]
        assert entry["roots"][0]["turn_id"] == str(recovered.turn_id)
    model = await _recall(world, thread, "旧城")
    assert [item["quotes"] for item in _visible_memory(model)["items"]] == [[quote]]
    assert all(secret not in m.content for call in model.calls for m in call["messages"])
