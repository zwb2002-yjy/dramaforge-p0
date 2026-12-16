"""The Director's compressed prompt uses only the authorized, versioned prefix."""

import json
from fractions import Fraction
from uuid import UUID

import pytest
from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director import text_admission
from app.director.agent_context import (
    DIRECTOR_PROMPT_VERSION,
    DIRECTORY_MAX_BYTES,
    AgentContextInvalid,
    AgentContextOverflow,
    fit_agent_context,
    refit_without_optional_facts,
)
from app.director.agent_contracts import AgentRequest, AgentThreadCreate, fingerprint
from app.director.assistant_models import DirectorMessage
from app.director.context_assembler import ContextAssembler
from app.director.invocation_models import DirectorInvocation
from app.director.text_admission import ResolvedAgentTextModel
from app.director.turn_models import DirectorTurn
from app.providers.contracts.text import TextContextBudgetReceipt
from app.shared.errors import ValidationAppError
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, accept_turn, execute
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_litellm_text_bridge import strict_text_budget


def _system(**payload):
    return AgentMessage(role="system", content=json.dumps(payload, ensure_ascii=False))


def _id(number):
    return str(UUID(int=number))


def _directory(projection):
    notices = [
        json.loads(row.content)["history_compaction"] for row in projection.messages
        if row.role == "system" and "history_compaction" in row.content
    ]
    assert len(notices) == 1
    return notices[0]["directory"]


