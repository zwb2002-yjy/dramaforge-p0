"""A tapped choice is derived from the asking turn, even outside the history window."""

import json
from uuid import uuid4

import pytest
from app.access.models import Project
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_sources import AgentSourceBasis
from app.director.assistant_models import DirectorMessage
from app.director.invocation_models import DirectorInvocation
from app.director.personal_skill import DirectorPersonalSkillSave
from app.director.research_discussion import ResearchDiscussionRef
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError
from sqlalchemy import select
from tests.unit.test_director_agent_service import (
    ScriptedModel,
    _memory_reply,
    _note,
    _selected_research_fixture,
    accept_turn,
    execute,
    submit,
)
from tests.unit.test_director_agent_service import agent_world as agent_world

CHOICE = "保留旧桥的钟声"


async def _ask(world, thread_id, *, research=False):
    ref = ResearchDiscussionRef(
        result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
    ) if research else None
    model = ScriptedModel(AgentModelResponse(text=json.dumps({
        "protocol": "dramaforge_reply_v1", "answer": "哪种声音适合片尾？",
        "question": {"options": [CHOICE, "只留环境音"]},
    }, ensure_ascii=False)))
    asked = await submit(world, thread_id, AgentRequest(
        content="讨论片尾的声音", request_key="ask", research_ref=ref,
    ), model=model)
    assert asked.status == "completed"
    page = await world.service.read_thread(thread_id)
    question = page["messages"][-1]
    assert CHOICE in question["question"].options
    return asked.turn_id, AgentRequest(
        content=CHOICE, request_key="choice", question_message_id=question["id"],
    )


async def _reject(world, thread_id, choice):
    model = ScriptedModel()
    with pytest.raises(ConflictError) as error:
        await world.service.accept(thread_id, choice, model=model)
    assert error.value.details["code"] == "DIRECTOR_QUESTION_STALE"
    assert error.value.details["request_accepted"] is False
    assert await world.service.replay(thread_id, choice) is None
    assert not model.calls
    assert len((await world.service.read_thread(thread_id))["messages"]) == 2


@pytest.mark.parametrize("change", ["revoked", "missing", "emptied"])
async def test_unproven_question_is_rejected_before_acceptance(agent_world, monkeypatch, change):
    world = agent_world
    grants = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    origin, choice = await _ask(world, thread.id, research=True)
    if change == "revoked":
        grants.allowed = False
    else:
        async with world.factory.begin() as session:
            turn = await session.get(DirectorTurn, origin)
            summary = dict(turn.response_summary)
            assert summary.pop("source_basis")["origins"]
            if change == "emptied":
                summary["source_basis"] = AgentSourceBasis().model_dump(mode="json")
            turn.response_summary = summary
    await _reject(world, thread.id, choice)
    if change == "revoked":
        # The same words typed independently have their own evidence identity.
        model = ScriptedModel(AgentModelResponse(text="好的。"))
        fresh = await submit(world, thread.id, AgentRequest(
            content=CHOICE, request_key="typed",
        ), model=model)
        assert fresh.status == "completed" and len(model.calls) == 1
        assert [m.content for m in model.calls[0]["messages"] if m.role == "user"] == [CHOICE]


@pytest.mark.parametrize("revoke", ["before_send", "in_flight", "after_completion"])
async def test_choice_carries_sources_without_history(agent_world, monkeypatch, revoke):
    world = agent_world
    grants = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    origin, choice = await _ask(world, thread.id, research=True)
    monkeypatch.setattr("app.director.context_assembler.history_scan_groups", lambda *_: 0)

    class Reply(ScriptedModel):
        resolution = {**ScriptedModel.resolution, "model_id": "choice-destination"}

        async def generate(self, **kwargs):
            if revoke == "in_flight":
                grants.allowed = False
            return await super().generate(**kwargs)

    model = Reply(AgentModelResponse(text="已选钟声。"))
    accepted = await accept_turn(world, thread.id, choice, model=model)
    assert grants.rechecked_models[-1] == "choice-destination"
    async with world.factory() as session:
        source = await session.get(DirectorTurn, origin)
        basis = source.response_summary["source_basis"]
        assert basis["origins"][0]["turn_id"] == str(origin)
        queued = await session.get(DirectorTurn, accepted.turn_id)
        snapshot = queued.intent_snapshot
        assert snapshot["history_selection"]["selected_turns"] == []
        assert snapshot["question_turn_id"] == str(origin)
        assert snapshot["question_source_basis"] == basis
        assert "research" not in snapshot and snapshot["purpose"] == "discussion"

    if revoke == "before_send":
        grants.allowed = False
    result = await execute(world, accepted, model=model)
    completed = revoke == "after_completion"
    assert result.status == ("completed" if completed else "stale")
    assert len(model.calls) == (0 if revoke == "before_send" else 1)
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == accepted.turn_id,
        )))
        assert len(calls) == len(model.calls)
        if calls:
            assert calls[0].status == "completed"
            assert calls[0].request_snapshot["source_basis"] == basis
            turn = await session.get(DirectorTurn, accepted.turn_id)
            assert turn.response_summary["source_basis"] == basis
            assert model.calls[0]["messages"][-1].content == CHOICE
            assert "ORIGINAL-ATTACHMENT-BODY" not in str(model.calls)
    page = await world.service.read_thread(thread.id)
    assert len(page["messages"]) == (4 if completed else 3)
    grants.allowed = False
    checks = list(grants.rechecked_models)
    assert await world.service.replay(thread.id, choice) == accepted
    assert await world.service.accept(thread.id, choice) == (accepted, False)
    assert grants.rechecked_models == checks


