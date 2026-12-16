"""The Director's compressed prompt uses only the authorized, versioned prefix."""

import json

import pytest
from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director import text_admission
from app.director.agent_context import (
    DIRECTOR_PROMPT_VERSION,
    DIRECTORY_MAX_BYTES,
    AgentContextInvalid,
    AgentContextOverflow,
    fit_agent_context,
)
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.invocation_models import DirectorInvocation
from app.director.text_admission import ResolvedAgentTextModel
from app.providers.contracts.text import TextContextBudgetReceipt
from app.shared.errors import ValidationAppError
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_litellm_text_bridge import strict_text_budget


def _system(**payload):
    return AgentMessage(role="system", content=json.dumps(payload, ensure_ascii=False))


def _prompt():
    ledger = {
        "project_id": "project", "thread_id": "thread", "project_version": 5,
        "decisions": {"total": 3, "omitted": 0, "items": [
            {"item_id": "newer", "status": "applied"},
            {"item_id": "veto", "status": "rejected", "expected_target_version": 4},
            {"item_id": "older", "status": "rejected"},
        ]},
        "proposals": {"total": 1, "omitted": 0, "items": [
            {"proposal_id": "undecided", "item_id": "target", "status": "pending"},
        ]},
        "execution_receipts": {"total": 1, "omitted": 0, "items": [
            {"attempt_id": "last", "plan_revision": 2, "receipt": {"shot_ids": ["shot-2"]}},
        ]},
    }
    return [
        AgentMessage(role="system", content="Required policy"),
        _system(scope={"scope_type": "scene", "expected_versions": {"scene-1": 5}}),
        _system(prompt_version=DIRECTOR_PROMPT_VERSION, recorded_facts={
            "goal_state": {"master_run_id": "goal", "plan_id": "plan", "revision": 3},
            "director_ledger": ledger,
        }, instruction="Check current facts"),
        _system(conversation_memory={
            "items": [
                {"kind": "constraint", "id": "a", "quotes": ["全片禁用闪白"]},
                {"kind": "rejection", "id": "b", "quotes": ["不要旁白，遮住了雨声"]},
            ],
            "stale_items": [{"kind": "constraint", "id": "c"}],
        }),
        _system(selected_context={"scene_id": "scene-1", "shot_id": "shot-2"}),
        AgentMessage(role="user", content="不应再摘录" + "旧" * 3000),
        AgentMessage(role="assistant", content="旧回答"),
        AgentMessage(role="user", content="检查目标"),
        AgentMessage(role="assistant", tool_calls=[
            AgentToolCall(call_id="read", name="director_ledger_get", arguments={}),
        ]),
        AgentMessage(role="tool", tool_call_id="read", content="完整回执"),
        AgentMessage(role="user", content="只改第二镜"),
    ]


def _fit(messages, **limits):
    return fit_agent_context(
        messages=messages, required_user_groups=2,
        tools=[{"type": "function", "function": {"name": "director_ledger_get"}}],
        **limits,
    )


def test_directory_replaces_excerpts_and_ledger_without_truncating_required_groups():
    messages = _prompt()
    full = _fit(messages, max_bytes=64000)
    assert full.messages == tuple(messages)
    assert not full.directory_bytes and not full.omission_reasons
    compact = _fit(messages, max_bytes=full.request_bytes - 5000)
    assert compact.original_messages == full.messages
    assert compact.tools == full.tools
    assert compact.messages[-4:] == tuple(messages[-4:])
    assert compact.messages[:2] == tuple(messages[:2])
    assert compact.messages[3:5] == tuple(messages[3:5])
    assert compact.omitted_history_groups == 1
    assert "byte_limit" in compact.omission_reasons
    assert "不应再摘录" not in compact.request_json and "旧回答" not in compact.request_json
    for item in ("全片禁用闪白", "不要旁白，遮住了雨声", '"director_ledger"'):
        assert sum(row.content.count(item) for row in compact.messages) == 1
    facts = json.loads(compact.messages[2].content)
    assert facts["instruction"] == "Check current facts"
    assert facts["recorded_facts"] == {"goal_state": {
        "master_run_id": "goal", "plan_id": "plan", "revision": 3,
    }}
    notice = compact.messages[5]
    size = len(json.dumps(notice.model_dump(mode="json"), ensure_ascii=False,
                          separators=(",", ":")).encode())
    assert 0 < size == compact.directory_bytes <= DIRECTORY_MAX_BYTES
    index = json.loads(notice.content)["history_compaction"]["directory"]
    assert index["constraint"] == [0] and index["rejection"] == [1]
    assert index["read_with"] == ["director_ledger_get"]
    assert index["selection_ref"] == "selected_context" and index["scope_ref"] == "scope"
    ledger = index["director_ledger"]
    assert ledger["project_version"] == 5
    assert ledger["decisions"] == {"total": 3, "omitted": 2, "items": [
        {"item_id": "veto", "status": "rejected", "expected_target_version": 4},
    ]}
    assert ledger["proposals"]["items"][0]["item_id"] == "target"
    assert ledger["execution_receipts"]["items"] == [
        {"attempt_id": "last", "plan_revision": 2, "receipt": {"shot_ids": ["shot-2"]}},
    ]
    exact = _fit(messages, max_bytes=64000, max_input_tokens=compact.estimated_input_tokens)
    assert exact.context_hash == compact.context_hash
    assert "estimated_input_limit" in exact.omission_reasons
    with pytest.raises(AgentContextOverflow):
        _fit(messages, max_bytes=compact.request_bytes - 1)
    with pytest.raises(AgentContextOverflow):
        _fit(messages, max_bytes=64000, max_input_tokens=compact.estimated_input_tokens - 1)
    with pytest.raises(AgentContextInvalid):
        _fit([*messages[:-2], messages[-1]], max_bytes=64000)


