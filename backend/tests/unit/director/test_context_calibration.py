"""Token estimates follow the recorded prompt usage of the bound model."""

from __future__ import annotations

from fractions import Fraction

import pytest
from app.contracts.agent import AgentMessage, AgentModelResponse
from app.director.agent_budget import (
    CALIBRATION_MARGIN,
    CALIBRATION_MIN_SAMPLES,
    DEFAULT_CONTEXT_BYTES,
    DEFAULT_TOKENS_PER_BYTE,
    MAX_CONTEXT_BYTES,
    MAX_TOKENS_PER_BYTE,
    MIN_TOKENS_PER_BYTE,
    calibrate_tokens,
    frozen_calibration,
    frozen_tokens_per_byte,
    planned_context_bytes,
)
from app.director.agent_context import AgentContextInvalid, estimated_tokens, fit_agent_context
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_history import history_scan_groups
from app.director.context_calibration import calibration_samples
from app.director.context_metrics import measure_context
from app.director.invocation_models import DirectorInvocation
from app.director.turn_models import DirectorTurn
from app.providers.contracts.text import TextMessage
from app.shared.text_binding import TextContextContract
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world

RESOLUTION = {"model_id": "frozen-fake-model", "connection_revision": "r1"}


def _message(role: str, content: str = "") -> AgentMessage:
    return AgentMessage(role=role, content=content)


def _tools() -> list[dict]:
    return [{
        "type": "function",
        "function": {
            "name": "project_get",
            "description": "Read current project",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }]


def _transcript(groups: int) -> list[AgentMessage]:
    rows = [_message("system", "Safety policy")]
    for index in range(groups):
        rows += [
            _message("user", f"第{index}个问题。" + "旧对话" * 90),
            _message("assistant", f"第{index}个回答。" + "已核对" * 90),
        ]
    rows.append(_message("user", "当前请求"))
    return rows


def _calibrated(tokens: int, byte_count: int) -> Fraction:
    calibration = calibrate_tokens([(tokens, byte_count)] * CALIBRATION_MIN_SAMPLES)
    assert calibration is not None
    return calibration.tokens_per_byte


def test_too_few_calls_keep_the_uncalibrated_estimate() -> None:
    assert calibrate_tokens([]) is None
    assert calibrate_tokens([(300, 1000)] * (CALIBRATION_MIN_SAMPLES - 1)) is None
    # Only real counts are evidence: zero, negative, boolean and fractional values are not.
    assert calibrate_tokens(
        [(300, 1000), (0, 1000), (-5, 1000), (True, 1000), (300.0, 1000), (300, 0), (250, 900)]
    ) is None


def test_the_most_demanding_call_sets_the_ratio_with_room_for_a_denser_request() -> None:
    samples = [(200, 1000)] * 5 + [(300, 1000)]
    calibration = calibrate_tokens(samples)
    assert calibration is not None
    assert (calibration.tokens, calibration.byte_count, calibration.samples) == (300, 1000, 6)
    # 0.3 tokens per byte is the highest observed; one twentieth of room is added.
    assert calibration.tokens_per_byte == CALIBRATION_MARGIN * Fraction(3, 10)


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ((600, 1000), MAX_TOKENS_PER_BYTE),
        ((40, 1000), MIN_TOKENS_PER_BYTE),
    ],
)
def test_the_ratio_stays_inside_the_estimable_range(sample, expected) -> None:
    assert _calibrated(*sample) == expected


def test_a_frozen_turn_reads_its_own_calibration_and_older_turns_keep_the_default() -> None:
    calibration = calibrate_tokens([(250, 1000)] * CALIBRATION_MIN_SAMPLES)
    snapshot = {"context_calibration": calibration.evidence()}
    assert frozen_calibration(snapshot) == calibration
    assert frozen_tokens_per_byte(snapshot) == calibration.tokens_per_byte
    assert frozen_tokens_per_byte({}) == DEFAULT_TOKENS_PER_BYTE
    for damaged in (
        {"context_calibration": None},
        {"context_calibration": {"tokens": 0, "bytes": 1000, "samples": 6}},
        {"context_calibration": {"tokens": 250, "bytes": 1000, "samples": 1}},
        {"context_calibration": {"tokens": 250, "bytes": 1000.0, "samples": 6}},
    ):
        assert frozen_calibration(damaged) is None
        assert frozen_tokens_per_byte(damaged) == DEFAULT_TOKENS_PER_BYTE


