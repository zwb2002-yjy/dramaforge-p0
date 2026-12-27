#!/usr/bin/env python3
"""Report aggregate and per-turn Director evidence from a read-only PostgreSQL transaction."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.director.effect_metrics import (  # noqa: E402
    ToolCallFacts,
    TurnFacts,
    latency_not_regressed,
    nonnegative_int,
    object_map,
    proposal_targets_were_read,
    runtime_effect_verdict,
    schema_share_bounded,
    utilization_in_band,
)

TURN_QUERY = """
SELECT id, project_id, status, wait_reason, turn_kind, token_usage,
       jsonb_build_object(
           'intent', intent_snapshot->'intent', 'purpose', intent_snapshot->'purpose',
           'goal_state', CASE WHEN jsonb_typeof(intent_snapshot->'goal_state') = 'object'
                              THEN '{}'::jsonb END,
           'tools', CASE WHEN jsonb_typeof(intent_snapshot->'tools') = 'array'
                         THEN CASE WHEN jsonb_array_length(intent_snapshot->'tools') > 0
                                   THEN '[{}]'::jsonb ELSE '[]'::jsonb END END
       ) AS tool_contract,
       intent_snapshot->'history_selection' AS frozen_history,
       model_resolution->'text_context_budget'->'context_window_tokens' AS frozen_window,
       response_summary->'model_calls' AS model_calls,
       response_summary->'tool_calls' AS tool_calls,
       response_summary->'context' AS context,
       response_summary->'history_selection' AS history,
       response_summary->'memory_update' AS memory,
       COALESCE(response_summary->'ttfb_ms', response_summary->'context'->'ttfb_ms') AS ttfb_ms
FROM director_turns
WHERE project_id = :project AND created_at >= :start AND turn_kind = 'agent'
ORDER BY created_at DESC, id DESC
LIMIT :limit
"""

CALL_QUERY = """
SELECT turn_id, tool_name, status, result->'provenance'->>'risk' AS risk,
       result->'ok' AS ok, result->'observed_versions' AS versions,
       result->'latency_ms' AS latency, octet_length(result::text) AS bytes,
       result->'data'->'target_shot_ids' AS shots,
       result->'data'->>'target_shot_id' AS historical_shot, result->'data'->>'plan_id' AS plan,
       CASE WHEN tool_name = :shot_tool THEN result->'data'->'proposal_item_ids' END AS item_ids,
       CASE WHEN tool_name = :shot_tool AND jsonb_typeof(result->'data'->'kept_shots') = 'array'
            THEN jsonb_array_length(result->'data'->'kept_shots') END AS kept_count,
       CASE WHEN tool_name = :shot_tool THEN result->'error'->>'code' END AS shot_error
FROM director_tool_calls
WHERE project_id = :project AND turn_id = ANY(:turns)
ORDER BY step, id
"""

SHOT_DECISION_QUERY = """
SELECT item.id, item.status,
       CASE WHEN item.status = 'accepted' AND shot.version > item.expected_target_version THEN
           CASE item.command
               WHEN 'shot.update_image_prompt'
                   THEN shot.image_prompt = item.payload->>'image_prompt'
               WHEN 'shot.update_video_prompt'
                   THEN shot.video_prompt = item.payload->>'video_prompt'
           END
       END AS current_prompt_matches
FROM director_proposal_items AS item
LEFT JOIN shots AS shot ON shot.project_id = item.project_id AND shot.id = CASE
    WHEN item.payload->>'shot_id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
    THEN CAST(item.payload->>'shot_id' AS uuid)