def test_window_boundary_alone_uses_directory_and_preserves_prior_omission_totals():
    messages = _prompt()
    facts = json.loads(messages[2].content)
    decisions = facts["recorded_facts"]["director_ledger"]["decisions"]
    decisions.update(total=10, omitted=7)
    messages[2] = _system(**facts)
    messages.insert(5, _system(history_window={"omitted_completed_groups": 30}))
    result = _fit(messages, max_bytes=64000)
    assert result.omitted_history_groups == 0 and result.retained_history_groups == 1
    assert set(result.omission_reasons) == {"history_window", "ledger_window", "ledger_compaction"}
    assert result.messages[5] == messages[5]
    index = json.loads(result.messages[6].content)["history_compaction"]["directory"]
    assert index["director_ledger"]["decisions"]["omitted"] == 9


@pytest.mark.parametrize("outcome", ["success", "duplicate", "changed"])
async def test_strict_recount_binds_final_directory_or_stops(agent_world, monkeypatch, outcome):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    prior = await submit(world, thread.id, AgentRequest(
        content="旧请求", request_key="directory-history",
    ), model=ScriptedModel(AgentModelResponse(text="已收到")))
    assert prior.status == "completed"
    budget = strict_text_budget()
    binding = ResolvedAgentTextModel(
        model_id="frozen", resolution={
            "model_id": "frozen", "connection_revision_id": "r1",
            "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=None, native_options={},
    )
    counted = []
    sent = []

    async def resolve(session, *, project):
        return binding

    async def count(self, request):
        counted.append((request, request.wire_identity()))
        if len(counted) == 1:
            raise ValidationAppError("too long", details={
                "code": "DIRECTOR_TOKEN_CONTEXT_LIMIT", "generation_submitted": False,
            })
        if outcome == "changed":
            request.payload.messages[-1].content = "different from counted input"
        return TextContextBudgetReceipt(
            counting_mode="exact", contract_hash=budget.fingerprint(), request_hash="c" * 64,
            input_tokens=132, reserved_output_tokens=4096, context_window_tokens=16384,
            counter_version=budget.counter_version, proof="single-use",
        )

    async def generate(self, **kwargs):
        sent.append(kwargs["prepared_request"])
        return AgentModelResponse(text="已核对", usage={"prompt_tokens": 137})

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(ResolvedAgentTextModel, "preflight_context", count)
    monkeypatch.setattr(ResolvedAgentTextModel, "generate", generate)
    if outcome == "duplicate":
        prepare = ResolvedAgentTextModel.prepare_request

        def repeated(self, **kwargs):
            return counted[0][0] if counted else prepare(self, **kwargs)

        monkeypatch.setattr(ResolvedAgentTextModel, "prepare_request", repeated)
    result = await submit(world, thread.id, AgentRequest(
        content="按计划继续", request_key="directory-check",
    ), model=binding)
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == result.turn_id,
        )))
    assert len(counted) == (1 if outcome == "duplicate" else 2)
    if outcome != "success":
        expected = "context_limit" if outcome == "duplicate" else "context_stale"
        assert result.stop_reason == expected
        assert not sent and not calls
        return
    assert result.status == "completed" and len(sent) == len(calls) == 1
    assert sent[0] is counted[-1][0] and sent[0].wire_identity() == counted[-1][1]
    projection = calls[0].request_snapshot["context_projection"]
    assert projection["wire_request_identity"] == counted[-1][1]
    metrics = calls[0].response_summary["context_metrics"]
    assert metrics["compaction"]["directory_bytes"] > 0
    assert "provider_context_limit" in metrics["compaction"]["omission_reasons"]
    assert metrics["counted_input_tokens"] == 132 and metrics["prompt_tokens"] == 137
    assert metrics["fitting"]["caps"] == projection["bucket_caps"]
    assert metrics["fitting"]["bucket_bytes"] == projection["bucket_bytes"]


