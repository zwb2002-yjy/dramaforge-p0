from dataclasses import replace

from app.director.effect_metrics import (
    ToolCallFacts,
    TurnFacts,
    latency_not_regressed,
    memory_survives_unrelated,
    no_zero_tool_completion,
    proposal_targets_were_read,
    runtime_effect_verdict,
    schema_share_bounded,
    tool_choice_hit,
    typed_halt,
    utilization_in_band,
)


def test_missing_history_is_unknown_and_discussion_need_not_use_tools():
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, (), frozenset())
    assert proposal_targets_were_read(turn).passed is None
    assert utilization_in_band(turn).passed is None
    assert schema_share_bounded(turn).passed is None
    assert no_zero_tool_completion(turn).passed is None
    assert no_zero_tool_completion(replace(turn, requires_tools=True)).passed is False


def test_runtime_verdicts_preserve_unknown_and_use_persisted_counts():
    effect = runtime_effect_verdict(
        turn_status="completed",
        turn_kind="agent",
        intent_snapshot={"intent": "create_goal", "tools": [{"name": "project_get"}]},
        response_summary={
            "tool_calls": 0,
            "context": {
                "prompt_tokens": 900, "window_tokens": 2000,
                "prompt_bytes": 100, "tools_schema_bytes": 30,
            },
        },
    )
    assert effect["no_zero_tool_completion"] == {
        "passed": False, "applicable": True,
        "reason": "compared",
        "evidence": {"calls": 0, "requires_tools": True},
    }
    assert effect["utilization_in_band"]["passed"] is True
    assert effect["schema_share_bounded"]["passed"] is False
    with_tool_calls = runtime_effect_verdict(
        turn_status="completed",
        turn_kind="agent",
        intent_snapshot={"intent": "create_goal", "tools": [{"name": "project_get"}]},
        response_summary={"tool_calls": 2},
    )["no_zero_tool_completion"]
    assert with_tool_calls["passed"] is True
    assert with_tool_calls["evidence"] == {"calls": 2, "requires_tools": True}
    unknown = runtime_effect_verdict(
        turn_status="completed", turn_kind="agent", intent_snapshot={"intent": "conversation"},
        response_summary={"tool_calls": 0, "context": {}},
    )
    assert unknown["no_zero_tool_completion"] == {
        "passed": None,
        "applicable": False,
        "reason": "no_completed_task_requiring_tools",
        "evidence": {"calls": 0, "requires_tools": False},
    }
    assert all(
        unknown[name]["passed"] is None and unknown[name]["applicable"] is True
        for name in ("utilization_in_band", "schema_share_bounded")
    )


def test_runtime_verdict_does_not_infer_zero_calls_when_count_is_missing_or_invalid():
    for tool_calls in (None, -1, True, "0"):
        summary = {} if tool_calls is None else {"tool_calls": tool_calls}
        verdict = runtime_effect_verdict(
            turn_status="completed",
            turn_kind="agent",
            intent_snapshot={"intent": "create_goal", "tools": [{"name": "project_get"}]},
            response_summary=summary,
        )["no_zero_tool_completion"]
        assert verdict == {
            "passed": None,
            "applicable": True,
            "reason": "missing_tool_call_count",
            "evidence": {"requires_tools": True},
        }

    unknown_intent = runtime_effect_verdict(
        turn_status="completed",
        turn_kind="agent",
        intent_snapshot={"intent": "new_intent"},
        response_summary={"tool_calls": 0},
    )["no_zero_tool_completion"]
    assert unknown_intent == {
        "passed": None,
        "applicable": None,
        "reason": "tool_applicability_unknown",
        "evidence": {"requires_tools": None},
    }


def test_persisted_facts_only_count_reads_that_succeeded():
    target = "shot:current"
    write = ToolCallFacts("shot_prompt_propose", "PROPOSAL", True, 8, 1024, {target: 4})
    failed = ToolCallFacts("shot_get", "READ", False, 14, 512, {target: 4})
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, (write, failed), frozenset({target}))
    assert proposal_targets_were_read(turn).passed is False
    read = replace(failed, ok=True)
    assert proposal_targets_were_read(replace(turn, calls=(read, write))).passed is True
    assert tool_choice_hit(turn, frozenset({"shot_get"})).passed is False
    assert latency_not_regressed([read], {"shot_get": 10}).passed is False
    assert latency_not_regressed([read], {"project_get": 10}).passed is None


def test_bounds_memory_and_explicit_output_stop_use_observed_evidence():
    turn = TurnFacts(
        "failed", "agent", {},
        {"prompt_tokens": 900, "window_tokens": 2000, "tools_schema_bytes": 50,
         "prompt_bytes": 200},
        {}, {"previous": {"active_ids": ["note"]}}, (), frozenset(), "model_output_truncated",
    )
    assert utilization_in_band(turn).passed is True
    assert schema_share_bounded(turn).passed is True
    assert memory_survives_unrelated(turn, unrelated_change=True).passed is True
    assert typed_halt(turn, expected_limit=True).passed is True
    generic_failure = replace(turn, wait_reason="runtime_failed")
    assert typed_halt(generic_failure, expected_limit=True).passed is False
