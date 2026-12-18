"""Exercise the real LangGraph loop with deterministic, non-network model/tool ports."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest
from app.contracts.agent import (
    AgentMessage,
    AgentModelResponse,
    AgentToolCall,
    DirectorQuestion,
    parse_director_reply,
    stored_question,
)
from app.director.agent_harness import AgentHalt, AgentLimits, DirectorAgentHarness
from langgraph.checkpoint.memory import MemorySaver


def _call(name: str, call_id: str, **arguments: Any) -> AgentToolCall:
    return AgentToolCall(name=name, call_id=call_id, arguments=arguments)


def _paired(messages: list[dict[str, Any]]) -> None:
    pending: set[str] = set()
    for raw in messages:
        message = AgentMessage.model_validate(raw)
        if message.role == "tool":
            assert message.tool_call_id in pending, "tool result must match a pending call"
            pending.remove(message.tool_call_id)
        else:
            assert not pending, "all tool calls must receive results before another message"
            pending.update(call.call_id for call in message.tool_calls)
    assert not pending, "terminal transcripts must account for unexecuted tool calls"


class FakeModel:
    def __init__(self, responses: list[AgentModelResponse]) -> None:
        self.responses = responses
        self.inputs: list[list[AgentMessage]] = []

    async def __call__(self, messages: list[AgentMessage], step: int) -> AgentModelResponse:
        assert step == len(self.inputs) + 1
        _paired([message.model_dump(mode="json") for message in messages])
        self.inputs.append([message.model_copy(deep=True) for message in messages])
        assert step <= len(self.responses), "unexpected extra model submission"
        return self.responses[step - 1]


class FakeTools:
    def __init__(self, *, changing_versions: bool = False, payload: str = "") -> None:
        self.calls: list[AgentToolCall] = []
        self.changing_versions = changing_versions
        self.payload = payload

    async def __call__(self, call: AgentToolCall, step: int) -> dict[str, Any]:
        assert step == len(self.calls) + 1
        self.calls.append(call.model_copy(deep=True))
        return {
            "call_id": call.call_id,
            "ok": True,
            "data": {"text": self.payload},
            "observed_versions": {"project:p": step if self.changing_versions else 1},
        }


async def _allow() -> None:
    return None


async def test_independent_reads_overlap_and_messages_keep_requested_order() -> None:
    ready = asyncio.Barrier(3)
    release = [asyncio.Event() for _ in range(2)]
    completion_order: list[str] = []
    progress = []

    class Stream:
        async def thinking(self, step):
            pass

        async def tool_call(self, step, name):
            progress.append(step)

        async def tool_result(self, step, name, *, ok):
            assert ok
            progress.append(-step)

    calls = [
        _call("project_get", "read-project"),
        _call("assets_list", "read-default-assets"),
        _call("assets_list", "read-more-assets", offset=20),
        _call("scenes_list", "next-batch"),
    ]
    model = FakeModel([
        AgentModelResponse(tool_calls=calls),
        AgentModelResponse(text="已读取"),
    ])

    async def tool(call: AgentToolCall, step: int) -> dict[str, Any]:
        if step <= 3:
            assert progress == [1, 2, 3]
            await ready.wait()
            if step < 3:
                await release[step - 1].wait()
            if step > 1:
                release[step - 2].set()
        else:
            assert completion_order == [
                "read-more-assets", "read-default-assets", "read-project",
            ]
        completion_order.append(call.call_id)
        return {"call_id": call.call_id, "ok": True, "data": {}}

    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
        parallel_reads=frozenset(call.name for call in calls), stream=Stream(),
    )
    async with asyncio.timeout(3):
        state = await harness.run(messages=_inputs(), checkpoint_key="parallel-read-order")
    assert state["stop_reason"] == "completed"
    assert progress == [1, 2, 3, -1, -2, -3, 4, -4]
    assert [m.tool_call_id for m in model.inputs[1] if m.role == "tool"] == [
        call.call_id for call in calls
    ]


@pytest.mark.parametrize(("name", "earlier", "last", "tail"), [
    ("assets_list", {"offset": 2, "limit": 1}, "shot_prompt_propose", {}),
    ("assets_list", {"offset": 2, "limit": 1}, "history_search", {}),
    ("assets_list", {"offset": 2, "limit": 1}, "assets_list", {"limit": 1, "offset": 2}),
    ("assets_list", {}, "assets_list", {"limit": 20, "offset": 0}),
    ("assets_list", {"limit": 20, "offset": 0}, "assets_list", {}),
    ("asset_get", {"asset_id": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"},
     "asset_get", {"asset_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}),
    ("assets_list", {}, "assets_list", {"offset": -1}),
])
async def test_ineligible_message_keeps_even_leading_reads_serial(name, earlier, last, tail):
    calls = [
        _call("project_get", "first"), _call(name, "second", **earlier),
        _call("scenes_list", "third"), _call(last, "fourth", **tail),
    ]
    model = FakeModel([AgentModelResponse(tool_calls=calls), AgentModelResponse(text="done")])
    events = []

    async def tool(call, step):
        events.append(step)
        await asyncio.sleep(0)
        events.append(-step)
        return {"call_id": call.call_id, "ok": True, "data": {}}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
        parallel_reads=frozenset(call.name for call in calls),
    ).run(messages=_inputs(), checkpoint_key="mixed-batch")
    assert state["stop_reason"] == "completed"
    assert events == [1, -1, 2, -2, 3, -3, 4, -4]


@pytest.mark.parametrize(("failure", "reason"), [
    ("ToolPermissionDenied", "permission_denied"), ("ContextStale", "context_stale"),
    ("guard", "cancelled"), ("halt", "context_stale"), ("deadline", "deadline_exceeded"),
])
async def test_parallel_halt_withholds_batch_and_accounts_for_tail(failure, reason):
    calls = [
        _call("project_get", "r0"), _call("scenes_list", "r1"), _call("assets_list", "r2"),
        _call("shot_get", "r3", shot_id=str(UUID(int=1))),
    ]
    model = FakeModel([AgentModelResponse(tool_calls=calls)])
    started = set()
    clock = 0

    async def guard():
        if failure == "guard" and started:
            raise AgentHalt("cancelled")

    async def tool(call, step):
        nonlocal clock
        started.add(step)
        if step == 2:
            if failure == "halt":
                raise AgentHalt("context_stale")
            if failure == "deadline":
                clock = 2
            elif failure != "guard":
                return {"ok": False, "error": {"code": failure}}
        return {"ok": True, "data": {"text": "withheld-content"}}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(deadline_seconds=1), model=model,
        tool=tool, guard=guard, parallel_reads=frozenset(call.name for call in calls),
        clock=lambda: clock,
    ).run(messages=_inputs(), checkpoint_key="halted-batch")
    assert state["stop_reason"] == reason and len(model.inputs) == 1
    assert started == {1, 2, 3} and state["tool_calls"] == 3
    assert "withheld-content" not in json.dumps(state["messages"])
    _paired(state["messages"])
    receipts = [row for row in state["messages"] if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in receipts] == [call.call_id for call in calls]
    assert [json.loads(row["content"])["execution_status"] for row in receipts] == [
        "not_completed", "not_completed", "not_completed", "not_executed",
    ]
    assert state["halt_receipt"]["not_executed"] == 1
    assert state["halt_receipt"]["not_completed"] == 3


async def test_worker_cancellation_drains_parallel_reads_without_starting_tail():
    calls = [
        _call("project_get", "r0"), _call("scenes_list", "r1"), _call("assets_list", "r2"),
        _call("shot_get", "r3", shot_id=str(UUID(int=1))),
    ]
    model = FakeModel([AgentModelResponse(tool_calls=calls)])
    ready = asyncio.Event()
    started, closed = set(), set()

    async def tool(call, step):
        started.add(step)
        if len(started) == 3:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.add(step)

    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
        parallel_reads=frozenset(call.name for call in calls),
    )
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        worker = group.create_task(harness.run(messages=_inputs(), checkpoint_key="cancel"))
        await ready.wait()
        worker.cancel()
    assert worker.cancelled() and started == closed == {1, 2, 3}
    assert len(model.inputs) == 1


def _inputs(content: str = "读取当前项目后回答。") -> list[AgentMessage]:
    return [
        AgentMessage(role="system", content="Tools are read-only; retain user gates."),
        AgentMessage(role="user", content=content),
    ]


def test_only_versioned_reply_envelopes_extract_memory_and_bad_updates_keep_the_answer():
    ordinary = '{"answer":"a user-requested JSON answer","memory_update":{}}'
    assert parse_director_reply(ordinary).answer == ordinary
    invalid = parse_director_reply(json.dumps({
        "protocol": "dramaforge_reply_v1", "answer": "The valid answer", "extra": "unexpected",
        "memory_update": {"version": 1},
    }))
    assert invalid.answer == "The valid answer" and invalid.memory_status == "invalid"


def _question_envelope(answer: str, options: object) -> str:
    return json.dumps(
        {"protocol": "dramaforge_reply_v1", "answer": answer, "question": {"options": options}},
        ensure_ascii=False,
    )


async def test_closing_question_keeps_tappable_choices_and_a_tool_call_defers_it():
    model = FakeModel([
        AgentModelResponse(
            text=_question_envelope("先读项目还是先读分集？", ["先读项目", "先读分集"]),
            tool_calls=[_call("project_get", "read")],
        ),
        AgentModelResponse(
            text=_question_envelope("结尾想要哪种处理？", [" 留下悬念 ", "明确收束"]),
            stop_reason="end_turn",
        ),
    ])

    async def tool(call, step):
        return {"call_id": call.call_id, "ok": True, "data": {"name": "Old bridge"}}

    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
    )
    state = await harness.run(messages=_inputs(), checkpoint_key="tappable-question")
    assert state["stop_reason"] == "completed"
    assert state["answer"] == "结尾想要哪种处理？"
    # Only the closing answer is saved, so a choice the turn moved past is never offered.
    assert state["question_options"] == ["留下悬念", "明确收束"]


@pytest.mark.parametrize("options", [
    None, [], ["只有一个"], ["相同", " 相同 "], ["a", "b", "c", "d", "e"], ["x" * 61, "y"],
    ["可用", 2], ["", "可用"],
])
def test_unusable_choices_keep_the_question_as_a_plain_answer(options):
    reply = parse_director_reply(_question_envelope("你想要哪一种？", options))
    assert reply.answer == "你想要哪一种？" and reply.question is None
    assert reply.memory_status == "missing"


def test_a_stored_question_is_read_back_or_left_as_plain_text():
    question = DirectorQuestion.model_validate({"options": ["留下悬念", "明确收束"]})
    assert stored_question({"options": ["留下悬念", "明确收束"]}) == question
    assert stored_question(None) is None
    # A later writer may add keys; an older reader then shows the answer without buttons.
    assert stored_question({"options": ["留下悬念"], "id": "q1"}) is None


async def test_long_answer_fits_the_output_bytes_and_survives_checkpoint():
    answer = "灯" * 40_000
    model = FakeModel([AgentModelResponse(text=answer)])
    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=_allow, guard=_allow,
    )
    state = await harness.run(messages=_inputs(), checkpoint_key="long-public-answer")
    assert state["stop_reason"] == "completed"
    assert state["answer"] == answer
    assert AgentMessage.model_validate(state["messages"][-1]).content == answer

@pytest.mark.parametrize("proposal", [False, True])
async def test_reply_memory_uses_the_same_final_or_proposal_model_response(proposal):
    memory = {"version": 1, "items": [], "forget": []}
    response = AgentModelResponse(
        text=json.dumps({
            "protocol": "dramaforge_reply_v1", "answer": "Answer", "memory_update": memory,
        }),
        tool_calls=[_call("shot_prompt_propose", "propose")] if proposal else [],
    )
    model = FakeModel([response])

    async def tool(call, step):
        return {"call_id": call.call_id, "ok": True, "data": {"proposal_ids": ["pending"]}}

    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
    )
    state = await harness.run(messages=_inputs(), checkpoint_key="memory-envelope")
    assert state["stop_reason"] == "completed" and len(model.inputs) == 1
    assert state["memory_update"] == memory and state["memory_model_step"] == 1
    assert "memory_update" not in state["answer"]


@pytest.mark.parametrize(
    "sequence",
    [
        ["project_get", "scenes_list"],
        ["assets_list", "project_get", "asset_get"],
    ],
)
async def test_model_chooses_different_tool_sequences_and_checkpoint_retains_pairs(
    sequence,
) -> None:
    saver = MemorySaver()
    model = FakeModel(
        [
            *[
                AgentModelResponse(tool_calls=[_call(name, f"call-{index}")])
                for index, name in enumerate(sequence)
            ],
            AgentModelResponse(text="已读取，可以继续规划。", stop_reason="end_turn"),
        ]
    )
    tools = FakeTools()
    harness = DirectorAgentHarness(
        checkpointer=saver, limits=AgentLimits(), model=model, tool=tools, guard=_allow
    )
    state = await harness.run(messages=_inputs(), checkpoint_key="sequence")
    assert [call.name for call in tools.calls] == sequence
    assert state["stop_reason"] == "completed"
    assert state["model_calls"] == len(sequence) + 1
    assert state["tool_calls"] == len(sequence)
    assert state["answer"] == "已读取，可以继续规划。"
    _paired(state["messages"])
    saved = await saver.aget_tuple({"configurable": {"thread_id": "sequence"}})
    assert saved is not None
    assert saved.checkpoint["channel_values"]["messages"] == state["messages"]
    assert saved.checkpoint["channel_values"]["stop_reason"] == "completed"


async def test_context_projection_drops_history_but_checkpoint_keeps_full_audit() -> None:
    saver = MemorySaver()
    model = FakeModel([AgentModelResponse(text="已保留当前约束。", stop_reason="stop")])
    executor = FakeTools()
    system = [
        AgentMessage(role="system", content="Keep user gates; never invent missing source facts."),
        AgentMessage(role="system", content='{"scope":"project-1","skills":{"hash":"frozen"}}'),
    ]
    history = [
        AgentMessage(role="user", content="history-A-question; " * 400),
        AgentMessage(role="assistant", content="history-A-answer; " * 400),
        AgentMessage(role="user", content="history-B-question; " * 400),
        AgentMessage(role="assistant", content="history-B-answer; " * 400),
    ]
    current = AgentMessage(
        role="user",
        content="current cultural constraints; " * 100 + "最终约束：仅可读取原文。",
    )
    definitions = [
        {
            "type": "function",
            "function": {
                "name": "project_get",
                "description": "Read only the current project and preserve its version identity.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        }
    ]
    original = [*system, *history, current]
    original_json = [message.model_dump(mode="json") for message in original]
    harness = DirectorAgentHarness(
        checkpointer=saver,
        limits=AgentLimits(context_bytes=8192),
        model=model,
        tool=executor,
        guard=_allow,
        tools=definitions,
    )
    state = await harness.run(messages=original, checkpoint_key="history-projection")
    assert state["stop_reason"] == "completed" and len(model.inputs) == 1
    assert executor.calls == []
    sent = model.inputs[0]
    assert [message.model_dump(mode="json") for message in sent[:2]] == original_json[:2]
    assert sent[-1].model_dump(mode="json") == current.model_dump(mode="json")
    summary = json.loads(sent[2].content)["history_compaction"]
    assert summary["omitted_groups"] == 2
    assert len(summary["summarized_turns"]) == 2
    assert sent[-1:] == [current]
    projection = harness.last_context
    assert projection is not None and projection.omitted_history_groups == 2
    assert projection.request_bytes <= 8192
    assert list(projection.tools) == definitions
    assert json.loads(projection.request_json)["tools"] == definitions
    assert state["messages"][: len(original_json)] == original_json
    saved = await saver.aget_tuple({"configurable": {"thread_id": "history-projection"}})
    assert saved is not None
    assert saved.checkpoint["channel_values"]["messages"][: len(original_json)] == original_json
    assert [message.model_dump(mode="json") for message in original] == original_json


async def test_model_observes_recoverable_tool_error_and_corrects_arguments() -> None:
    model = FakeModel(
        [
            AgentModelResponse(tool_calls=[_call("shots_list", "bad", scene_id="bad")]),
            AgentModelResponse(tool_calls=[_call("shots_list", "fixed", scene_id="scene-1")]),
            AgentModelResponse(text="该场镜头已读取。"),
        ]
    )
    executed: list[str] = []

    async def tool(call: AgentToolCall, step: int) -> dict[str, Any]:
        executed.append(call.call_id)
        if call.arguments["scene_id"] == "bad":
            return {
                "call_id": call.call_id,
                "ok": False,
                "error": {
                    "code": "ToolInputInvalid",
                    "recoverable": True,
                    "retry_class": "correct_input",
                },
            }
        return {"call_id": call.call_id, "ok": True, "data": {"items": []}}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="correction")
    assert executed == ["bad", "fixed"]
    assert json.loads(model.inputs[1][-1].content)["error"]["code"] == "ToolInputInvalid"
    assert state["stop_reason"] == "completed"
    _paired(state["messages"])


@pytest.mark.parametrize("finish_reason", [None, "tool_calls"])
async def test_tool_only_model_message_executes_each_call_then_returns_to_model(
    finish_reason,
) -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                tool_calls=[_call("project_get", "a"), _call("assets_list", "b")],
                stop_reason=finish_reason,
            ),
            AgentModelResponse(text="读取完成", stop_reason="stop"),
        ]
    )
    tools = FakeTools()
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="batch")
    assert state["model_calls"] == 2
    assert state["tool_calls"] == 2
    assert [message.role for message in model.inputs[1][-3:]] == ["assistant", "tool", "tool"]
    assert model.inputs[1][-3].content == ""
    _paired(state["messages"])


async def test_natural_completion_beyond_previous_model_tool_and_graph_caps() -> None:
    model = FakeModel([
        *[AgentModelResponse(tool_calls=[_call("project_get", f"read-{step}")])
          for step in range(15)],
        AgentModelResponse(text="已核对。"),
    ])
    tools = FakeTools(changing_versions=True)
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow,
        read_only_tools=frozenset({"project_get"}),
    ).run(messages=_inputs(), checkpoint_key="long-discussion")
    assert state["stop_reason"] == "completed"
    assert len(model.inputs) == state["model_calls"] == 16
    assert len(tools.calls) == state["tool_calls"] == 15
    _paired(state["messages"])


@pytest.mark.parametrize(("read_only", "repetitions"), [(False, 3), (True, 5)])
async def test_identical_call_and_result_stops_at_the_granted_tool_threshold(
    read_only: bool, repetitions: int,
) -> None:
    model = FakeModel(
        [
            AgentModelResponse(tool_calls=[_call("shot_get", f"read-{step}", shot_id="shot-1")])
            for step in range(repetitions)
        ]
    )
    tools = FakeTools()
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow,
        read_only_tools=frozenset({"shot_get"}) if read_only else frozenset(),
    ).run(messages=_inputs(), checkpoint_key="repeated")
    assert state["stop_reason"] == "repeated_tool_call"
    assert len(model.inputs) == len(tools.calls) == repetitions
    assert state["halt_receipt"]["tool_step"] == repetitions
    _paired(state["messages"])


async def test_updated_observed_version_is_not_mistaken_for_no_progress() -> None:
    model = FakeModel(
        [
            *[
                AgentModelResponse(tool_calls=[_call("shot_get", f"read-{step}", shot_id="shot-1")])
                for step in range(4)
            ],
            AgentModelResponse(text="检测到版本变化。"),
        ]
    )
    tools = FakeTools(changing_versions=True)
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="versions")
    assert state["stop_reason"] == "completed"
    assert len(tools.calls) == 4
    _paired(state["messages"])


async def test_oversized_initial_context_is_rejected_without_model_or_tool_call() -> None:
    model = FakeModel([])
    tools = FakeTools()
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(),
        limits=AgentLimits(context_bytes=4096),
        model=model,
        tool=tools,
        guard=_allow,
    ).run(messages=_inputs("中" * 1400), checkpoint_key="large-input")
    assert state["stop_reason"] == "context_limit"
    assert model.inputs == []
    assert tools.calls == []
    assert state["messages"][-1]["content"] == "中" * 1400


async def test_tool_result_context_overflow_preserves_pairs_and_blocks_next_model_call() -> None:
    model = FakeModel([AgentModelResponse(tool_calls=[_call("project_get", "large-result")])])
    tools = FakeTools(payload="中" * 1400)
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(),
        limits=AgentLimits(context_bytes=4096),
        model=model,
        tool=tools,
        guard=_allow,
    ).run(messages=_inputs(), checkpoint_key="large-result")
    assert state["stop_reason"] == "context_limit"
    assert len(model.inputs) == len(tools.calls) == 1
    assert "中" * 1400 in state["messages"][-1]["content"]
    _paired(state["messages"])


@pytest.mark.parametrize("reason", ["user_stopped", "deadline_exceeded", "context_stale"])
async def test_guard_rejection_before_execution_has_zero_calls(reason) -> None:
    model = FakeModel([])
    tools = FakeTools()

    async def guard() -> None:
        raise AgentHalt(reason)

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=guard
    ).run(messages=_inputs(), checkpoint_key=f"guard-{reason}")
    assert state["stop_reason"] == reason
    assert state["model_calls"] == state["tool_calls"] == 0
    assert model.inputs == tools.calls == []


async def test_stop_after_model_returns_records_actual_call_without_executing_tools() -> None:
    model = FakeModel([AgentModelResponse(tool_calls=[_call("project_get", "not-run")])])
    tools = FakeTools()

    async def guard() -> None:
        if model.inputs:
            raise AgentHalt("user_stopped")

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=guard
    ).run(messages=_inputs(), checkpoint_key="stop-after-model")
    assert state["stop_reason"] == "user_stopped"
    assert len(model.inputs) == state["model_calls"] == 1
    assert state["tool_calls"] == 0
    assert tools.calls == []
    _paired(state["messages"])


async def test_stop_between_tools_prevents_next_execution_and_accounts_for_pending_call() -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                tool_calls=[_call("project_get", "first"), _call("assets_list", "stopped")]
            )
        ]
    )
    tools = FakeTools()

    async def guard() -> None:
        if tools.calls:
            raise AgentHalt("user_stopped")

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=guard
    ).run(messages=_inputs(), checkpoint_key="stop-between-tools")
    assert state["stop_reason"] == "user_stopped"
    assert [call.call_id for call in tools.calls] == ["first"]
    assert len(model.inputs) == 1
    assert state["tool_calls"] == 1
    _paired(state["messages"])


async def test_pending_proposal_stops_batch_without_extra_tool_or_model_submission() -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                tool_calls=[
                    _call("project_get", "read"),
                    _call("proposal_create", "propose"),
                    _call("assets_list", "after-proposal"),
                ]
            )
        ]
    )
    executed: list[str] = []

    async def tool(call: AgentToolCall, step: int) -> dict[str, Any]:
        executed.append(call.call_id)
        data = {"proposal_ids": ["proposal-1"]} if call.call_id == "propose" else {}
        return {"call_id": call.call_id, "ok": True, "data": data}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="proposal-gate")
    assert executed == ["read", "propose"]
    assert len(model.inputs) == 1
    assert state["tool_calls"] == 2
    assert state["stop_reason"] == "completed"
    assert "Apply" in state["answer"]
    _paired(state["messages"])
    stopped = next(row for row in state["messages"] if row.get("tool_call_id") == "after-proposal")
    result = json.loads(stopped["content"])
    assert result["ok"] is False
    assert result["execution_status"] == "not_executed"
    assert result["error"]["reason"] == "proposal_pending"


@pytest.mark.parametrize(
    "result",
    [
        {"ok": False, "data": {"proposal_ids": ["uncommitted"]}},
        {"ok": True, "data": {"proposal_ids": []}},
    ],
)
async def test_failed_or_empty_proposal_result_does_not_claim_a_pending_proposal(result) -> None:
    model = FakeModel(
        [
            AgentModelResponse(tool_calls=[_call("proposal_create", "proposal")]),
            AgentModelResponse(text="未创建提案，请调整内容。"),
        ]
    )

    async def tool(call: AgentToolCall, step: int) -> dict[str, Any]:
        return {"call_id": call.call_id, **result}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="no-proposal")
    assert len(model.inputs) == 2
    assert state["answer"] == "未创建提案，请调整内容。"
    _paired(state["messages"])


async def test_repeated_call_limit_closes_batch_without_extra_execution() -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                tool_calls=[
                    _call("shot_get", f"same-{index}", shot_id="shot-1") for index in range(4)
                ]
            )
        ]
    )
    tools = FakeTools()
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="batch-repeat")
    assert state["stop_reason"] == "repeated_tool_call"
    assert len(tools.calls) == 3
    assert len(model.inputs) == 1
    _paired(state["messages"])


async def test_model_submission_halt_counts_attempt_and_never_retries() -> None:
    attempted: list[int] = []
    tools = FakeTools()

    async def model(messages: list[AgentMessage], step: int) -> AgentModelResponse:
        attempted.append(step)
        raise AgentHalt("unknown_submission")

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="unknown-submission")
    assert attempted == [1]
    assert state["model_calls"] == 1
    assert state["stop_reason"] == "unknown_submission"
    assert tools.calls == []


@pytest.mark.parametrize(
    "code,retry_class,stop_reason",
    [
        ("ContextStale", "refresh_context", "context_stale"),
        ("ToolPermissionDenied", "none", "permission_denied"),
        ("ToolPermissionDenied", "correct_input", "permission_denied"),
    ],
)
async def test_terminal_tool_result_is_preserved_before_stopping_remaining_calls(
    code, retry_class, stop_reason,
) -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                tool_calls=[
                    _call("shot_get", "stale", shot_id="shot-1"),
                    _call("project_get", "not-run"),
                ]
            )
        ]
    )
    executed: list[str] = []

    async def tool(call: AgentToolCall, step: int) -> dict[str, Any]:
        executed.append(call.call_id)
        return {
            "call_id": call.call_id,
            "ok": False,
            "observed_versions": {"shot:shot-1": 2},
            "error": {
                "code": code,
                "retry_class": retry_class,
                "recoverable": False,
            },
        }

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="stale-result")
    assert executed == ["stale"]
    assert len(model.inputs) == 1
    assert state["stop_reason"] == stop_reason
    _paired(state["messages"])
    stale = next(row for row in state["messages"] if row.get("tool_call_id") == "stale")
    assert json.loads(stale["content"])["observed_versions"] == {"shot:shot-1": 2}
    assert json.loads(stale["content"])["error"]["code"] == code
    skipped = next(row for row in state["messages"] if row.get("tool_call_id") == "not-run")
    assert json.loads(skipped["content"])["execution_status"] == "not_executed"


@pytest.mark.parametrize(
    "finish_reason,with_tools,expected",
    [
        ("length", False, "model_output_truncated"),
        ("length", True, "model_output_truncated"),
        ("content_filter", False, "model_output_blocked"),
        ("content_filter", True, "model_output_blocked"),
        ("refusal", False, "model_output_blocked"),
        ("refusal", True, "model_output_blocked"),
        ("unrecognized_reason", False, "model_stop_unsupported"),
        ("unrecognized_reason", True, "model_stop_unsupported"),
        ("tool_calls", False, "model_stop_unsupported"),
        ("stop", True, "model_stop_unsupported"),
        ("end_turn", True, "model_stop_unsupported"),
    ],
)
async def test_nonfinal_or_mismatched_model_stop_never_executes_tools_or_completes(
    finish_reason,
    with_tools,
    expected,
) -> None:
    model = FakeModel(
        [
            AgentModelResponse(
                text="This output must not be adopted as a complete answer.",
                tool_calls=[_call("project_get", "forbidden")] if with_tools else [],
                stop_reason=finish_reason,
            )
        ]
    )
    tools = FakeTools()
    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tools, guard=_allow
    ).run(messages=_inputs(), checkpoint_key="model-stop")
    assert state["stop_reason"] == expected
    assert state["stop_reason"] != "completed"
    assert state["model_calls"] == len(model.inputs) == 1
    assert state["tool_calls"] == 0 and tools.calls == []
    assert state["answer"] == ""
    assert state["pending"] == []
    _paired(state["messages"])


@pytest.mark.parametrize(("code", "retry_class"), [
    ("ToolPermissionDenied", "none"), ("ContextStale", "refresh_context"),
])
async def test_one_read_failure_is_passed_to_model_and_does_not_stop_later_calls(code, retry_class):
    model = FakeModel([
        AgentModelResponse(tool_calls=[
            _call("shot_get", "inaccessible"), _call("project_get", "remaining"),
        ]),
        AgentModelResponse(text="已改用项目概况。"),
    ])

    async def tool(call, step):
        if call.call_id == "inaccessible":
            return {"ok": False, "error": {"code": code, "retry_class": retry_class}}
        return {"ok": True, "data": {"state": "available"}}

    state = await DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=_allow,
        read_only_tools=frozenset({"shot_get", "project_get"}),
    ).run(messages=_inputs(), checkpoint_key="limited-read-failure")

    tool_results = [
        json.loads(message.content) for message in model.inputs[1] if message.role == "tool"
    ]
    assert [result["ok"] for result in tool_results] == [False, True]
    assert tool_results[0]["error"]["code"] == code
    assert state["stop_reason"] == "completed"
