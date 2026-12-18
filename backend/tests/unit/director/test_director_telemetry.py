from uuid import uuid4

from app.director.agent_contracts import AgentTurnResult
from app.director.director_telemetry import (
    NO_ZERO_TOOL_COMPLETION_FAILED,
    SCHEMA_SHARE_EXCEEDED,
    UTILIZATION_OUT_OF_BAND,
    observe_director_settlement,
)


def _value(counter) -> float:
    return counter._value.get()


def _result() -> AgentTurnResult:
    return AgentTurnResult(
        turn_id=uuid4(), thread_id=uuid4(), status="completed",
        transport_status="succeeded", version=1, model_calls=1, tool_calls=0,
    )


def test_runtime_effect_counters_count_only_applicable_failures() -> None:
    before = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    failed = {
        "no_zero_tool_completion": {"passed": False, "applicable": True},
        "utilization_in_band": {"passed": False, "applicable": True},
        "schema_share_bounded": {"passed": False, "applicable": True},
    }
    observe_director_settlement(_result(), {}, {}, failed)
    after = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    assert after == [value + 1 for value in before]


def test_runtime_effect_counters_ignore_unknown_or_inapplicable_verdicts() -> None:
    before = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    unknown = {
        "no_zero_tool_completion": {"passed": None, "applicable": True},
        "utilization_in_band": {"passed": None, "applicable": True},
        "schema_share_bounded": {"passed": None, "applicable": True},
    }
    observe_director_settlement(_result(), {}, {}, unknown)
    after = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    assert after == before


def test_runtime_effect_counters_ignore_noncompleted_turns() -> None:
    before = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    result = _result().model_copy(update={"status": "failed"})
    failed = {
        "no_zero_tool_completion": {"passed": False, "applicable": True},
        "utilization_in_band": {"passed": False, "applicable": True},
        "schema_share_bounded": {"passed": False, "applicable": True},
    }
    observe_director_settlement(result, {}, {}, failed)
    after = [_value(counter) for counter in (
        NO_ZERO_TOOL_COMPLETION_FAILED, UTILIZATION_OUT_OF_BAND, SCHEMA_SHARE_EXCEEDED,
    )]
    assert after == before
