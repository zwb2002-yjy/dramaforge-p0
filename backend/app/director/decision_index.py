"""Deterministic projection of admitted Director context after compaction."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from app.contracts.agent import AgentMessage

DIRECTORY_MAX_BYTES = 4096
OPTIONAL_FACTS = ("director_ledger", "film_revision_bases", "pending_film_draft")
_MEMORY_KINDS = (
    "constraint", "rejection", "open_question", "preference", "accepted_discussion", "suggestion",
)
# Metadata emitted by agent_facts._receipt_summary and _attempt_summary. Never
# copy an entire row: any new producer field needs an explicit projection decision.
_RECEIPT_IDS = (
    "artifact_id", "subtitle_artifact_id", "export_id", "script_document_id", "episode_id",
    "edit_session_id", "proposal_id", "node_run_id",
)
_RECEIPT_VERSIONS = ("episode_version", "timeline_version")
_RECEIPT_HASHES = ("content_hash", "subtitle_content_hash", "timeline_hash")
_CODE = re.compile(r"[a-zA-Z0-9_.:-]{1,120}")
_SHA256 = re.compile(r"[a-f0-9]{64}")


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
            or not 0 < len(candidate["message_id"]) <= 36
            or not isinstance(candidate["content"], str)
            or len(candidate["content"]) > 200
        ):
            raise DecisionIndexInvalid("Invalid admitted task root")
        root = {"message_id": candidate["message_id"], "content": candidate["content"]}
        if payload:
            clean.append(AgentMessage(role="system", content=canonical_json(payload)))
    return clean, root, window_omissions


def reduce_optional_facts(
    prefix: Sequence[AgentMessage], names: Sequence[str],
) -> tuple[list[AgentMessage], tuple[str, ...]]:
    """Only shed named optional blocks; leave other system messages and facts intact."""
    projected: list[AgentMessage] = []
    removed: set[str] = set()
    for message in prefix:
        payload = system_payload(message)
        facts = payload.get("recorded_facts")
        if isinstance(facts, dict) and (present := set(names).intersection(OPTIONAL_FACTS, facts)):
            for name in present:
                facts.pop(name)
            removed.update(present)
            message = message.model_copy(update={"content": canonical_json(payload)})
        projected.append(message)
    return projected, tuple(name for name in OPTIONAL_FACTS if name in removed)


def _uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _identities(row: dict[str, Any], names: Sequence[str]) -> dict[str, str]:
    return {name: value for name in names if (value := _uuid(row.get(name))) is not None}


def _numbers(row: dict[str, Any], names: Sequence[str]) -> dict[str, int]:
    return {
        name: row[name] for name in names
        if type(row.get(name)) is int and 0 <= row[name] <= 2**63 - 1
    }


def _codes(row: dict[str, Any], names: Sequence[str]) -> dict[str, str]:
    return {
        name: value for name in names
        if isinstance(value := row.get(name), str) and _CODE.fullmatch(value)
    }


def _proposal(row: dict[str, Any]) -> dict[str, Any]:
    projection: dict[str, Any] = {
        **_identities(row, ("proposal_id", "item_id")),
        **_codes(row, ("command", "status")),
        **_numbers(row, ("expected_target_version",)),
    }
    if "expected_target_version" in row and row["expected_target_version"] is None:
        projection["expected_target_version"] = None
    return projection


def _execution_receipt(row: dict[str, Any]) -> dict[str, Any]:
    projection: dict[str, Any] = {
        **_identities(row, ("attempt_id", "node_run_id", "master_run_id", "plan_id")),
        **_numbers(row, ("revision", "plan_revision", "control_epoch")),
        **_codes(row, ("action", "status", "error_code")),
    }
    if type(row.get("unresolved_external")) is bool:
        projection["unresolved_external"] = row["unresolved_external"]
    raw = row.get("receipt")
    if isinstance(raw, dict):
        receipt: dict[str, Any] = {
            **_identities(raw, _RECEIPT_IDS),
            **_numbers(raw, _RECEIPT_VERSIONS),
            **{
                name: value for name in _RECEIPT_HASHES
                if isinstance(value := raw.get(name), str) and _SHA256.fullmatch(value)
            },
        }
        for name in ("shot_ids", "scene_ids"):
            if isinstance(values := raw.get(name), list):
                receipt[name] = [key for value in values[:8] if (key := _uuid(value)) is not None]
                omitted = raw.get(f"{name}_omitted", 0)
                if type(omitted) is not int or omitted < 0:
                    omitted = 0
                receipt[f"{name}_omitted"] = omitted + len(values) - len(receipt[name])
        if receipt:
            projection["receipt"] = receipt
    return projection


@dataclass(frozen=True)
class DecisionIndex:
    prefix: list[AgentMessage]
    entries: dict[str, Any]
    reasons: tuple[str, ...]
    ledger_reduced: bool
    task_root: dict[str, str] | None
    window_omissions: int
    omitted_facts: tuple[str, ...] = ()

    def without_optional_facts(self, names: Sequence[str]) -> DecisionIndex:
        prefix, removed = reduce_optional_facts(self.prefix, names)
        refs = [name for name in self.entries["facts_ref"] if name not in removed]
        return replace(
            self, prefix=prefix, entries={**self.entries, "facts_ref": refs},
            omitted_facts=(*self.omitted_facts, *removed),
        )

    def notice(self, omitted: int) -> AgentMessage:
        if omitted + self.window_omissions <= 0:
            raise DecisionIndexInvalid("Decision directory requires omitted history")
        entries = json.loads(canonical_json(self.entries))
        if self.task_root is not None:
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

        def render() -> tuple[AgentMessage, bool]:
            message = AgentMessage(role="system", content=canonical_json(payload))
            return message, len(canonical_json(message.model_dump(mode="json")).encode(
                "utf-8",
            )) <= DIRECTORY_MAX_BYTES

        message, fits = render()
        if fits:
            return message
        ledger = entries.get("director_ledger", {})
        receipts = ledger.get("execution_receipts", {}).get("items", [])
        # Strip bulky collections and secondary metadata before dropping any row.
        # Keep the recorded state, attempt identity, and scalar product evidence.
        for row in reversed(receipts):
            receipt = row.get("receipt", {})
            for name in ("shot_ids", "scene_ids"):
                if name in receipt:
                    count = len(receipt.pop(name)) + receipt.get(f"{name}_omitted", 0)
                    receipt[f"{name}_omitted"] = count
            for name in ("master_run_id", "plan_id", "control_epoch", "action"):
                row.pop(name, None)
            message, fits = render()
            if fits:
                return message
        # Older rows can still identify their products without duplicating integrity hashes.
        # The newest row keeps its hashes alongside the product IDs and versions.
        for row in reversed(receipts[1:]):
            receipt = row.get("receipt", {})
            for name in _RECEIPT_HASHES:
                receipt.pop(name, None)
            message, fits = render()
            if fits:
                return message
        # Keep the newest receipt even if all older receipts and other rows must go.
        for name, retain in (("execution_receipts", 1), ("proposals", 1), ("decisions", 0),
                             ("proposals", 0)):
            section = ledger.get(name)
            if section is None:
                continue
            while len(section["items"]) > retain:
                section["items"].pop()
                section["omitted"] = section["total"] - len(section["items"])
                message, fits = render()
                if fits:
                    return message
        raise DecisionIndexInvalid("Decision directory exceeds its byte budget")


def build_decision_index(
    prefix: Sequence[AgentMessage],
    tools: Sequence[dict[str, Any]],
    *,
    prompt_version: str,
    task_root: dict[str, str] | None,
    window_omissions: int,
) -> DecisionIndex | None:
    versioned_facts = [
        payload for message in prefix
        if (payload := system_payload(message)).get("prompt_version") == prompt_version
        and "recorded_facts" in payload
    ]
    if not versioned_facts:
        return None
    if len(versioned_facts) != 1:
        raise DecisionIndexInvalid("Multiple versioned Director facts blocks")
    entries: dict[str, Any] = {"scope_ref": "scope"}
    reasons = ["history_window"] if window_omissions else []
    for message in prefix:
        payload = system_payload(message)
        if "selected_context" in payload:
            entries["selection_ref"] = "selected_context"
        memory = payload.get("conversation_memory")
        if isinstance(memory, dict) and isinstance(items := memory.get("items"), list):
            for kind in _MEMORY_KINDS:
                indices = [
                    i for i, item in enumerate(items)
                    if isinstance(item, dict) and item.get("kind") == kind
                ]
                if indices:
                    entries[kind] = indices

    facts = versioned_facts[0]["recorded_facts"]
    if not isinstance(facts, dict):
        raise DecisionIndexInvalid("Invalid versioned Director facts")
    ledger = facts.get("director_ledger")
    if "director_ledger" in facts and not isinstance(ledger, dict):
        raise DecisionIndexInvalid("Invalid Director ledger")
    ledger_reduced = False
    if isinstance(ledger, dict):
        indexed: dict[str, Any] = {
            **_identities(ledger, ("project_id", "thread_id")),
            **_numbers(ledger, ("project_version",)),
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
            if name == "execution_receipts":
                proofs = [_execution_receipt(row) for row in items]
                projected = [row for row in proofs if "attempt_id" in row and "status" in row]
            else:
                projected = [_proposal(row) for row in items]
                projected = [row for row in projected if {"item_id", "status"} <= row.keys()]
                if name == "proposals":
                    projected = [
                        row for row in projected if row["status"] == "pending"
                        and {"proposal_id", "command", "expected_target_version"} <= row.keys()
                    ]
                else:
                    rejected = [row for row in projected if row["status"] == "rejected"]
                    projected = rejected or projected
            retained = projected[:limit]
            indexed[name] = {
                "items": retained,
                "total": section["total"],
                "omitted": section["total"] - len(retained),
            }
            ledger_reduced |= retained != items
            if section["omitted"] and "ledger_window" not in reasons:
                reasons.append("ledger_window")
        entries["director_ledger"] = indexed

    compact, removed = reduce_optional_facts(prefix, ("director_ledger",))
    entries["facts_ref"] = [
        name for name in (
            "project_intent", "confirmed_direction", "goal_state", "pending_film_basis",
            "film_revision_bases", "pending_film_draft",
        ) if name in facts
    ]
    if isinstance(goal := facts.get("goal_state"), dict):
        entries["goal"] = {
            **_identities(goal, ("master_run_id", "plan_id")),
            **_numbers(goal, ("revision", "control_epoch")),
            **_codes(goal, ("status", "desired_state", "wait_reason")),
        }
    available = {
        tool_name for tool in tools if isinstance(spec := tool.get("function"), dict)
        and isinstance(tool_name := spec.get("name"), str)
    }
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
        removed,
    )