END
WHERE item.project_id = :project AND item.id = ANY(:items)
"""

_SHOT_TOOL = "shot_prompt_propose"
_SHOT_FAILURES = {
    "ShotPromptReadRequired", "ShotPromptCoverageRequired", "ProposalTargetChanged",
    "PROPOSAL_INPUT_INVALID", "ToolPermissionDenied",
}


def _item_ids(value: object) -> set[UUID]:
    ids: set[UUID] = set()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                try:
                    ids.add(UUID(item))
                except ValueError:
                    continue
    return ids


async def report(
    url: str, project: UUID, start: datetime, limit: int, golden: dict[str, int],
) -> dict[str, object]:
    engine = create_async_engine(url, isolation_level="REPEATABLE READ")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            turns = (await connection.execute(
                text(TURN_QUERY), {"project": project, "start": start, "limit": limit + 1},
            )).mappings().all()
            truncated = len(turns) > limit
            turns = turns[:limit]
            calls = (await connection.execute(
                text(CALL_QUERY), {
                    "project": project, "turns": [turn["id"] for turn in turns],
                    "shot_tool": _SHOT_TOOL,
                },
            )).mappings().all() if turns else []
            item_ids = {
                item for row in calls if row["status"] == "completed" and row["ok"] is True
                for item in _item_ids(row["item_ids"])
            }
            outcomes = (await connection.execute(
                text(SHOT_DECISION_QUERY), {"project": project, "items": sorted(item_ids)},
            )).mappings().all() if item_ids else []
    finally:
        await engine.dispose()

    outcomes_by_id = {row["id"]: row for row in outcomes}
    by_turn: dict[UUID, list[ToolCallFacts]] = {}
    shot_items: dict[UUID, set[UUID]] = {}
    kept_shots: Counter[UUID] = Counter()
    unrecorded_changes: Counter[UUID] = Counter()
    shot_failures: dict[UUID, Counter[str]] = {}
    for row in calls:
        turn_id = row["turn_id"]
        ok = row["status"] == "completed" and row["ok"] is True
        versions = {
            key: version for key, raw_version in object_map(row["versions"]).items()
            if (version := nonnegative_int(raw_version)) is not None and version > 0
            and isinstance(key, str)
        }
        targets: tuple[str, ...] = ()
        if row["tool_name"] == _SHOT_TOOL:
            if isinstance(row["shots"], list):
                targets = tuple(f"shot:{shot}" for shot in row["shots"] if isinstance(shot, str))
            elif row["historical_shot"]:
                targets = (f"shot:{row['historical_shot']}",)
            if ok:
                ids = _item_ids(row["item_ids"])
                shot_items.setdefault(turn_id, set()).update(ids)
                kept_shots[turn_id] += row["kept_count"] or 0
                unrecorded_changes[turn_id] += max(0, len(targets) - len(ids))
            else:
                code = row["shot_error"]
                failures = shot_failures.setdefault(turn_id, Counter())
                failures[code if code in _SHOT_FAILURES else "other"] += 1
        elif row["tool_name"] == "project_delivery_plan_propose" and row["plan"]:
            targets = (f"project:{project}",)
        by_turn.setdefault(turn_id, []).append(ToolCallFacts(
            row["tool_name"], row["risk"] or "unknown", ok,
            nonnegative_int(row["latency"]), row["bytes"], versions, targets,
        ))

    output = []
    for row in turns:
        usage = object_map(row["token_usage"])
        context = dict(object_map(row["context"]))
        if row["model_calls"] == 1 and not {"passes", "pass_count"} & context.keys():
            # The sum over one known invocation is a per-request observation.
            context.setdefault("window_tokens", nonnegative_int(row["frozen_window"]))
            context.setdefault("prompt_tokens", nonnegative_int(usage.get("prompt_tokens")))
            context.setdefault("completion_tokens", nonnegative_int(usage.get("completion_tokens")))
        turn = TurnFacts(
            row["status"], row["turn_kind"], usage, context,
            object_map(row["history"] or row["frozen_history"]), object_map(row["memory"]),
            tuple(by_turn.get(row["id"], ())), row["wait_reason"],
        )
        p1 = proposal_targets_were_read(turn)
        p2 = runtime_effect_verdict(
            turn_status=turn.turn_status, turn_kind=turn.turn_kind,
            intent_snapshot=row["tool_contract"],
            response_summary={"tool_calls": row["tool_calls"]},
            tool_results=tuple(call.ok for call in turn.calls),
        )["no_zero_tool_completion"]
        p3 = utilization_in_band(turn)
        p4 = schema_share_bounded(turn)
        decisions: Counter[str] = Counter()
        if unrecorded := unrecorded_changes[row["id"]]:
            decisions["unknown"] = unrecorded
        accepted_current: Counter[str] = Counter()
        for item_id in shot_items.get(row["id"], ()):
            outcome = outcomes_by_id.get(item_id)
            status = outcome["status"] if outcome else None
            decision = (
                status if status in {"accepted", "rejected", "stale", "pending"} else "unknown"
            )
            decisions[decision] += 1
            if status == "accepted" and outcome is not None:
                matches = outcome["current_prompt_matches"]
                accepted_current[{True: "matches", False: "differs", None: "unknown"}[matches]] += 1
        output.append({
            "turn_id": str(row["id"]),
            "status": turn.turn_status,
            "facts_read": len(turn.read_entities),
            "calls": len(turn.calls),
            "successful_calls": sum(call.ok for call in turn.calls),
            "proposal_targets_read": p1.passed,
            "proposal_reads": p1.evidence,
            "shot_prompt_review": {
                "kept": kept_shots[row["id"]],
                "blocked": dict(shot_failures.get(row["id"], {})),
                "decisions": dict(decisions),
                "accepted_current_prompt": dict(accepted_current),
            },
            "nonzero_tool_completion": p2["passed"],
            "tool_check_reason": p2["reason"],
            "context_in_bounds": (
                False if False in (p3.passed, p4.passed)
                else None if None in (p3.passed, p4.passed) else True
            ),
            "utilization": p3.evidence["utilization"],
            **p4.evidence,
            "prompt_tokens": p3.evidence["prompt_tokens"],
            "completion_tokens": nonnegative_int(turn.context.get("completion_tokens")),
            "history_groups": nonnegative_int(turn.context.get("retained_history_groups")),
            "memory_invalidated": nonnegative_int(
                object_map(turn.memory.get("previous")).get("invalidated_items"),
            ),
            "tool_p95_ms": latency_not_regressed(turn.calls, {}).evidence["tool_p95_ms"],
            "tool_result_bytes": sum(call.result_bytes for call in turn.calls),
            "ttfb_ms": row["ttfb_ms"] if type(row["ttfb_ms"]) in {float, int}
            and row["ttfb_ms"] >= 0 else None,
        })
    latency = latency_not_regressed((call for group in by_turn.values() for call in group), golden)
    # Keep the denominator and counterexamples. A prompt budget is not a quality score.
    proposals = [row for row in output if row["proposal_reads"]["targets"]]
    return {
        "sample": {"returned": len(output), "truncated": truncated},
        "proposal_turns": {
            "total": len(proposals),
            "in_bounds": sum(row["context_in_bounds"] is True for row in proposals),
            "context_unknown": sum(row["context_in_bounds"] is None for row in proposals),
            "prior_read_verified": sum(row["proposal_targets_read"] is True for row in proposals),
            "unknown": sum(row["proposal_targets_read"] is None for row in proposals),
            "in_bounds_but_unread": sum(
                row["context_in_bounds"] is True and row["proposal_targets_read"] is False
                for row in proposals
            ),
        },
        "turns": output,
        "tool_latency": {
            **latency.evidence, "P8": latency.passed, "reason": latency.reason,
            "golden_p95_ms": golden,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=UUID, required=True)
    parser.add_argument("--since", required=True, help="Git commit SHA, used as a time cutoff")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--golden-baseline", type=Path, help="JSON receipt with tool_p95_ms")
    args = parser.parse_args()
    url = os.getenv("DRAMAFORGE_METRICS_DSN", "")
    if not url.startswith("postgresql+asyncpg://"):
        parser.error("Set DRAMAFORGE_METRICS_DSN to the authorized PostgreSQL reader DSN.")
    if not re.fullmatch(r"[0-9a-f]{7,40}", args.since) or not 1 <= args.limit <= 500:
        parser.error("Use a Git SHA and a limit from 1 to 500.")
    date = subprocess.check_output(
        ["git", "show", "-s", "--format=%cI", args.since], cwd=ROOT, text=True,
    ).strip()
    golden: dict[str, int] = {}
    if args.golden_baseline is not None:
        receipt = object_map(json.loads(args.golden_baseline.read_text(encoding="utf-8")))
        golden = {name: value
                  for name, raw in object_map(receipt.get("tool_p95_ms")).items()
                  if isinstance(name, str) and (value := nonnegative_int(raw)) is not None}
    findings = asyncio.run(
        report(url, args.project, datetime.fromisoformat(date), args.limit, golden),
    )
    print(json.dumps({"since": date, **findings}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