def test_task_root_is_only_sent_in_compaction_directory():
    messages = [
        _system(task_root={"message_id": "root-1", "content": "制作一支长片"}),
        *_prompt(),
    ]
    full = _fit(messages, max_bytes=64000)
    assert all("task_root" not in row.content for row in full.messages)
    compact = _fit(messages, max_bytes=64000, minimum_omitted_history_groups=1)
    notice = next(row for row in compact.messages if "history_compaction" in row.content)
    index = json.loads(notice.content)["history_compaction"]["directory"]
    assert index["task_root"] == {"message_id": "root-1", "content": "制作一支长片"}
    assert compact.directory_bytes <= DIRECTORY_MAX_BYTES
    assert "task_root" not in compact.original_request_json


def test_task_root_is_injected_when_only_the_frozen_history_window_omitted():
    ledger = json.loads(_prompt()[2].content)["recorded_facts"]["director_ledger"]
    messages = [
        _system(
            prompt_version=DIRECTOR_PROMPT_VERSION,
            task_root={"message_id": "root-2", "content": "当前交付物是正片"},
            recorded_facts={
                "goal_state": {"master_run_id": "goal", "plan_id": "plan", "revision": 3},
                "director_ledger": ledger,
            },
        ),
        _system(history_window={"omitted_completed_groups": 12}),
        AgentMessage(role="user", content="继续"),
    ]
    result = fit_agent_context(messages=messages, tools=[], max_bytes=64000)
    assert result.omitted_history_groups == 0
    assert result.window_omissions == 12
    notice = next(row for row in result.messages if "history_compaction" in row.content)
    index = json.loads(notice.content)["history_compaction"]["directory"]
    assert index["task_root"]["message_id"] == "root-2"
    assert "history_window" in result.omission_reasons


def test_optional_recorded_facts_are_removed_before_history_is_omitted():
    messages = _prompt()
    facts = json.loads(messages[2].content)
    facts["recorded_facts"]["pending_film_draft"] = {"draft": "长" * 8000}
    messages[2] = _system(**facts)
    result = _fit(messages, max_bytes=64000)
    assert result.omitted_history_groups == 0
    assert "pending_film_draft" in result.omitted_facts
    facts = next(
        json.loads(row.content)["recorded_facts"]
        for row in result.messages
        if "recorded_facts" in row.content
    )
    assert "pending_film_draft" not in facts
    assert "facts_optional" in result.omission_reasons
    assert facts["goal_state"]["revision"] == 3


def test_explicit_history_bucket_cap_omits_whole_groups_but_preserves_current_turns():
    result = _fit(_prompt(), max_bytes=64000, buckets={"history": 4000})
    assert result.omitted_history_groups == 1
    assert dict(result.bucket_bytes)["history"] <= 4000
    assert result.messages[-4:] == tuple(_prompt()[-4:])
    assert "bucket_history" in result.omission_reasons


def test_optional_fact_cap_degrades_optional_facts_before_required_buckets():
    messages = _prompt()
    payload = json.loads(messages[2].content)
    payload["recorded_facts"]["pending_film_draft"] = {"draft": "长" * 3000}
    messages[2] = _system(**payload)
    result = _fit(messages, max_bytes=64000, buckets={"recorded_facts": 1024})
    retained = json.loads(result.messages[2].content)["recorded_facts"]
    assert result.omitted_history_groups == 0
    assert result.omitted_facts == ("director_ledger", "pending_film_draft")
    assert retained["goal_state"]["revision"] == 3
    assert "pending_film_draft" not in retained


def test_hard_cap_on_required_tool_schema_fails_without_dropping_tools_or_current_context():
    with pytest.raises(AgentContextOverflow):
        _fit(_prompt(), max_bytes=64000, buckets={"tools_schema": 0})


def test_default_optional_fact_cap_preserves_large_required_direction():
    messages = _prompt()
    payload = json.loads(messages[2].content)
    payload["recorded_facts"]["confirmed_direction"] = {"content": "必要方向" * 2000}
    messages[2] = _system(**payload)
    result = _fit(messages, max_bytes=64000)
    assert result.omitted_history_groups == 0
    assert not result.omitted_facts
    assert result.messages[2] == messages[2]