async def _preference(world, parent):
    quote = "全片偏好素雅画风"
    note = await submit(world, parent.id, AgentRequest(
        content=quote, request_key="preference",
    ), model=ScriptedModel(_memory_reply("已记住。", [
        _note("preference", "current_user", quote),
    ])))
    assert note.memory_status == "updated"
    return (await world.service.read_thread(parent.id))["memory"].items[0]


@pytest.mark.parametrize("dependency", ["ancestor", "skill"])
@pytest.mark.parametrize("when", ["before_accept", "before_send"])
async def test_choice_requires_live_dependencies(agent_world, monkeypatch, dependency, when):
    world = agent_world
    parent = await world.service.open_thread(AgentThreadCreate())
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    preference = await _preference(world, parent)
    if dependency == "skill":
        await world.service.update_personal_creative_skill(
            expected_version=0, source=DirectorPersonalSkillSave(
                expected_version=0, source_thread_id=parent.id, source_preference_id=preference.id,
            ),
        )
    _, choice = await _ask(world, child.id)
    monkeypatch.setattr("app.director.context_assembler.history_scan_groups", lambda *_: 0)
    model = ScriptedModel(AgentModelResponse(text="不应发送"))
    if when == "before_send":
        accepted = await accept_turn(world, child.id, choice, model=model)
    if dependency == "skill":
        removed = await world.service.update_personal_creative_skill(expected_version=1)
        assert removed.status == "removed"
    else:
        forget = "忘记之前的画风偏好"
        changed = await submit(world, parent.id, AgentRequest(
            content=forget, request_key="forget",
        ), model=ScriptedModel(_memory_reply("已忘记。", forget=[{
            "item_id": preference.id, "evidence": {"source": "current_user", "quote": forget},
        }])))
        assert changed.memory_status == "updated"
    if when == "before_accept":
        await _reject(world, child.id, choice)
    else:
        assert (await execute(world, accepted, model=model)).status == "stale"
        assert not model.calls


@pytest.mark.parametrize("baseline", [True, False], ids=["prior-policy", "candidate"])
async def test_local_preference_expiring_in_flight_fences_choice_answer(
    agent_world, monkeypatch, baseline,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    if baseline:
        monkeypatch.setattr("app.director.agent_memory.thread_stability_allowed", lambda *_: False)
    preference = await _preference(world, thread)
    async with world.factory() as session:
        origin = await session.get(DirectorMessage, preference.evidence_message_ids[0])
        turn = await session.get(DirectorTurn, origin.turn_id)
        answer_id = turn.output_snapshot["assistant_message_id"]
        answer = await session.get(DirectorMessage, type(origin.id)(answer_id))
        [entry] = answer.metadata_json["conversation_memory"]["entries"]
        assert entry["stability"] == ("scoped" if baseline else "thread")
    _, choice = await _ask(world, thread.id)

    class ChangeProject(ScriptedModel):
        async def generate(self, **kwargs):
            async with world.factory.begin() as session:
                project = await session.get(Project, world.service.project_id)
                project.version += 1
            return await super().generate(**kwargs)

    model = ChangeProject(AgentModelResponse(text="不应发布。"))
    result = await submit(world, thread.id, choice, model=model)
    assert len(model.calls) == 1
    assert result.status == "stale" and result.assistant_message_id is None


async def test_active_ancestor_on_another_shot_does_not_invalidate_choice(agent_world):
    world = agent_world
    parent = await world.service.open_thread(AgentThreadCreate())
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    async with world.factory.begin() as session:
        shot = await session.get(Shot, world.shot_id)
        sibling = Shot(project_id=shot.project_id, scene_id=shot.scene_id, shot_number=2,
                       visual_description="Another shot")
        session.add(sibling)
    preference = await _preference(world, parent)
    _, choice = await _ask(world, child.id)
    quote = "本镜只听风声"
    other = ScriptedModel(_memory_reply("已记住。", [_note("constraint", "current_user", quote)]))
    pending = await accept_turn(world, parent.id, AgentRequest(
        content=quote, request_key="other-shot",
        ui_context={"selected_refs": [{"kind": "shot", "id": sibling.id}]},
    ), model=other)
    model = ScriptedModel(AgentModelResponse(text="好的。"))
    accepted = await accept_turn(world, child.id, choice, model=model)
    assert (await execute(world, pending, model=other)).memory_status == "updated"
    assert (await execute(world, accepted, model=model)).status == "completed"
    assert len(model.calls) == 1
    messages = model.calls[0]["messages"]
    assert any(preference.quotes[0] in m.content for m in messages)
    assert all(quote not in m.content for m in messages)
