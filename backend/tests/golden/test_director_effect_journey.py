"""Twenty consent-preserving Director turns with a deterministic text upstream."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from statistics import median
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director import agent_memory, context_assembler, text_admission
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.director_telemetry import HALTS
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
from app.director.invocations import InvocationService
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposalItem
from app.director.research_discussion import ResearchDiscussionRef
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import func, select
from tests.fixtures.director_master_runs import seed_confirmed_film_plan
from tests.unit.test_director_agent_service import (
    AgentWorld,
    ScriptedModel,
    _memory_reply,
    _note,
    _selected_research_fixture,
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


def _read_facts(rows: list[DirectorToolCall]) -> tuple[ToolCallFacts, ...]:
    return tuple(ToolCallFacts(
        row.tool_name,
        str(object_map(row.result.get("provenance")).get("risk")),
        row.result.get("ok") is True,
        row.result.get("latency_ms"),
        len(json.dumps(row.result, ensure_ascii=False).encode()),
        row.result.get("observed_versions", {}),
        tuple(f"shot:{shot}" for shot in row.result["data"]["target_shot_ids"])
        if row.tool_name == "shot_prompt_propose" and row.result.get("ok") else (),
    ) for row in rows)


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
                        arguments={"shots": [{
                            "shot_id": str(self.shot_id),
                            "expected_version": evidence["data"]["version"],
                            "image_prompt": "从低处拍桥下水面，保留灯影。",
                            "rationale": "沿用分镜中的石桥。",
                        }]},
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
    preference_id = None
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
            assert result.status == ("failed" if accepted_ordinal == 20 else "completed"), (
                accepted_ordinal, result.stop_reason, result.model_calls, result.tool_calls,
            )
            async with world.factory() as session:
                turn = await session.get(DirectorTurn, result.turn_id)
                assert turn is not None
                rows = list(await session.scalars(select(DirectorToolCall).where(
                    DirectorToolCall.turn_id == turn.id,
                ).order_by(DirectorToolCall.step)))
            calls = _read_facts(rows)
            assert all(set(call.observed_versions) <= allowed for call in calls)
            facts = TurnFacts(
                turn.status, turn.turn_kind, turn.token_usage,
                object_map(await InvocationService(session).context_evidence(turn)),
                object_map(turn.intent_snapshot.get("history_selection")),
                object_map(turn.response_summary.get("memory_update")), calls,
                result.stop_reason, requires_tools=True,
            )
            assert f"shot:{world.shot_id}" in facts.read_entities
            assert no_zero_tool_completion(facts).passed is (
                None if accepted_ordinal == 20 else True
            )
            expected_tools = {"shot_get"}
            if accepted_ordinal == 18:
                expected_tools.add("shot_prompt_propose")
            assert tool_choice_hit(facts, expected_tools).passed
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
                    preference_id = entry["id"]
                    assert entry["stability"] == ("scoped" if baseline else "thread")
                    assert (f"shot:{world.shot_id}" in entry["observed_versions"]) is baseline
            if accepted_ordinal == 13:
                prior = object_map(facts.memory.get("previous"))
                assert prior["invalidated_items"] == int(baseline)
                assert preference_id is not None
                memory_retained = memory_survives_unrelated(
                    facts, expected_ids=frozenset({preference_id}),
                ).passed
                assert memory_retained is not baseline
            if accepted_ordinal == 17 and not baseline:
                assert utilization_in_band(facts).passed
                assert schema_share_bounded(facts).passed
                # A larger prompt is useful only if the model actually sees the decision.
                assert any(
                    item["id"] == preference_id and item["quotes"] == [PREFERENCE]
                    for message in upstream.inputs[seen_before] if message.role == "system"
                    and message.content.startswith("{")
                    for item in json.loads(message.content).get("conversation_memory", {})
                    .get("items", [])
                )
            if accepted_ordinal == 18:
                assert len(result.proposal_ids) == 1
                assert proposal_targets_were_read(facts).passed
                async with world.factory() as session:
                    [item] = await session.scalars(select(DirectorProposalItem).where(
                        DirectorProposalItem.proposal_id == result.proposal_ids[0],
                    ))
                    shot = await session.get(Shot, world.shot_id)
                    assert shot and shot.image_prompt == ""
                    assert item.status == "pending" and item.expected_target_version == shot.version
                    assert item.payload["shot_id"] == str(shot.id)
                    assert item.payload["image_prompt"] == "从低处拍桥下水面，保留灯影。"
            else:
                assert not result.proposal_ids
            if accepted_ordinal == 20:
                assert typed_halt(facts, expected_reason="model_output_truncated").passed
                assert result.halt_receipt and result.halt_receipt.reason == result.stop_reason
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
        "proposal_turns": sum(any(call.proposal_targets for call in facts.calls)
                              for facts in collected),
        "long_turn_context": dict(collected[16].context),
        "utilization_median": median(utilization),
        "utilization_in_band": sum(0.45 <= value <= 0.85 for value in utilization),
        "ttfb_ms": [facts.context.get("ttfb_ms") for facts in collected],
        **latency_not_regressed((call for facts in collected for call in facts.calls), {}).evidence,
    }))

async def test_thirty_turn_scope_veto_and_exception_survive_compaction(agent_world, monkeypatch):
    world = agent_world
    permissions = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory.begin() as session:
        shot = await session.get(Shot, world.shot_id)
        assert shot is not None
        scene = await session.get(Scene, shot.scene_id)
        assert scene is not None
        other_episode = Episode(project_id=world.service.project_id, episode_number=2)
        session.add(other_episode)
        await session.flush()
        away = {"episode_id": other_episode.id}
    focus = {"episode_id": scene.episode_id, "selected_refs": [
        {"kind": "scene", "id": scene.id}, {"kind": "shot", "id": shot.id},
    ]}
    required = {
        2: ("constraint", "全片不要苦情结尾", "project", world.service.project_id),
        6: ("constraint", "本场只听脚步声", "scene", scene.id),
        8: ("rejection", "本场不要旁白，因为会盖住脚步声", "scene", scene.id),
        12: ("constraint", "仅此镜破例加一声钟响", "shot", shot.id),
    }
    ids = {}
    compressed = False
    protected_reply = "合成研究记载：翠色山门只在雨后显现。"
    original_run_id = original_plan_id = original_decision_id = None

    class Recap(ScriptedModel):
        def __init__(self, search: str | None = None):
            super().__init__()
            self.search = search

        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if self.search and len(self.calls) == 1:
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="recall-withdrawn", name="history_search",
                    arguments={"query": self.search},
                )])
            memory = _visible_memory(self)
            return AgentModelResponse(text="；".join(i["quotes"][0] for i in memory["items"]))

    def decisions_for(model, indices):
        notes = _visible_memory(model)["items"]
        expected = {ids[index] for index in indices}
        observed = {note["id"] for note in notes}
        compared = {
            "expected": len(expected), "observed": len(observed),
            "hits": len(expected & observed),
            "missed": len(expected - observed),
            "unexpected": len(observed - expected),
        }
        assert compared["missed"] == 0 and compared["unexpected"] == 0, compared
        assert [(item["kind"], item["quotes"][0], item["scope_type"], UUID(item["scope_entity_id"]))
                for item in notes] == [required[index] for index in indices]
        return compared

    for number in range(1, 31):
        content = f"第{number}轮，讨论灯会镜头。"
        model = ScriptedModel(AgentModelResponse(text="继续讨论。"))
        research_ref = None
        if number == 1:
            content = "制作预告片，讨论灯会镜头。"
        if number in required:
            kind, quote, _, _ = required[number]
            content = quote
            relation = {"exception_to": ids[6]} if number == 12 else {}
            model = ScriptedModel(_memory_reply("已记录", [
                _note(kind, "current_user", quote, **relation),
            ]))
        if number == 17:
            content += LONG_BRIEF[:14500]
        if number == 18:
            research_ref = ResearchDiscussionRef(
                result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
            )
            model = ScriptedModel(AgentModelResponse(text=protected_reply))
        if number == 30:
            model = Recap()
        result = await submit(world, thread.id, AgentRequest(
            content=content, request_key=f"scope-journey-{number}", ui_context=focus,
            intent="create_goal" if number == 1 else "conversation",
            research_ref=research_ref, limits={"context_bytes": 112000 if number == 17 else 62000},
        ), model=model)
        assert result.status == "completed" and len(model.calls) == 1, result
        if number == 1:
            # A fixture for the original accepted approval; no production worker is involved.
            original_run_id = result.master_run_id
            assert original_run_id is not None
            async with world.factory.begin() as session:
                project = await session.get(Project, world.service.project_id)
                actor = await session.get(User, world.service.actor_id)
                run = await session.get(DirectorMasterRun, original_run_id)
                assert project is not None and actor is not None and run is not None
                plan, _, approval = await seed_confirmed_film_plan(
                    session, project=project, user=actor, thread=thread, run=run, title="旧预告片",
                )
                original_plan_id, original_decision_id = plan.id, approval.id
        if number >= 17:
            compressed |= any(
                '"history_compaction"' in message.content
                for message in model.calls[0]["messages"] if message.role == "system"
            )
        if number == 19:
            # Prove the source-backed answer was usable before withdrawal.
            assert any(protected_reply in message.content for message in model.calls[0]["messages"])
        if number in required:
            assert result.memory_status == "updated"
            page = await world.service.read_thread(thread.id)
            entry = page["memory"].items[-1]
            ids[number] = entry.id
            assert entry.evidence_message_ids == [page["messages"][-2]["id"]]
    assert compressed
    focused = decisions_for(model, tuple(required))
    assert _visible_memory(model)["items"][-1]["exception_to"] == ids[6]

    permissions.allowed = False
    recap = Recap(search="翠色山门")
    switched = await submit(world, thread.id, AgentRequest(
        content="不做预告片了，改为正片。先讨论第二集，暂不制作。",
        intent="create_goal", ui_context=away, request_key="scope-journey-switch",
        limits={"context_bytes": 62000},
    ), model=recap)
    assert switched.status == "completed" and len(recap.calls) == 2, switched
    assert switched.master_run_id is not None and switched.master_run_id != original_run_id
    assert not switched.proposal_ids and switched.plan_id is None
    system_facts = [
        json.loads(item.content) for item in recap.calls[0]["messages"]
        if item.role == "system" and item.content.startswith("{")
    ]
    assert any("history_compaction" in item for item in system_facts)
    visible_goals = [
        goal for item in system_facts
        for goal in (
            item.get("recorded_facts", {}).get("goal_state"),
            item.get("history_compaction", {}).get("directory", {}).get("goal"),
        ) if goal is not None
    ]
    assert visible_goals and all(
        goal["master_run_id"] == str(switched.master_run_id) and goal.get("plan_id") is None
        for goal in visible_goals
    )
    away_score = decisions_for(recap, (2,))
    outside = [required[index][1] for index in (6, 8, 12)]
    for call in recap.calls:
        assert all(
            protected_reply not in message.content
            and all(quote not in message.content for quote in outside)
            for message in call["messages"]
        )
    [recall] = [
        json.loads(message.content) for message in recap.calls[1]["messages"]
        if message.role == "tool" and message.tool_call_id == "recall-withdrawn"
    ]
    assert recall["ok"] and recall["data"]["hits"] == []

    async with world.factory() as session:
        answer = await session.get(DirectorMessage, result.assistant_message_id)
        assert answer is not None and answer.content == "；".join(
            value[1] for value in required.values()
        )
        new_turn = await session.get(DirectorTurn, switched.turn_id)
        assert new_turn is not None and new_turn.plan_revision is None
        assert new_turn.intent_snapshot["master_run_basis"] == {
            "run_id": str(switched.master_run_id), "control_epoch": 0, "plan_id": None,
        }
        assert new_turn.intent_snapshot["pending_film_basis"]["pending_plan"] is None
        assert "film_revision_bases" not in new_turn.intent_snapshot
        old_approval = await session.get(DirectorProposalItem, original_decision_id)
        old_run = await session.get(DirectorMasterRun, original_run_id)
        new_run = await session.get(DirectorMasterRun, switched.master_run_id)
        assert new_run is not None and new_run.status == "planning"
        new_goal_has_active_plan = new_run.current_plan_id is not None
        assert not new_goal_has_active_plan
        assert old_run is not None and old_run.current_plan_id == original_plan_id
        assert old_approval is not None and old_approval.status == "accepted"
        assert await session.scalar(select(func.count(DirectorMasterRunPlan.id))) == 1
        for entity in (DirectorBusinessFlowInstance, NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0

    print(json.dumps({
        "fixture": "ordinary_director_after_compaction",
        "selected_decisions": {"original_episode": focused, "other_episode": away_score},
        "withdrawn_history_hits": len(recall["data"]["hits"]),
        "new_goal_has_active_plan": new_goal_has_active_plan,
    }))


async def test_director_reports_repeated_reads_from_committed_receipts(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    class RepeatingRead(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            return AgentModelResponse(tool_calls=[AgentToolCall(
                call_id=f"repeat-{len(self.calls)}", name="shot_get",
                arguments={"shot_id": str(world.shot_id)},
            )])

    def repeated_halts():
        return sum(
            sample.value for metric in HALTS.collect() for sample in metric.samples
            if sample.name == "dramaforge_director_halts_total"
            and sample.labels.get("reason") == "repeated_tool_call"
        )

    model = RepeatingRead()
    before = repeated_halts()
    result = await submit(world, thread.id, AgentRequest(
        content="只核对这个镜头，不修改也不生成", request_key="scope-journey-duplicates",
    ), model=model)
    assert result.status == "failed" and result.stop_reason == "repeated_tool_call"
    assert result.halt_receipt is not None and result.halt_receipt.tool_step == 5
    assert repeated_halts() - before == 1

    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None
        rows = list(await session.scalars(
            select(DirectorToolCall).where(DirectorToolCall.turn_id == turn.id)
        ))
        assert len(rows) == len(model.calls) == 5
        assert {row.status for row in rows} == {"completed"}
        assert {row.tool_name for row in rows} == {"shot_get"}
        assert {row.result["observed_versions"][f"shot:{world.shot_id}"] for row in rows} == {1}
        assert all(row.result["ok"] for row in rows)
        for entity in (DirectorBusinessFlowInstance, NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0

    facts = TurnFacts(
        turn.status, turn.turn_kind, turn.token_usage,
        object_map(turn.response_summary.get("context")),
        object_map(turn.intent_snapshot.get("history_selection")),
        object_map(turn.response_summary.get("memory_update")), _read_facts(rows),
        result.stop_reason, requires_tools=True,
    )
    hit = tool_choice_hit(facts, frozenset({"shot_get"}))
    distinct_reads = len({(row.tool_name, row.args_hash) for row in rows})
    assert hit.evidence["hit_rate"] == 1 and hit.evidence["extra"] == 4
    assert hit.passed is False and distinct_reads == 1
    assert typed_halt(facts, expected_reason="repeated_tool_call").passed
    print(json.dumps({
        "fixture": "ordinary_director_repeated_read",
        "tool_choice": hit.evidence,
        "versioned_read_receipts": len(rows),
        "repeated_read_receipts": len(rows) - distinct_reads,
        "halt_reason": result.stop_reason,
        "halt_counter_increment": repeated_halts() - before,
    }))
