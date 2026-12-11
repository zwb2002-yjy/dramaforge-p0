from dataclasses import replace

from app.director.effect_metrics import (
    ToolCallFacts,
    TurnFacts,
    latency_not_regressed,
    memory_survives_unrelated,
    no_zero_tool_completion,
    proposal_targets_were_read,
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
