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
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, ())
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
        tool_results=(False, True),
    )["no_zero_tool_completion"]
    assert with_tool_calls["passed"] is True
    assert with_tool_calls["evidence"] == {
        "calls": 2, "successful_calls": 1, "requires_tools": True,
    }
    for results, expected in (((), None), ((True,), None), ((False, False), False)):
        verdict = runtime_effect_verdict(
            turn_status="completed", turn_kind="agent",
            intent_snapshot={"intent": "supplement", "goal_state": {}, "tools": ["shot_get"]},
            response_summary={"tool_calls": 2}, tool_results=results,
        )["no_zero_tool_completion"]
        assert verdict["passed"] is expected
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
    write = ToolCallFacts("shot_prompt_propose", "PROPOSE", True, 8, 1024, {target: 4}, (target,))
    failed = ToolCallFacts("shot_get", "READ", False, 14, 512, {target: 4})
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, (write, failed))
    assert proposal_targets_were_read(turn).passed is False
    read = replace(failed, ok=True)
    assert proposal_targets_were_read(replace(turn, calls=(read, write))).passed is True
    assert tool_choice_hit(turn, frozenset({"shot_get"})).passed is False
    assert latency_not_regressed([read], {"shot_get": 10}).passed is False
    assert latency_not_regressed([read], {"project_get": 10}).passed is None


def test_proposal_needs_a_prior_read_of_the_same_version_and_failed_reads_do_not_count():
    target = "shot:current"
    read = ToolCallFacts("shot_get", "READ", True, 12, 512, {target: 4})
    write = ToolCallFacts("shot_prompt_propose", "PROPOSE", True, 8, 1024, {target: 4}, (target,))
    turn = TurnFacts(
        "completed", "agent", {}, {}, {}, {}, (write, read),
        requires_tools=True,
    )
    assert proposal_targets_were_read(turn).passed is False
    stale = replace(read, observed_versions={target: 3})
    assert proposal_targets_were_read(replace(turn, calls=(stale, write))).passed is False
    assert proposal_targets_were_read(replace(turn, calls=(read, stale, write))).passed is False
    incomplete = replace(write, observed_versions={})
    assert proposal_targets_were_read(replace(turn, calls=(read, write, incomplete))).passed is None
    repeated = replace(turn, calls=(stale, write, read, write))
    assert proposal_targets_were_read(repeated).passed is False
    failed = replace(turn, calls=(replace(read, ok=False),))
    assert no_zero_tool_completion(failed).passed is False


def test_correct_first_target_does_not_hide_wrong_remaining_targets():
    versions = {"shot:one": 4, "shot:two": 2, "shot:three": 3}
    read = ToolCallFacts("shots_list", "READ", True, 12, 512, {"shot:one": 4, "shot:three": 2})
    write = ToolCallFacts(
        "shot_prompt_propose", "PROPOSE", True, 8, 1024, versions, tuple(versions),
    )
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, (read, write))
    verdict = proposal_targets_were_read(turn)
    assert verdict.passed is False
    assert verdict.evidence == {"targets": 3, "unread": 1, "stale": 1, "unknown": 0}


def test_perfect_recall_with_extra_calls_is_not_precise_tool_selection():
    read = ToolCallFacts("shot_get", "READ", True, 10, 512, {})
    extra = replace(read, tool_name="scene_get")
    turn = TurnFacts("completed", "agent", {}, {}, {}, {}, (read, extra))
    assert tool_choice_hit(turn, frozenset({"shot_get"})).passed is False
    duplicate = replace(turn, calls=(read, read))
    assert tool_choice_hit(duplicate, frozenset({"shot_get"})).passed is False
    assert tool_choice_hit(duplicate, ["shot_get", "shot_get"]).passed is True
    assert tool_choice_hit(turn, {"shot_get", "scene_get"}).passed is True


def test_latency_cannot_improve_by_losing_slow_calls_or_baseline_tools():
    fast = ToolCallFacts("shot_get", "READ", True, 20, 512, {})
    slow_failure = replace(fast, ok=False, latency_ms=2000)
    baseline = {"shot_get": 100}
    mixed = latency_not_regressed([fast] + [slow_failure] * 9, baseline)
    assert mixed.passed is None
    assert mixed.evidence["attempts"] == {"shot_get": 10}
    assert mixed.evidence["failures"] == {"shot_get": 9}
    assert mixed.evidence["tool_p95_ms"] == {"shot_get": 20}
    assert mixed.evidence["attempt_p95_ms"] == {"shot_get": 2000}
    slower = replace(fast, latency_ms=150)
    assert latency_not_regressed([slower, slow_failure], baseline).passed is False
    assert latency_not_regressed([fast, replace(fast, latency_ms=None)], baseline).passed is None
    assert latency_not_regressed([fast], {**baseline, "scene_get": 40}).passed is None
    assert latency_not_regressed([fast], baseline).passed is True


def test_bounds_memory_and_explicit_output_stop_use_observed_evidence():
    turn = TurnFacts(
        "failed", "agent", {},
        {"prompt_tokens": 900, "window_tokens": 2000, "tools_schema_bytes": 50,
         "prompt_bytes": 200},
        {}, {"previous": {"active_ids": ["note"]}}, (), "model_output_truncated",
    )
    assert utilization_in_band(turn).passed is True
    assert schema_share_bounded(turn).passed is True
    assert memory_survives_unrelated(turn, expected_ids=frozenset({"note"})).passed is True
    assert memory_survives_unrelated(turn, expected_ids=frozenset({"other"})).passed is False
    assert typed_halt(turn, expected_reason="model_output_truncated").passed is True
    assert typed_halt(turn, expected_reason="no_progress").passed is False
    generic_failure = replace(turn, wait_reason="runtime_failed")
    assert typed_halt(generic_failure, expected_reason="model_output_truncated").passed is False