def test_the_default_estimate_is_the_original_three_bytes_per_token_rule() -> None:
    for byte_count in range(0, 5000, 7):
        assert estimated_tokens(byte_count) == (byte_count + 2) // 3
    ratio = Fraction(1, 4)
    assert estimated_tokens(1000, ratio) == 250
    assert estimated_tokens(1001, ratio) == 251
    assert estimated_tokens(0, ratio) == 0
    with pytest.raises(AgentContextInvalid):
        fit_agent_context(messages=[_message("user", "hi")], tools=[], max_bytes=4096,
                          tokens_per_byte=Fraction(0, 1))
    with pytest.raises(AgentContextInvalid):
        fit_agent_context(messages=[_message("user", "hi")], tools=[], max_bytes=4096,
                          tokens_per_byte=0.25)


def test_an_explicit_default_ratio_reproduces_the_uncalibrated_request() -> None:
    messages, tools = _transcript(6), _tools()
    plain = fit_agent_context(messages=messages, tools=tools, max_bytes=12_000)
    explicit = fit_agent_context(
        messages=messages, tools=tools, max_bytes=12_000, tokens_per_byte=DEFAULT_TOKENS_PER_BYTE,
    )
    assert plain.request_json == explicit.request_json
    assert plain.context_hash == explicit.context_hash
    assert plain.estimated_input_tokens == 4 + (plain.request_bytes + 2) // 3


def test_a_model_that_spends_fewer_tokens_keeps_more_history_in_the_same_window() -> None:
    messages, tools = _transcript(6), _tools()
    whole = fit_agent_context(messages=messages, tools=tools, max_bytes=512_000)
    assert whole.retained_history_groups == 6
    # The window is exactly large enough for the learned estimate. Only that ratio
    # sees the complete request fits; the three-bytes rule must drop older turns.
    ratio = _calibrated(238, 1000)
    assert ratio < Fraction(1, 4)
    window = 4 + estimated_tokens(whole.request_bytes, ratio)
    assert window > whole.request_bytes // 4
    default = fit_agent_context(
        messages=messages, tools=tools, max_bytes=512_000, max_input_tokens=window,
    )
    learned = fit_agent_context(
        messages=messages, tools=tools, max_bytes=512_000, max_input_tokens=window,
        tokens_per_byte=ratio,
    )
    assert default.retained_history_groups < 6
    assert learned.request_json == whole.request_json
    assert learned.retained_history_groups == 6
    assert learned.estimated_input_tokens <= window < 4 + (whole.request_bytes + 2) // 3


def test_a_model_that_spends_more_tokens_drops_history_the_default_would_keep() -> None:
    messages, tools = _transcript(6), _tools()
    whole = fit_agent_context(messages=messages, tools=tools, max_bytes=512_000)
    window = (whole.request_bytes + 2) // 3
    dense = fit_agent_context(
        messages=messages, tools=tools, max_bytes=512_000, max_input_tokens=window,
        tokens_per_byte=_calibrated(450, 1000),
    )
    assert dense.retained_history_groups < whole.retained_history_groups
    assert dense.estimated_input_tokens <= window
    # A window no ratio can satisfy still stops on the required content.
    with pytest.raises(AgentContextInvalid):
        fit_agent_context(
            messages=messages, tools=tools, max_bytes=512_000, max_input_tokens=window,
            minimum_omitted_history_groups=7, tokens_per_byte=_calibrated(450, 1000),
        )


def test_the_planned_budget_and_history_scan_follow_the_frozen_ratio() -> None:
    contract = TextContextContract(context_window_tokens=12_000, reserved_output_tokens=4_000)
    # 8,000 input tokens: the original rule plans 24,000 bytes and scans five groups.
    assert planned_context_bytes(DEFAULT_CONTEXT_BYTES, 8_000) == 24_000
    assert history_scan_groups(24_000, contract) == 5
    assert history_scan_groups(24_000, contract, DEFAULT_TOKENS_PER_BYTE) == 5
    quarter = Fraction(1, 4)
    # A model recorded at four bytes per token gets 32,000 bytes and seven groups.
    assert planned_context_bytes(DEFAULT_CONTEXT_BYTES, 8_000, quarter) == 32_000
    assert history_scan_groups(32_000, contract, quarter) == 7
    # An explicitly requested byte budget stays a limit, and the transport cap still binds.
    assert planned_context_bytes(20_000, 8_000, quarter) == 20_000
    assert planned_context_bytes(DEFAULT_CONTEXT_BYTES, 8_000_000, quarter) == MAX_CONTEXT_BYTES
    assert planned_context_bytes(DEFAULT_CONTEXT_BYTES, None, quarter) == DEFAULT_CONTEXT_BYTES