def _prompt():
    ledger = {
        "project_id": _id(1), "thread_id": _id(2), "project_version": 5,
        "decisions": {"total": 3, "omitted": 0, "items": [
            {"item_id": _id(3), "status": "applied"},
            {"item_id": _id(4), "status": "rejected", "expected_target_version": 4},
            {"item_id": _id(5), "status": "rejected"},
        ]},
        "proposals": {"total": 1, "omitted": 0, "items": [
            {
                "proposal_id": _id(6), "item_id": _id(7), "status": "pending",
                "command": "film_save", "expected_target_version": 8,
                "payload": {"private": "PROPOSAL_BODY"},
            },
        ]},
        "execution_receipts": {"total": 1, "omitted": 0, "items": [
            {
                "attempt_id": _id(8), "status": "succeeded", "plan_revision": 2,
                "receipt": {"artifact_id": _id(9), "timeline_version": 3,
                            "content_hash": "a" * 64, "provider_output": "RECEIPT_BODY"},
            },
        ]},
    }
    return [
        AgentMessage(role="system", content="Required policy"),
        _system(scope={"scope_type": "scene", "expected_versions": {"scene-1": 5}}),
        _system(prompt_version=DIRECTOR_PROMPT_VERSION, recorded_facts={
            "goal_state": {
                "master_run_id": _id(10), "plan_id": _id(11), "revision": 3, "status": "running",
            },
            "director_ledger": ledger,
        }, instruction="Check current facts"),
        _system(conversation_memory={
            "items": [
                {"kind": "constraint", "id": "a", "quotes": ["全片禁用闪白"]},
                {"kind": "rejection", "id": "b", "quotes": ["不要旁白，遮住了雨声"]},
                {"kind": "accepted_discussion", "id": "d"},
                {"kind": "suggestion", "id": "e"},
                {"kind": "preference", "id": "f"},
                {"kind": "open_question", "id": "g"},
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
    for item in ("全片禁用闪白", "不要旁白，遮住了雨声"):
        assert sum(row.content.count(item) for row in compact.messages) == 1
    facts = json.loads(compact.messages[2].content)
    assert facts["instruction"] == "Check current facts"
    assert facts["recorded_facts"] == {"goal_state": {
        "master_run_id": _id(10), "plan_id": _id(11), "revision": 3, "status": "running",
    }}
    notice = compact.messages[5]
    size = len(json.dumps(notice.model_dump(mode="json"), ensure_ascii=False,
                          separators=(",", ":")).encode())
    assert 0 < size == compact.directory_bytes <= DIRECTORY_MAX_BYTES
    index = json.loads(notice.content)["history_compaction"]["directory"]
    assert {kind: index[kind] for kind in (
        "constraint", "rejection", "accepted_discussion", "suggestion", "preference",
        "open_question",
    )} == {"constraint": [0], "rejection": [1], "accepted_discussion": [2],
           "suggestion": [3], "preference": [4], "open_question": [5]}
    assert index["goal"] == facts["recorded_facts"]["goal_state"]
    assert index["read_with"] == ["director_ledger_get"]
    assert index["selection_ref"] == "selected_context" and index["scope_ref"] == "scope"
    ledger = index["director_ledger"]
    assert ledger["project_version"] == 5
    assert ledger["decisions"] == {"total": 3, "omitted": 2, "items": [
        {"item_id": _id(4), "status": "rejected", "expected_target_version": 4},
    ]}
    assert ledger["proposals"]["items"] == [{
        "proposal_id": _id(6), "item_id": _id(7), "status": "pending",
        "command": "film_save", "expected_target_version": 8,
    }]
    assert ledger["execution_receipts"]["items"] == [{
        "attempt_id": _id(8), "status": "succeeded", "plan_revision": 2,
        "receipt": {"artifact_id": _id(9), "timeline_version": 3, "content_hash": "a" * 64},
    }]
    assert "PROPOSAL_BODY" not in compact.request_json
    assert "RECEIPT_BODY" not in compact.request_json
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
    assert set(result.omission_reasons) == {
        "history_window", "ledger_window", "ledger_compaction", "facts_optional",
    }
    assert result.messages[5] == messages[5]
    index = json.loads(result.messages[6].content)["history_compaction"]["directory"]
    assert index["director_ledger"]["decisions"]["omitted"] == 9


@pytest.mark.parametrize("outcome", ["success", "duplicate", "changed", "draft_budget"])
async def test_strict_recount_binds_final_directory_or_stops(agent_world, monkeypatch, outcome):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = "制作一支预告片，保留片尾悬念。"
    prior_model = ScriptedModel(AgentModelResponse(text="已收到"))
    prior = await accept_turn(world, thread.id, AgentRequest(
        content=original, request_key="directory-history",
    ), model=prior_model)
    completed = await execute(world, prior, model=prior_model)
    assert completed.status == "completed"
    root = {"message_id": str(prior.user_message_id), "content": original}
    budget = strict_text_budget()
    binding = ResolvedAgentTextModel(
        model_id="frozen", resolution={
            "model_id": "frozen", "connection_revision_id": "r1",
            "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=None, native_options={},
    )
    if outcome == "draft_budget":
        execution_inputs = ContextAssembler.execution_inputs

        async def with_large_draft(self, *args, **kwargs):
            messages, sources = await execution_inputs(self, *args, **kwargs)
            index = next(i for i, row in enumerate(messages)
                         if row.role == "system" and '"recorded_facts"' in row.content)
            payload = json.loads(messages[index].content)
            payload["recorded_facts"]["pending_film_draft"] = {"draft": "草案" * 8000}
            messages[index] = _system(**payload)
            return messages, sources

        monkeypatch.setattr(ContextAssembler, "execution_inputs", with_large_draft)
    counted = []
    sent = []

    async def resolve(session, *, project):
        return binding

    async def count(self, request):
        counted.append((request, request.wire_identity()))
        recorded = [json.loads(m.content)["recorded_facts"] for m in request.payload.messages
                    if m.role == "system" and '"recorded_facts"' in (m.content or "")]
        assert len(recorded) == 1 and "pending_film_draft" not in recorded[0]
        root_rows = [m for m in request.payload.messages if "task_root" in (m.content or "")]
        dialogue = [m.content for m in request.payload.messages if m.role != "system"]
        if len(counted) == 1:
            assert root_rows == []
            assert dialogue == [original, "已收到", "按计划继续"]
        else:
            [root_row] = root_rows
            assert root_row.role == "system" and dialogue == ["按计划继续"]
            notice = json.loads(root_row.content)["history_compaction"]
            assert notice["omitted_groups"] == 1
            assert notice["directory"]["task_root"] == root
            assert sum(original in (m.content or "") for m in request.payload.messages) == 1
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
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="按计划继续", request_key="directory-check",
    ), model=binding)
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        message = await session.get(DirectorMessage, prior.user_message_id)
        assert message.turn_id == prior.turn_id and message.role == "user"
        assert message.content == original
        assert turn.task_root_message_id == message.id
        assert turn.intent_snapshot["task_root"] == {
            "message_id": root["message_id"], "content_hash": fingerprint(original),
        }
    result = await execute(world, accepted, model=binding)
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == result.turn_id,
        )))
    assert len(counted) == (1 if outcome == "duplicate" else 2)
    if outcome in {"duplicate", "changed"}:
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


@pytest.mark.parametrize("entry", ["second_prefix", "refit_argument"])
def test_conflicting_task_roots_are_rejected(entry):
    first = {"message_id": _id(12), "content": "制作一支预告片"}
    second = {"message_id": _id(13), "content": "制作一支正片"}
    messages = [_system(task_root=first), *_prompt()]
    if entry == "second_prefix":
        messages.insert(1, _system(task_root=second))
        with pytest.raises(AgentContextInvalid, match="Invalid admitted task root"):
            _fit(messages, max_bytes=64000)
    else:
        with pytest.raises(AgentContextInvalid, match="Conflicting admitted task root"):
            _fit(messages, max_bytes=64000, task_root=second)


