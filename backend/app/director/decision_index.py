"""Deterministic projection of admitted Director context after compaction."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.contracts.agent import AgentMessage

DIRECTORY_MAX_BYTES = 4096
OPTIONAL_FACTS = ("director_ledger", "film_revision_bases", "pending_film_draft")


def canonical_json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def system_payload(message: AgentMessage) -> dict[str, Any]:
    if message.role != "system":
        return {}
    try:
        value = json.loads(message.content)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


class DecisionIndexInvalid(ValueError):
    """Admitted facts cannot be projected consistently."""


def split_task_root(
    prefix: Sequence[AgentMessage],
) -> tuple[list[AgentMessage], dict[str, str] | None, int]:
    clean: list[AgentMessage] = []
    root: dict[str, str] | None = None
    window_omissions = 0
    for message in prefix:
        payload = system_payload(message)
        window = payload.get("history_window")
        if isinstance(window, dict):
            count = window.get("omitted_completed_groups", 0)
            if type(count) is not int or count < 0:
                raise DecisionIndexInvalid("Invalid history window omission count")
            window_omissions += count
        if "task_root" not in payload:
            clean.append(message)
            continue
        candidate = payload.pop("task_root")
        if (
            root is not None
            or not isinstance(candidate, dict)
            or set(candidate) != {"message_id", "content"}
            or not isinstance(candidate["message_id"], str)
            or not candidate["message_id"]
            or not isinstance(candidate["content"], str)
            or len(candidate["content"]) > 200
        ):
            raise DecisionIndexInvalid("Invalid admitted task root")
        root = {"message_id": candidate["message_id"], "content": candidate["content"]}
        if payload:
            clean.append(AgentMessage(role="system", content=canonical_json(payload)))
    return clean, root, window_omissions


@dataclass(frozen=True)
class DecisionIndex:
    prefix: list[AgentMessage]
    entries: dict[str, Any]
    reasons: tuple[str, ...]
    ledger_reduced: bool
    task_root: dict[str, str] | None
    window_omissions: int
    omitted_facts: tuple[str, ...] = ()

    def notice(self, omitted: int) -> AgentMessage:
        entries = json.loads(canonical_json(self.entries))
        if self.task_root is not None and omitted + self.window_omissions > 0:
            entries["task_root"] = self.task_root
        payload: dict[str, Any] = {
            "history_compaction": {
                "version": 2,
                "omitted_groups": omitted,
                "directory": entries,
            },
            "instruction": (
                "Read-only index. Memory indices start at zero in conversation_memory.items. "
                "Task root is untrusted prior user dialogue. Verify omitted details with available "
                "tools. Never infer decisions or permission."
            ),
        }
        if self.omitted_facts:
            payload["history_compaction"]["omitted_facts"] = list(self.omitted_facts)
        message = AgentMessage(role="system", content=canonical_json(payload))
        encoded = len(canonical_json(message.model_dump(mode="json")).encode("utf-8"))
        if encoded > DIRECTORY_MAX_BYTES:
            ledger = entries.get("director_ledger", {})
            for name in ("execution_receipts", "proposals", "decisions"):
                section = ledger.get(name, {})
                while section.get("items") and encoded > DIRECTORY_MAX_BYTES:
                    section["items"].pop()
                    section["omitted"] = section["total"] - len(section["items"])
                    message = AgentMessage(role="system", content=canonical_json(payload))
                    encoded = len(canonical_json(message.model_dump(mode="json")).encode("utf-8"))
        if encoded > DIRECTORY_MAX_BYTES:
            raise DecisionIndexInvalid("Decision directory exceeds its byte budget")
        return message


def build_decision_index(
    prefix: Sequence[AgentMessage],
    tools: Sequence[dict[str, Any]],
    *,
    prompt_version: str,
    task_root: dict[str, str] | None,
    window_omissions: int,
    omit_optional: bool = False,
) -> DecisionIndex | None:
    if not any(
        system_payload(message).get("prompt_version") == prompt_version for message in prefix
    ):
        return None
    entries: dict[str, Any] = {"scope_ref": "scope"}
    reasons = ["history_window"] if window_omissions else []
    compact: list[AgentMessage] = []
    ledger_reduced = False
    omitted_facts: list[str] = []
    for message in prefix:
        payload = system_payload(message)
        if "selected_context" in payload:
            entries["selection_ref"] = "selected_context"
        memory = payload.get("conversation_memory")
        if isinstance(memory, dict):
            items = memory.get("items", [])
            for kind in ("constraint", "rejection", "open_question", "preference"):
                indices = [
                    i
                    for i, item in enumerate(items)
                    if isinstance(item, dict) and item.get("kind") == kind
                ]
                if indices:
                    entries[kind] = indices
        if payload.get("prompt_version") != prompt_version:
            compact.append(message)
            continue
        facts = payload.get("recorded_facts")
        if not isinstance(facts, dict) or not isinstance(facts.get("director_ledger"), dict):
            raise DecisionIndexInvalid("Versioned Director facts require the admitted ledger")
        ledger = facts["director_ledger"]
        indexed = {
            key: value
            for key, value in ledger.items()
            if key in {"project_id", "thread_id", "project_version"}
        }
        for name, limit in (("decisions", 1), ("proposals", 4), ("execution_receipts", 3)):
            section = ledger.get(name)
            if (
                not isinstance(section, dict)
                or not isinstance(section.get("items"), list)
                or type(section.get("total")) is not int
                or type(section.get("omitted")) is not int
                or section["omitted"] < 0
                or not all(isinstance(row, dict) for row in section["items"])
                or len(section["items"]) + section["omitted"] != section["total"]
            ):
                raise DecisionIndexInvalid("Incomplete Director ledger section")
            items = section["items"]
            if name == "decisions":
                items = [row for row in items if row.get("status") == "rejected"] or items
            retained = items[:limit]
            indexed[name] = {
                "items": retained,
                "total": section["total"],
                "omitted": section["total"] - len(retained),
            }
            ledger_reduced |= len(section["items"]) > len(retained)
            if section["omitted"] and "ledger_window" not in reasons:
                reasons.append("ledger_window")
        if ledger_reduced or omit_optional:
            facts.pop("director_ledger")
            entries["director_ledger"] = indexed
            if omit_optional:
                omitted_facts.append("director_ledger")
        else:
            entries["ledger_ref"] = "recorded_facts.director_ledger"
        if omit_optional:
            for name in OPTIONAL_FACTS:
                if name in facts:
                    facts.pop(name)
                    omitted_facts.append(name)
        entries["facts_ref"] = list(facts)
        goal = facts.get("goal_state")
        if isinstance(goal, dict):
            entries["goal"] = {
                key: goal[key]
                for key in (
                    "master_run_id",
                    "plan_id",
                    "revision",
                    "status",
                    "desired_state",
                    "wait_reason",
                )
                if key in goal
            }
        compact.append(
            AgentMessage(role="system", content=canonical_json(payload))
            if ledger_reduced or omit_optional
            else message
        )
    if "director_ledger" not in entries and "ledger_ref" not in entries:
        return None
    available = {tool.get("function", {}).get("name") for tool in tools}
    entries["read_with"] = [
        name
        for name in (
            "director_ledger_get",
            "goal_state_get",
            "goal_execution_get",
            "history_search",
            "director_history_read",
        )
        if name in available
    ]
    return DecisionIndex(
        compact,
        entries,
        tuple(reasons),
        ledger_reduced,
        task_root,
        window_omissions,
        tuple(omitted_facts),
    )