def test_only_text_calls_of_the_exact_model_are_evidence() -> None:
    other = {**RESOLUTION, "connection_revision": "r2"}
    rows = [
        ({"prompt_tokens": 300}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 300}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 290}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 280}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 270}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 260}, 1000, RESOLUTION, None, None),
        # Another connection, an image request and a call without reported usage are skipped.
        ({"prompt_tokens": 900}, 1000, other, None, None),
        ({"prompt_tokens": 900}, 1000, RESOLUTION, [{"artifact_id": "a"}], None),
        ({"prompt_tokens": 900}, 1000, RESOLUTION, None, [{"turn_id": "t"}]),
        ({}, 1000, RESOLUTION, None, None),
        ({"prompt_tokens": 900}, None, RESOLUTION, None, None),
    ]
    samples = calibration_samples(rows, model_resolution=RESOLUTION)
    calibration = calibrate_tokens(samples)
    assert calibration is not None and calibration.samples == 6
    # The skipped 900-token calls would otherwise have been the most demanding evidence.
    assert calibration.tokens_per_byte == CALIBRATION_MARGIN * Fraction(3, 10)


def test_the_measurement_names_the_ratio_the_pass_was_planned_with() -> None:
    messages = [TextMessage(role="user", content="请核对这座桥。")]
    default = measure_context(
        step=1, messages=messages, tools=_tools(), budget=None, receipt=None,
        original_messages=None, omitted_history_groups=0, window_omitted_groups=None,
    )
    assert default["tokens_per_byte"] == pytest.approx(1 / 3, abs=1e-4)
    assert default["estimated_prompt_tokens"] == 4 + (default["prompt_bytes"] + 2) // 3
    learned = measure_context(
        step=1, messages=messages, tools=_tools(), budget=None, receipt=None,
        original_messages=None, omitted_history_groups=0, window_omitted_groups=None,
        tokens_per_byte=Fraction(1, 4),
    )
    # The same request is measured, never changed: only its token estimate differs.
    assert learned["prompt_bytes"] == default["prompt_bytes"]
    assert learned["bucket_bytes"] == default["bucket_bytes"]
    assert learned["tokens_per_byte"] == 0.25
    assert learned["estimated_prompt_tokens"] == 4 + -(-default["prompt_bytes"] // 4)
    assert sum(learned["bucket_tokens"].values()) == sum(
        -(-count // 4) for count in default["bucket_bytes"].values()
    )


async def test_later_turns_freeze_the_recorded_usage_of_completed_calls(agent_world) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for index in range(CALIBRATION_MIN_SAMPLES):
        model = ScriptedModel(AgentModelResponse(
            text="已记录。", usage={"prompt_tokens": 238, "completion_tokens": 6},
        ))
        result = await submit(
            world, thread.id, AgentRequest(content=f"第{index}条。", request_key=f"usage-{index}"),
            model=model,
        )
        assert result.status == "completed"
    async with world.factory() as session:
        rows = (await session.execute(
            select(DirectorInvocation.token_usage, DirectorInvocation.request_snapshot)
            .where(DirectorInvocation.project_id == world.service.project_id)
            .order_by(DirectorInvocation.created_at, DirectorInvocation.id)
        )).all()
        # Every call reported the same 238 prompt tokens, so the smallest request is
        # the most demanding evidence.
        byte_count = min(row[1]["context_projection"]["request_bytes"] for row in rows)
    expected = _calibrated(238, byte_count)
    model = ScriptedModel(AgentModelResponse(text="校准之后。", usage={"prompt_tokens": 238}))
    final = AgentRequest(content="校准之后。", request_key="usage-final")
    calibrated = await submit(world, thread.id, final, model=model)
    assert calibrated.status == "completed"
    async with world.factory() as session:
        turn = await session.scalar(
            select(DirectorTurn).where(DirectorTurn.id == calibrated.turn_id),
        )
        invocation = await session.scalar(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == calibrated.turn_id,
        ))
        snapshot = turn.intent_snapshot
        measured = invocation.response_summary["context_metrics"]
    assert snapshot["context_calibration"] == {
        "tokens": 238, "bytes": byte_count, "samples": CALIBRATION_MIN_SAMPLES,
    }
    assert frozen_tokens_per_byte(snapshot) == expected
    assert measured["tokens_per_byte"] == round(expected.numerator / expected.denominator, 4)
    assert measured["estimated_prompt_tokens"] == 4 + -(
        -measured["prompt_bytes"] * expected.numerator // expected.denominator
    )
    # A request admitted before enough calls were recorded carries no calibration.
    async with world.factory() as session:
        first = await session.scalar(select(DirectorTurn).where(
            DirectorTurn.request_key == "usage-0",
        ))
    assert "context_calibration" not in first.intent_snapshot
