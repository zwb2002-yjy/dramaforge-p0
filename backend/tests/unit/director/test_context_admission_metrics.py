"""Admission time, calibration boundaries and per-request evidence."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from fractions import Fraction

import pytest
from app.contracts.agent import AgentModelResponse
from app.director import agent_admission, context_assembler
from app.director.agent_budget import (
    CALIBRATION_SAMPLE_LIMIT,
    calibrate_tokens,
    frozen_calibration,
    frozen_tokens_per_byte,
)
from app.director.agent_context import DIRECTOR_PROMPT_VERSION
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.context_calibration import (
    calibration_samples,
    model_identity,
    sample_context_calibration,
)
from app.director.context_metrics import context_with_usage, measure_context
from app.director.history_scope import admission_clock as _admission_clock
from app.director.invocation_models import DirectorInvocation
from app.director.turn_models import DirectorTurn
from app.providers.contracts.text import TextMessage
from app.shared.text_binding import TextContextBudgetReceipt, TextContextContract
from pydantic import SecretBytes
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, accept_turn, execute
from tests.unit.test_director_agent_service import agent_world as agent_world

MODEL = {
    "model_id": "same-name", "connection_revision_id": "connection-1",
    "credential_revision_id": "credential-1", "manifest_version": "v1", "profile_version": 1,
    "native_options": {"thinking": True},
}


def test_recent_project_window_precedes_model_and_text_filtering():
    def sample(resolution=MODEL, count=1000, visual=None, replay=None):
        return ({"prompt_tokens": 250}, count, resolution, visual, replay)

    valid = sample(dict(reversed(list(MODEL.items()))))
    excluded = [
        sample({**MODEL, field: other}) for field, other in (
            ("connection_revision_id", "connection-2"), ("credential_revision_id", "other"),
            ("manifest_version", "v2"), ("profile_version", True),
            ("native_options", {"thinking": 1}),
        )
    ]
    excluded.extend([sample(count="1000"), sample(visual=[{}]), sample(replay=[{}])])
    rows = [valid] * 5 + excluded + [sample(count=False)] * (CALIBRATION_SAMPLE_LIMIT - 13)
    recent = calibration_samples([*rows, valid], model_resolution=MODEL)
    assert recent == [(250, 1000)] * 5 and calibrate_tokens(recent) is None
    learned = calibrate_tokens(calibration_samples([valid, *rows], model_resolution=MODEL))
    assert learned is not None and learned.samples == 6
    assert frozen_tokens_per_byte({"context_calibration": learned.evidence()}) == Fraction(21, 80)
    assert frozen_calibration({"context_calibration": {
        **learned.evidence(), "samples": CALIBRATION_SAMPLE_LIMIT + 1,
    }}) is None
    assert model_identity(MODEL) == model_identity(valid[2])
    assert model_identity(MODEL) != model_identity(excluded[0][2])


async def test_project_sample_window_uses_completion_order_at_admission(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    turn = await accept_turn(world, thread.id, AgentRequest(
        content="核对", request_key="calibration-window",
    ), model=ScriptedModel())
    instant = datetime(2026, 12, 14, 15, 59, tzinfo=UTC)
    async with world.factory() as session:
        # -1 finished too late. 49 is outside the project window. The newest
        # completed call was created first. 7..48 belong to another revision.
        for age in (-1, *range(1, 50)):
            other = 7 <= age <= 48
            session.add(DirectorInvocation(
                project_id=world.service.project_id, turn_id=turn.turn_id,
                invocation_key=f"sample-{age}", step_key=f"sample-{age}", attempt=1,
                input_hash="a" * 64, output_hash="b" * 64, intent_version="v1",
                output_schema={}, validated_output={}, status="completed",
                model_resolution={**MODEL, "manifest_version": "v2"} if other else MODEL,
                request_snapshot={"context_projection": {"request_bytes": 1000}},
                token_usage={"prompt_tokens": 250 if 1 <= age <= 6 else 999},
                created_at=instant - timedelta(minutes=100 - age),
                finished_at=instant - timedelta(minutes=age),
            ))
        await session.flush()
        learned = await sample_context_calibration(
            session, project_id=world.service.project_id, model_resolution=MODEL,
            admitted_at=instant,
        )
        assert learned is not None
        assert learned.evidence() == {"tokens": 250, "bytes": 1000, "samples": 6}


@pytest.mark.parametrize(("text", "kind"), [
    ("改镜头", "han"), ("cut", "latin"), ("第A镜", "mixed"),
])
def test_receipt_estimate_and_usage_stay_distinct_without_disclosing_content(text, kind):
    budget = TextContextContract(context_window_tokens=8192)
    receipt = TextContextBudgetReceipt(
        counting_mode="estimated", contract_hash=budget.fingerprint(), request_hash="a" * 64,
        reserved_output_tokens=4096, input_tokens=111, context_window_tokens=8192,
    )
    measured = measure_context(
        step=1, messages=[TextMessage(role="user", content=text)],
        tools=[{"function": {"name": "hidden_schema"}}], budget=budget, receipt=receipt,
        original_messages=None, omitted_history_groups=0, window_omitted_groups=1,
        model_identity=model_identity(MODEL), prompt_version=DIRECTOR_PROMPT_VERSION,
    )
    assert measured["text_type"] == kind and measured["tools_count"] == 1
    assert len(measured["tools_digest"]) == 64
    assert measured["compaction"]["omission_reasons"] == ["history_window"]
    share = measured["tools_schema_bytes"] / measured["prompt_bytes"]
    assert measured["tools_schema_share"] == share
    assert measured["counting_mode"] == "estimated" and measured["counted_input_tokens"] == 111
    for usage in ({}, {"prompt_tokens": True}, {"prompt_tokens": -9}):
        unknown = context_with_usage(measured, usage)
        assert unknown["prompt_tokens"] is unknown["utilization"] is None
        assert unknown["prompt_token_error"] is None
    reported = context_with_usage(measured, {"prompt_tokens": 119})
    assert reported["prompt_token_error"] == measured["estimated_prompt_tokens"] - 119
    assert reported["utilization"] == 119 / 8192
    assert not any(value in json.dumps(reported, ensure_ascii=False) for value in (
        text, "hidden_schema", "credential-1", "same-name",
    ))


def test_history_image_has_no_text_estimation_error_and_interjections_stay_current():
    history = TextMessage(role="user", content="前文", media_parts=[SecretBytes(b"image")])
    messages = [history, TextMessage(role="user", content="first"),
                TextMessage(role="user", content="追加")]
    measured = measure_context(
        step=2, messages=messages, tools=[], budget=None, receipt=None,
        original_messages=None, omitted_history_groups=0, window_omitted_groups=0,
        required_user_groups=2,
    )
    assert measured["text_type"] == "multimodal" and measured["estimated_prompt_tokens"] is None
    reported = context_with_usage(measured, {"prompt_tokens": 253})
    assert reported["prompt_tokens"] == 253 and reported["prompt_token_error"] is None
    after = measure_context(
        step=3, messages=messages[1:], tools=[], budget=None, receipt=None,
        original_messages=messages, omitted_history_groups=1, window_omitted_groups=0,
        required_user_groups=2,
    )
    assert after["text_type"] == "mixed" and after["compaction"]["before"] is None
    assert after["bucket_bytes"]["current"] == measured["bucket_bytes"]["current"]
    assert after["bucket_bytes"]["history"] == 0


def test_frozen_local_calendar_handles_both_sides_of_midnight():
    utc = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
    assert _admission_clock(utc, -300)["local_date"] == "2026-12-13"
    assert _admission_clock(utc, 0)["local_date"] == "2026-12-14"
    assert _admission_clock(utc, None) == {"now": utc.isoformat()}


async def test_deferred_prompt_uses_original_admission_once(agent_world, monkeypatch):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    first = await accept_turn(world, thread.id, AgentRequest(
        content="查阅计划", request_key="clock-first",
    ), model=ScriptedModel())
    accepted_at = datetime(2026, 12, 14, 18, 30, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return accepted_at

    with monkeypatch.context() as clock:
        clock.setattr(agent_admission, "datetime", FixedClock)
        deferred = await accept_turn(world, thread.id, AgentRequest(
            content="明天再核对", request_key="clock-deferred", intent="supplement",
            predecessor_turn_id=first.turn_id, utc_offset_minutes=480,
        ), model=ScriptedModel())
    await execute(world, first, model=ScriptedModel(AgentModelResponse(text="已查阅")))
    timestamps = []

    async def sample(session, *, project_id, model_resolution, admitted_at):
        timestamps.append(admitted_at)
        return calibrate_tokens([(250, 1000)] * 6)

    monkeypatch.setattr(context_assembler, "sample_context_calibration", sample)
    model = ScriptedModel(AgentModelResponse(text="已核对", usage={"prompt_tokens": 223}))
    result = await execute(world, deferred, model=model)
    assert result.status == "completed"
    assert await execute(world, deferred, model=model) == result
    assert timestamps == [accepted_at] and len(model.calls) == 1
    clock = json.loads(model.calls[0]["messages"][1].content)
    assert clock["now"] == accepted_at.isoformat() and clock["local_date"] == "2026-12-15"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, deferred.turn_id)
        assert turn.intent_snapshot["now"] == clock["now"]
        assert frozen_tokens_per_byte(turn.intent_snapshot) == Fraction(21, 80)
        invocation = await session.scalar(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == deferred.turn_id,
        ))
        metrics = invocation.response_summary["context_metrics"]
        assert metrics["prompt_version"] == DIRECTOR_PROMPT_VERSION
        policy = invocation.request_snapshot["prompt"]
        assert policy == turn.intent_snapshot["prompt"]
        assert policy["version"] == "director_v2"
        sent = model.calls[0]["messages"][0].content
        assert policy["sha256"] == hashlib.sha256(sent.encode()).hexdigest()
        assert set(policy["sections"]) == {"base", "scope", "intent"}
        assert all(len(digest) == 64 for digest in policy["sections"].values())
        assert metrics["model_identity"] == model_identity(model.resolution)
        assert metrics["prompt_token_error"] == metrics["estimated_prompt_tokens"] - 223


async def test_policy_change_after_admission_fences_the_call(agent_world, monkeypatch):
    from app.director import agent_context

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="不应发送"))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="请核对要求", request_key="frozen-policy",
    ), model=model)
    monkeypatch.setattr(agent_context, "SYSTEM_INSTRUCTION", "different policy")
    result = await execute(world, accepted, model=model)
    assert result.status == "stale"
    assert not model.calls
