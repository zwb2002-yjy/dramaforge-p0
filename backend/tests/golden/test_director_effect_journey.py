"""Twenty consent-preserving Director turns with a deterministic text upstream."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from statistics import median
from uuid import UUID

import pytest
from app.access.models import Project
from app.assets.models import Scene, Shot
from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director import agent_memory, context_assembler, text_admission
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.effect_metrics import (
    ToolCallFacts,
    TurnFacts,
    latency_not_regressed,
    memory_survives_unrelated,
    no_zero_tool_completion,
    object_map,
    proposal_targets_were_read,
    schema_share_bounded,
    tool_choice_hit,
    typed_halt,
    utilization_in_band,
)
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import func, select
from tests.unit.test_director_agent_service import (
    AgentWorld,
    ScriptedModel,
    _memory_reply,
    _note,
    _visible_memory,
    accept_turn,
    submit,
)

# The service fixture supplies a complete project with a separate workspace peer.
from tests.unit.test_director_agent_service import agent_world as agent_world

BRIEFS = {
    "animation_promo": "宣传片：从水巷石板路跟拍，夜巡人点亮灯廊，最后给出展览日期。",
    "single_comic": "单集漫剧：少女找回爷爷的旧灯，怕被责怪却主动承认，邻居帮她补好纸面。",
    "serial_comic": "连续漫剧：首集沿水寻灯，第二集灯匠借排练复原十二道灯影的来历。",
}
PREFERENCE = "我偏好冷色和留白。"
LONG_BRIEF = "\n".join(
    f"排练札记{number:02d}。{note}"
    for number in range(1, 130)
    for note in (
        "石桥两边先留出安静的空镜。人物把手中的竹灯提到同一高度，再向远处走。",
        "只给远景的人声，等木门合上再移镜。镜头随后回到能看清灯穗的高度。",
        "临水处留足停顿，等水影和人影分开。关掉现场音乐，让脚步把画面收住。",
    )
)


class GoldenUpstream:
    def __init__(self, shot_id: UUID) -> None:
        self.shot_id = shot_id
        self.turn = 0
        self.inputs: list[list[AgentMessage]] = []

    async def reply(
        self, messages: list[AgentMessage], tools: list[dict[str, object]],
        on_answer_delta: Callable[[str], Awaitable[None]] | None,
    ) -> AgentModelResponse:
        start = max(index for index, message in enumerate(messages) if message.role == "user")
        seen = [message for message in messages[start + 1:] if message.role == "tool"]
        self.inputs.append(messages)
        if not seen:
            response = AgentModelResponse(tool_calls=[
                AgentToolCall(call_id="inspect", name="shot_get",
                              arguments={"shot_id": str(self.shot_id)}),
            ])
        elif seen[-1].tool_call_id == "proposal":
            proposal = json.loads(seen[-1].content)
            assert proposal["ok"] and proposal["data"]["requires_apply"]
            response = AgentModelResponse(text="已准备待采用的镜头提案。")
        else:
            evidence = json.loads(seen[-1].content)
            assert evidence["ok"] is True and evidence["data"]["id"] == str(self.shot_id)
            answer = "已核对分镜：" + evidence["data"]["visual_description"]
            if self.turn == 12:
                response = _memory_reply(answer, [_note("preference", "current_user", PREFERENCE)])
            elif self.turn == 18:
                response = AgentModelResponse(
                    tool_calls=[AgentToolCall(
                        call_id="proposal", name="shot_prompt_propose",
                        arguments={"shot_id": str(self.shot_id),
                                   "expected_version": evidence["data"]["version"],
                                   "image_prompt": "从低处拍桥下水面，保留灯影。",
                                   "rationale": "沿用分镜中的石桥。"},
                    )],
                )
            elif self.turn == 20:
                response = AgentModelResponse(text=answer, stop_reason="length")
            else:
                response = AgentModelResponse(text=answer)
        if response.text and response.stop_reason != "length" and on_answer_delta:
            await on_answer_delta("已核对")
        wire = json.dumps({
            "messages": [message.model_dump(mode="json") for message in messages],
            "tools": tools,
        }, ensure_ascii=False, separators=(",", ":")).encode()
        return response.model_copy(update={"usage": {
            "prompt_tokens": (len(wire) + 2) // 3,
            "completion_tokens": (len(response.text.encode()) + 2) // 3 if response.text else 0,
        }})


class GoldenStream:
    def __getattr__(self, _name: str):
        async def noop(*_args, **_kwargs) -> None:
            pass
        return noop


@pytest.mark.parametrize("baseline", [True, False], ids=["prior-policy", "candidate"])
async def test_twenty_turn_golden_journey(agent_world: AgentWorld, monkeypatch, baseline) -> None:
    world = agent_world
    upstream = GoldenUpstream(world.shot_id)
    if baseline:
        monkeypatch.setattr(context_assembler, "history_scan_groups", lambda *_: 4)
        monkeypatch.setattr(agent_memory, "memory_entry_versions", lambda versions, **_: versions)
        monkeypatch.setattr(agent_memory, "thread_stability_allowed", lambda *_: False)
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        assert shot is not None
        scene = await session.get(Scene, shot.scene_id)
        assert scene is not None
        allowed = {
            f"project:{world.service.project_id}", f"shot:{world.shot_id}",
            f"scene:{scene.id}", f"episode:{scene.episode_id}",
        }
    budget = {"context_window_tokens": 32000, "reserved_output_tokens": 1500}
    model = text_admission.ResolvedAgentTextModel(
        model_id="fixture/golden",
        resolution={"model_id": "fixture/golden", "text_context_budget": budget},
        text_model=None,
        native_options={},
    )

    async def resolve(_session, *, project):
        return model

    async def generate(self, *, messages, tools, on_answer_delta=None, **_):
        return await upstream.reply(messages, tools, on_answer_delta)

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", generate)
    thread = await world.service.open_thread(AgentThreadCreate())
    collected: list[TurnFacts] = []
    accepted_ordinal = 0
    history_visible = False
    memory_retained = False
    for work_type, count in zip(BRIEFS, (7, 6, 7), strict=True):
        async with world.factory.begin() as session:
            project = await session.get(Project, world.service.project_id)
            assert project is not None
            project.work_type = work_type
            if work_type != "animation_promo":
                project.planned_episode_count = 1 if work_type == "single_comic" else 2
        for _ in range(count):
            accepted_ordinal += 1
            upstream.turn = accepted_ordinal
            content = f"第{accepted_ordinal}轮。{BRIEFS[work_type]} 请核对当前镜头。"
            if accepted_ordinal == 12:
                content += PREFERENCE
            if accepted_ordinal == 17:
                content += LONG_BRIEF[:14500]
            if accepted_ordinal == 13:
                # Change the unrelated shot in the same scene that the preference turn read.
                async with world.factory.begin() as session:
                    shot = await session.get(Shot, world.shot_id)
                    assert shot is not None
                    shot.version += 1
            accepted = await accept_turn(world, thread.id, AgentRequest(
                content=content, request_key=f"golden-{accepted_ordinal}",
                limits={"context_bytes": 128000},
            ), model=model)
            seen_before = len(upstream.inputs)
            result = await world.service.execute_queued(
                accepted.turn_id, model=model, stream=GoldenStream(), checkpointer=MemorySaver(),
            )
            assert result.status == ("failed" if accepted_ordinal == 20 else "completed"), result
            async with world.factory() as session:
                turn = await session.get(DirectorTurn, result.turn_id)
                assert turn is not None
                rows = list(await session.scalars(select(DirectorToolCall).where(
                    DirectorToolCall.turn_id == turn.id,
                )))
            calls = tuple(ToolCallFacts(
                row.tool_name,
                str(object_map(row.result.get("provenance")).get("risk")),
                row.result.get("ok") is True,
                row.result.get("latency_ms"),
                len(json.dumps(row.result, ensure_ascii=False).encode()),
                row.result.get("observed_versions", {}),
            ) for row in rows)
            assert all(set(call.observed_versions) <= allowed for call in calls)
            facts = TurnFacts(
                turn.status, turn.turn_kind, turn.token_usage,
                object_map(turn.response_summary.get("context")),
                object_map(turn.intent_snapshot.get("history_selection")),
                object_map(turn.response_summary.get("memory_update")), calls,
                frozenset({f"shot:{world.shot_id}"}) if result.proposal_ids else frozenset(),
                result.stop_reason, requires_tools=True,
            )
            assert f"shot:{world.shot_id}" in facts.read_entities
            assert no_zero_tool_completion(facts).passed is not False
            assert tool_choice_hit(facts, frozenset({"shot_get"})).passed
            if accepted_ordinal == 6:
                history_visible = any(
                    message.role == "user" and message.content.startswith("第1轮。")
                    for message in upstream.inputs[seen_before]
                )
                assert history_visible is not baseline
            if accepted_ordinal == 12:
                async with world.factory() as session:
                    message = await session.get(DirectorMessage, result.assistant_message_id)
                    [entry] = message.metadata_json["conversation_memory"]["entries"]
                    assert entry["stability"] == ("scoped" if baseline else "thread")
                    assert (f"shot:{world.shot_id}" in entry["observed_versions"]) is baseline
            if accepted_ordinal == 13:
                prior = object_map(facts.memory.get("previous"))
                assert prior["invalidated_items"] == int(baseline)
                memory_retained = memory_survives_unrelated(facts, unrelated_change=True).passed
                assert memory_retained is not baseline
            if accepted_ordinal == 17 and not baseline:
                assert utilization_in_band(facts).passed
                assert schema_share_bounded(facts).passed
            if accepted_ordinal == 18:
                assert len(result.proposal_ids) == 1
                assert proposal_targets_were_read(facts).passed
            if accepted_ordinal == 20:
                assert typed_halt(facts, expected_limit=True).passed
            assert all(
                context["prompt_tokens"] + context["completion_tokens"]
                <= budget["context_window_tokens"]
                for context in facts.context["passes"]
                if isinstance(context["prompt_tokens"], int)
            )
            collected.append(facts)

    assert len(collected) == 20
    async with world.factory() as session:
        for unit in (ProviderOperation, NodeRun):
            assert await session.scalar(select(func.count()).select_from(unit)) == 0
    utilization = [value for facts in collected
                   if (value := utilization_in_band(facts).evidence["utilization"]) is not None]
    print(json.dumps({
        "policy": "prior" if baseline else "candidate",
        "turns": len(collected),
        "first_turn_visible_at_six": history_visible,
        "memory_retained_at_thirteen": memory_retained,
        "memory_invalidated": sum(
            int(object_map(facts.memory.get("previous")).get("invalidated_items") or 0)
            for facts in collected
        ),
        "versioned_reads": sum(bool(call.observed_versions) for facts in collected
                               for call in facts.calls if call.risk == "READ" and call.ok),
        "read_calls": sum(call.risk == "READ" and call.ok for facts in collected
                          for call in facts.calls),
        "zero_tool_completions": sum(no_zero_tool_completion(facts).passed is False
                                     for facts in collected),
        "proposal_turns": sum(bool(facts.proposal_targets) for facts in collected),
        "long_turn_context": dict(collected[16].context),
        "utilization_median": median(utilization),
        "utilization_in_band": sum(0.45 <= value <= 0.85 for value in utilization),
        "ttfb_ms": [facts.context.get("ttfb_ms") for facts in collected],
        **latency_not_regressed((call for facts in collected for call in facts.calls), {}).evidence,
    }))

async def test_twenty_turn_scope_veto_and_exception_survive_compaction(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        scene = await session.get(Scene, shot.scene_id)
    focus = {"episode_id": scene.episode_id, "selected_refs": [
        {"kind": "scene", "id": scene.id}, {"kind": "shot", "id": shot.id},
    ]}
    required = {
        2: ("constraint", "全片不要苦情结尾", "project", world.service.project_id),
        6: ("constraint", "本场只听脚步声", "scene", scene.id),
        8: ("rejection", "本场不要旁白，因为会盖住脚步声", "scene", scene.id),
        12: ("constraint", "仅此镜破例加一声钟响", "shot", shot.id),
    }
    ids, messages = {}, {}
    final_input = {}
    compressed = False

    class Recap(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            memory = _visible_memory(self)
            final_input.update(memory)
            return AgentModelResponse(text="；".join(i["quotes"][0] for i in memory["items"]))

    for number in range(1, 21):
        content = f"第{number}轮，讨论灯会镜头。"
        model = ScriptedModel(AgentModelResponse(text="继续讨论。"))
        if number in required:
            kind, quote, _, _ = required[number]
            content = quote
            relation = {"exception_to": ids[6]} if number == 12 else {}
            model = ScriptedModel(_memory_reply("已记录", [
                _note(kind, "current_user", quote, **relation),
            ]))
        if number == 17:
            content += LONG_BRIEF[:14500]
        if number == 20:
            model = Recap()
        result = await submit(world, thread.id, AgentRequest(
            content=content, request_key=f"scope-journey-{number}", ui_context=focus,
            limits={"context_bytes": 112000 if number == 17 else 62000},
        ), model=model)
        assert result.status == "completed" and len(model.calls) == 1, result
        if number >= 17:
            compressed |= any(
                '"history_compaction"' in message.content
                for message in model.calls[0]["messages"] if message.role == "system"
            )
        if number in required:
            assert result.memory_status == "updated"
            page = await world.service.read_thread(thread.id)
            entry = page["memory"].items[-1]
            ids[number] = entry.id
            messages[number] = page["messages"][-2]["id"]
            assert entry.evidence_message_ids == [messages[number]]
    assert compressed
    assert [(row["kind"], row["quotes"][0], row["scope_type"], UUID(row["scope_entity_id"]))
            for row in final_input["items"]] == list(required.values())
    assert final_input["items"][-1]["exception_to"] == ids[6]
    async with world.factory() as session:
        answer = await session.get(DirectorMessage, result.assistant_message_id)
        assert answer.content == "；".join(value[1] for value in required.values())
        for entity in (NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0