def test_task_root_is_injected_when_only_the_frozen_history_window_omitted():
    ledger = json.loads(_prompt()[2].content)["recorded_facts"]["director_ledger"]
    messages = [
        _system(
            prompt_version=DIRECTOR_PROMPT_VERSION,
            task_root={"message_id": "root-2", "content": "当前交付物是正片"},
            recorded_facts={
                "goal_state": {
                    "master_run_id": _id(10), "plan_id": _id(11),
                    "revision": 3, "status": "running",
                },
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
    result = _fit(messages, max_bytes=64000, buckets={"recorded_facts": 2048})
    retained = json.loads(result.messages[2].content)["recorded_facts"]
    assert result.omitted_history_groups == 0
    assert result.omitted_facts == ("pending_film_draft",)
    assert retained["director_ledger"] == payload["recorded_facts"]["director_ledger"]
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


@pytest.mark.parametrize("with_history", [True, False])
def test_exact_count_retry_candidate_preserves_boundary_and_frozen_inputs(with_history):
    messages = [_system(task_root={"message_id": _id(12), "content": "完整任务引文"}), *_prompt()]
    payload = json.loads(messages[3].content)
    payload["recorded_facts"]["pending_film_draft"] = {"draft": "草" * 500}
    payload["recorded_facts"]["pending_film_basis"] = {"id": _id(13)}
    messages[3] = _system(**payload)
    if not with_history:
        del messages[6:8]
    caps = {"recorded_facts": 6000, "tools_schema": 600}
    first = _fit(messages, max_bytes=64000, buckets=caps, max_input_tokens=10000,
                 tokens_per_byte=Fraction(1, 4), minimum_omitted_history_groups=int(with_history))
    retry = refit_without_optional_facts(first)
    assert retry is not None
    assert retry.omitted_history_groups == first.omitted_history_groups
    assert retry.messages[-4:] == first.messages[-4:] and retry.tools == first.tools
    assert retry.bucket_caps == first.bucket_caps and retry.tokens_per_byte == Fraction(1, 4)
    assert retry.max_input_tokens == 10000
    assert retry.original_request_json == first.original_request_json
    assert "task_root" not in retry.original_request_json
    assert retry.context_hash != first.context_hash
    assert "pending_film_draft" in retry.omitted_facts
    assert json.loads(retry.messages[2].content)["recorded_facts"]["pending_film_basis"] == {
        "id": _id(13),
    }
    if with_history:
        assert _directory(retry)["task_root"]["message_id"] == _id(12)
    else:
        assert "history_compaction" not in retry.request_json
        assert "task_root" not in retry.request_json
    assert refit_without_optional_facts(retry) is None


def test_large_receipt_sheds_fields_before_discarding_recent_receipts():
    messages = _prompt()
    payload = json.loads(messages[2].content)
    ledger = payload["recorded_facts"]["director_ledger"]
    raw = {
        "artifact_id": _id(200), "subtitle_artifact_id": _id(201), "export_id": _id(202),
        "episode_id": _id(203), "episode_version": 17, "timeline_version": 31,
        "content_hash": "a" * 64, "subtitle_content_hash": "b" * 64, "timeline_hash": "c" * 64,
        "shot_ids": [_id(300 + i) for i in range(40)],
        "scene_ids": [_id(400 + i) for i in range(8)],
        "shot_ids_omitted": 5, "raw_output": "内部输出" * 1000,
    }
    receipts = [{
        "attempt_id": _id(100 + i), "master_run_id": _id(10), "plan_id": _id(11),
        "status": status, "plan_revision": 2, "revision": 4, "unresolved_external": i == 0,
        "receipt": raw, "private_details": "内部记录" * 500,
    } for i, status in enumerate(("unknown_submission", "succeeded", "failed"))]
    ledger["execution_receipts"] = {"items": receipts, "total": 7, "omitted": 4}
    messages[2] = _system(**payload)
    root = {"message_id": _id(12), "content": "根" * 200}
    messages.insert(0, _system(task_root=root))
    compact = _fit(messages, max_bytes=64000, minimum_omitted_history_groups=1)
    assert compact.directory_bytes <= 4096
    assert "内部输出" not in compact.request_json and "内部记录" not in compact.request_json
    directory = _directory(compact)
    assert directory["task_root"] == root
    section = directory["director_ledger"]["execution_receipts"]
    assert section["total"] == 7 and section["omitted"] == 4
    assert [row["attempt_id"] for row in section["items"]] == [_id(100), _id(101), _id(102)]
    latest = section["items"][0]
    assert latest["status"] == "unknown_submission" and latest["unresolved_external"]
    assert latest["receipt"]["artifact_id"] == _id(200)
    assert latest["receipt"]["episode_version"] == 17
    assert latest["receipt"]["timeline_version"] == 31
    assert latest["receipt"]["content_hash"] == "a" * 64
    assert latest["receipt"]["shot_ids_omitted"] + len(latest["receipt"].get("shot_ids", [])) == 45
    assert any("shot_ids" not in row["receipt"] for row in section["items"])


def test_optional_bucket_counts_once_and_zero_tool_cap_allows_empty_schema():
    messages = _prompt()
    tools = []
    full = fit_agent_context(messages=messages, tools=tools, max_bytes=64000,
                             buckets={"tools_schema": 0})
    counts = dict(full.bucket_bytes)
    assert counts["tools_schema"] == 0 and counts["recorded_facts"] > 0
    assert sum(counts.values()) == full.request_bytes
    stripped = refit_without_optional_facts(full)
    assert stripped and not stripped.tools and stripped.messages[-1] == full.messages[-1]
    assert dict(stripped.bucket_bytes)["recorded_facts"] == 0
