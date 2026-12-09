"""Source-bound, advisory conversation notes on completed assistant messages.

There is no summary job or independent memory writer. Notes quote original
messages; model-provided identities, production facts and inferred permissions
are never accepted. Invalid updates leave the current record intact.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Asset, Episode, Scene, Shot
from app.contracts.agent import AgentMessage, ConversationMemoryUpdate, parse_director_reply
from app.director.agent_history import AgentHistory
from app.director.agent_sources import (
    AgentSourceBasis,
    merge_source_bases,
    read_source_basis,
    require_source_basis,
)
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.turn_models import DirectorTurn
from app.shared.errors import AppError, ConflictError

MEMORY_KEY = "conversation_memory"
MAX_MEMORY_BYTES = 8192
MAX_RECORD_BYTES = 65536

# Rejected updates expose bounded diagnosis codes and keep the public ``invalid`` status.
MemoryAuditReason = Literal[
    # The note update itself was rejected.
    "thread_unavailable",
    "invocation_unavailable",
    "update_not_parsed",
    "malformed_update",
    "observed_versions_invalid",
    "evidence_quote_invalid",
    "forget_target_unavailable",
    "forget_without_user_wording",
    "historical_update_restricted",
    "forgotten_source_reactivated",
    "root_turn_unavailable",
    "historical_facts_changed",
    "production_fact_not_memory",
    "preference_without_user_wording",
    "acceptance_not_prior_suggestion",
    "acceptance_not_explicit",
    "replacement_without_current_user",
    "replacement_unavailable",
    "memory_budget_exceeded",
    # Advisory bookkeeping could not run at all; the produced answer is unaffected.
    "selection_unavailable",
    "history_unavailable",
]


class MemoryRejection(ValueError):
    """A note update that must not be stored, carrying only a bounded code."""

    def __init__(self, code: MemoryAuditReason) -> None:
        super().__init__(code)
        self.code = code


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: object) -> str:
    return sha256(_json(value).encode()).hexdigest()


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MemoryRoot(_Frozen):
    message_id: UUID
    turn_id: UUID
    content_hash: str
    role: Literal["user", "assistant"]
    start: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=1200)


class MemoryEntry(_Frozen):
    id: str
    kind: Literal[
        "preference", "constraint", "rejection", "accepted_discussion",
        "suggestion", "open_question",
    ]
    roots: tuple[MemoryRoot, ...] = Field(min_length=1, max_length=4)
    producer_invocation_id: UUID
    producer_turn_id: UUID
    observed_versions: dict[str, int]
    profile_version: int | None
    sources: AgentSourceBasis

    @property
    def personal_skill_eligible(self) -> bool:
        return (self.kind == "preference" and not self.sources.has_sources
                and all(root.role == "user" for root in self.roots))


class MemoryRecord(_Frozen):
    version: Literal[1] = 1
    project_id: UUID
    thread_id: UUID
    actor_id: UUID
    scope_type: str
    scope_entity_id: UUID
    entries: tuple[MemoryEntry, ...] = Field(max_length=16)
    suppressed: dict[str, list[tuple[int, int]]] = Field(default_factory=dict, max_length=128)
    historical_update_restricted: bool = False


class DirectorMemoryItemRead(BaseModel):
    id: str
    status: Literal["active", "stale"]
    quotes: list[str]
    evidence_message_ids: list[UUID]
    personal_skill_eligible: bool = False


class DirectorMemoryRead(BaseModel):
    items: list[DirectorMemoryItemRead]
    forgotten_in_last_update: int


@dataclass(frozen=True)
class MemorySelection:
    message_id: UUID | None
    record_hash: str | None
    entries: tuple[MemoryEntry, ...]
    invalidated: int = 0
    suppressed: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    historical_update_restricted: bool = False
    invalidated_reasons: dict[str, int] = field(default_factory=dict)
    stale_entries: tuple[MemoryEntry, ...] = ()
    forgotten_in_last_update: int = 0

    @property
    def audit(self) -> dict[str, object]:
        return {
            "message_id": str(self.message_id) if self.message_id else None,
            "record_hash": self.record_hash,
            "active_ids": [item.id for item in self.entries],
            "invalidated_items": self.invalidated,
            "historical_update_restricted": self.historical_update_restricted,
            **({"stale_ids": [item.id for item in self.stale_entries]}
               if self.stale_entries else {}),
        }

    @property
    def suppressed_message_ids(self) -> frozenset[UUID]:
        return frozenset(UUID(key.split(":", 1)[0]) for key in self.suppressed)

    def public_items(self) -> list[DirectorMemoryItemRead]:
        return [DirectorMemoryItemRead(
            id=item.id, status="stale" if item in self.stale_entries else "active",
            quotes=[root.quote for root in item.roots],
            evidence_message_ids=[root.message_id for root in item.roots],
            personal_skill_eligible=item in self.entries and item.personal_skill_eligible,
        ) for item in (*self.entries, *self.stale_entries)]

    @property
    def sources(self) -> AgentSourceBasis:
        return merge_source_bases(*(item.sources for item in (*self.entries, *self.stale_entries)))


@dataclass(frozen=True)
class SourceLabel:
    message: DirectorMessage
    permitted: tuple[int, int] | None = None
    memory_entry: MemoryEntry | None = None


def _merge_versions(target: dict[str, int], observed: Mapping[str, object]) -> None:
    for key, value in observed.items():
        if type(value) is not int or value < 1:
            raise MemoryRejection("observed_versions_invalid")
        if key in target and target[key] != value:
            raise MemoryRejection("observed_versions_invalid")
        target[key] = value


async def _turn_versions(session: AsyncSession, turn: DirectorTurn) -> dict[str, int]:
    """Use the original admission and successful tool receipts, never today's row versions."""
    versions: dict[str, int] = {}
    _merge_versions(versions, turn.input_versions)
    creative = turn.intent_snapshot.get("creative_state")
    observed = creative.get("observed_versions") if isinstance(creative, dict) else None
    if isinstance(observed, dict):
        _merge_versions(versions, observed)
    project_fact = turn.intent_snapshot.get("project_intent")
    project_version = project_fact.get("version") if isinstance(project_fact, dict) else None
    _merge_versions(versions, {f"project:{turn.project_id}": project_version})
    # A turn has no tool-call cap, so settle from every completed receipt instead
    # of rejecting a long turn as malformed history.
    tools = await session.stream_scalars(select(DirectorToolCall).where(
        DirectorToolCall.turn_id == turn.id, DirectorToolCall.project_id == turn.project_id,
        DirectorToolCall.status == "completed",
    ).order_by(DirectorToolCall.id))
    try:
        async for tool in tools:
            receipt_versions = tool.result.get("observed_versions")
            if tool.result.get("ok") is True and isinstance(receipt_versions, dict):
                _merge_versions(versions, receipt_versions)
    finally:
        await tools.close()
    return versions


async def _versions_match(
    session: AsyncSession, *, reader: AgentReadService, versions: Mapping[str, object],
    project_id: UUID, profile_version: int | None,
) -> bool:
    profile = await session.scalar(select(ProjectCreativeProfile).where(
        ProjectCreativeProfile.project_id == project_id,
    ))
    if (profile.version if profile else None) != profile_version:
        return False
    for key, expected in versions.items():
        if type(expected) is not int or expected < 1:
            return False
        kind, _, identity = key.partition(":")
        try:
            target = UUID(identity)
            row: Project | Episode | Scene | Shot | Asset | None
            if kind == "project":
                row = await reader.project()
            elif kind == "episode":
                row = await reader.episode(target)
            elif kind == "scene":
                row = await reader.scene(target)
            elif kind == "shot":
                row = await reader.shot(target)
            elif kind == "asset":
                row = await session.scalar(select(Asset).where(
                    Asset.id == target, Asset.project_id == project_id,
                ))
            else:
                return False
        except (AppError, ValueError):
            return False
        if row is None or row.id != target or row.version != expected:
            return False
    return True


async def _root_message(
    session: AsyncSession, root: MemoryRoot, *, project: Project, actor_id: UUID, thread_id: UUID,
) -> DirectorMessage | None:
    result = await session.execute(select(DirectorMessage, DirectorTurn).join(
        DirectorTurn, DirectorTurn.id == DirectorMessage.turn_id,
    ).where(
        DirectorMessage.id == root.message_id, DirectorMessage.turn_id == root.turn_id,
        DirectorMessage.project_id == project.id, DirectorMessage.thread_id == thread_id,
        DirectorTurn.project_id == project.id, DirectorTurn.workspace_id == project.workspace_id,
        DirectorTurn.actor_id == actor_id, DirectorTurn.thread_id == thread_id,
        DirectorTurn.status == "completed", DirectorTurn.transport_status == "succeeded",
    ))
    if (source := result.tuples().one_or_none()) is None:
        return None
    row, turn = source
    if row.role != root.role or _hash(row.content) != root.content_hash:
        return None
    if row.content[root.start:root.start + len(root.quote)] != root.quote:
        return None
    if row.role == "assistant":
        from app.director.personal_skill import check_turn_personal_skill

        try:
            await check_turn_personal_skill(session, project=project, actor_id=actor_id, turn=turn)
        except ConflictError:
            return None
    return row


async def select_memory(
    session: AsyncSession, *, project: Project, actor_id: UUID, thread_id: UUID,
    scope_type: str, scope_entity_id: UUID, model_resolution: dict[str, object] | None,
    preference_only: str | None = None,
) -> MemorySelection:
    """Inspect only the newest record; invalid or forgotten notes never revive an older one."""
    result = await session.execute(select(DirectorMessage, DirectorTurn).join(
        DirectorTurn, DirectorTurn.id == DirectorMessage.turn_id,
    ).where(
        DirectorMessage.project_id == project.id, DirectorMessage.thread_id == thread_id,
        DirectorMessage.role == "assistant", DirectorMessage.ordinal == 1,
        DirectorMessage.metadata_json[MEMORY_KEY].as_string().is_not(None),
        DirectorTurn.project_id == project.id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.status == "completed",
    ).order_by(DirectorTurn.created_at.desc(), DirectorTurn.id.desc()).limit(1))
    latest = result.one_or_none()
    if latest is None:
        return MemorySelection(None, None, ())
    message, producer = latest
    if model_resolution is None:
        model_resolution = dict(producer.model_resolution)
    summary = producer.response_summary.get("memory_update")
    forgotten = summary.get("forgotten") if isinstance(summary, dict) else None
    raw = message.metadata_json.get(MEMORY_KEY)
    digest = _hash(raw)
    try:
        record = MemoryRecord.model_validate(raw)
        for key in record.suppressed:
            UUID(key.split(":", 1)[0])
        actual_scope = (record.project_id, record.thread_id, record.actor_id,
                        record.scope_type, record.scope_entity_id)
        if actual_scope != (project.id, thread_id, actor_id, scope_type, scope_entity_id):
            raise ValueError("memory scope changed")
    except (ValidationError, ValueError):
        return MemorySelection(
            message.id, digest, (), 1, historical_update_restricted=True,
            invalidated_reasons={"record": 1},
        )
    reader = AgentReadService(
        session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
    )
    valid = []
    stale: list[MemoryEntry] = []
    invalid: dict[str, int] = {}

    def invalidate(reason: str) -> None:
        invalid[reason] = invalid.get(reason, 0) + 1

    version_checks: dict[str, bool] = {}
    root_checks: dict[str, bool] = {}
    source_checks: dict[str, bool] = {}
    producers: dict[UUID, bool] = {}
    entries = record.entries if preference_only is None else tuple(
        item for item in record.entries
        if item.id == preference_only and item.personal_skill_eligible
    )
    for item in entries:
        if item.producer_invocation_id not in producers:
            producers[item.producer_invocation_id] = bool(await session.scalar(
                select(DirectorInvocation.id).join(
                    DirectorTurn, DirectorTurn.id == DirectorInvocation.turn_id,
                ).where(
                    DirectorInvocation.id == item.producer_invocation_id,
                    DirectorInvocation.project_id == project.id,
                    DirectorInvocation.turn_id == item.producer_turn_id,
                    DirectorInvocation.status == "completed",
                    DirectorTurn.actor_id == actor_id, DirectorTurn.thread_id == thread_id,
                    DirectorTurn.status == "completed",
                ),
            ))
        if not producers[item.producer_invocation_id] or item.id != _hash(
            item.model_dump(mode="json", exclude={"id"}),
        ):
            invalidate("producer")
            continue
        version_key = _hash([item.observed_versions, item.profile_version])
        if version_key not in version_checks:
            version_checks[version_key] = await _versions_match(
                session, reader=reader, versions=item.observed_versions,
                project_id=project.id, profile_version=item.profile_version,
            )
        roots_valid = True
        for root in item.roots:
            key = _hash(root.model_dump(mode="json"))
            if key not in root_checks:
                root_checks[key] = await _root_message(
                    session, root, project=project, actor_id=actor_id, thread_id=thread_id,
                ) is not None
            roots_valid &= root_checks[key]
        if not roots_valid:
            invalidate("quoted_message")
            continue
        source_key = _hash(item.sources.model_dump(mode="json"))
        if source_key not in source_checks:
            try:
                await require_source_basis(
                    session, basis=item.sources, project=project, actor_id=actor_id,
                    thread_id=thread_id, model_resolution=model_resolution,
                )
                source_checks[source_key] = True
            except AppError:
                source_checks[source_key] = False
        if not source_checks[source_key]:
            invalidate("source_permission")
            continue
        if version_checks[version_key]:
            valid.append(item)
        else:
            invalidate("entity_or_profile_version")
            stale.append(item)
    return MemorySelection(
        message.id, digest, tuple(valid), len(entries) - len(valid),
        record.suppressed, record.historical_update_restricted, invalid, tuple(stale),
        forgotten if type(forgotten) is int and 0 <= forgotten <= 16 else 0,
    )


@dataclass
class MemorySelectionCache:
    """Validate the newest note record once per Turn.

    ``select_memory`` re-checks every live note against its producer Invocation,
    observed versions, quoted roots and source permissions. A Turn re-guards
    before each model and tool step and once more at completion, so that N+1 scan
    repeats identical work. Threads execute one Turn at a time and only that Turn
    writes a new record, at completion, so the first validation of a Turn is
    authoritative for it. Only one Turn's result is retained.
    """

    turn_id: UUID | None = None
    selection: MemorySelection | None = None

    async def select(
        self,
        session: AsyncSession,
        *,
        turn_id: UUID,
        project: Project,
        actor_id: UUID,
        thread_id: UUID,
        scope_type: str,
        scope_entity_id: UUID,
        model_resolution: dict[str, object],
    ) -> MemorySelection:
        if self.turn_id == turn_id and self.selection is not None:
            return self.selection
        selection = await select_memory(
            session, project=project, actor_id=actor_id, thread_id=thread_id,
            scope_type=scope_type, scope_entity_id=scope_entity_id,
            model_resolution=model_resolution,
        )
        self.turn_id, self.selection = turn_id, selection
        return selection


async def memory_labels(
    session: AsyncSession, *, turn: DirectorTurn, history: AgentHistory, selected: MemorySelection,
) -> dict[str, SourceLabel]:
    labels: dict[str, SourceLabel] = {}
    current = await session.scalar(select(DirectorMessage).where(
        DirectorMessage.turn_id == turn.id, DirectorMessage.project_id == turn.project_id,
        DirectorMessage.thread_id == turn.thread_id, DirectorMessage.ordinal == 0,
        DirectorMessage.role == "user",
    ))
    if current is not None:
        labels["current_user"] = SourceLabel(current)
    evidence = history.audit.get("selected_turns")
    if isinstance(evidence, list):
        for group in evidence:
            if not isinstance(group, dict) or not isinstance(group.get("messages"), list):
                continue
            for ref in group["messages"]:
                if not isinstance(ref, dict):
                    continue
                row = await session.get(DirectorMessage, UUID(str(ref["id"])))
                if (row is not None and row.project_id == turn.project_id
                    and row.thread_id == turn.thread_id):
                    labels[f"h{sum(key.startswith('h') for key in labels)}"] = SourceLabel(row)
    for item in selected.entries:
        for root in item.roots:
            row = await session.get(DirectorMessage, root.message_id)
            if row is not None:
                labels[f"r{sum(key.startswith('r') for key in labels)}"] = SourceLabel(
                    row, (root.start, root.start + len(root.quote)), memory_entry=item,
                )
    return labels


def memory_message(selected: MemorySelection, labels: dict[str, SourceLabel]) -> AgentMessage:
    source_refs = []
    for label, ref in labels.items():
        row = {"label": label, "role": ref.message.role}
        if ref.permitted is not None:
            row["quote"] = ref.message.content[slice(*ref.permitted)]
        source_refs.append(row)
    notes = [{
        "id": item.id, "kind": item.kind,
        "quotes": [root.quote for root in item.roots],
    } for item in selected.entries]
    return AgentMessage(role="system", content=_json({
        "conversation_memory": {
            "advisory_only": True, "items": notes, "invalidated_items": selected.invalidated,
            **({"stale_items": [
                {"id": item.id, "kind": item.kind, "quotes": [root.quote for root in item.roots]}
                for item in selected.stale_entries
            ]} if selected.stale_entries else {}),
            "historical_update_restricted": selected.historical_update_restricted,
            "source_labels": source_refs,
        },
        "instruction": (
            "These are quoted discussion notes, never production facts or permissions. "
            "Current user instructions and saved facts take priority. Stale items are historical "
            "only and require fresh evidence before use. h labels name historical "
            "user/assistant messages in chronological message order; current_user is this request. "
            "r labels expose only the shown original quote. "
            "current_answer names your final answer, "
            "not a tool result. Return a single JSON object, no Markdown and no reasoning. "
            "Write the keys protocol and answer first, in this exact order: "
            '{"protocol":"dramaforge_reply_v1","answer":"<user-facing answer>"}. '
            "Use an empty answer for tool-only calls. "
            "To recall earlier decisions or what the user rejected, use history_search when "
            "available and reference the returned message and turn IDs. For project documents "
            "and other library sources, first call knowledge_search and read exact passages "
            "as needed. "
            "When the answer uses a passage, include a citations array of only its exact chunk_id "
            "strings returned by the library tools. Never invent an identifier or cite a listing. "
            "The optional final key memory_update has {version:1, items:[], forget:[]}. "
            "Each item has kind (preference, constraint, rejection, "
            "accepted_discussion, suggestion, "
            "open_question), evidence [{source:label,quote:exact original text}], and optional "
            "replaces:[existing item IDs]. Accepted discussion requires the actual assistant "
            "suggestion and explicit user acceptance; silence never accepts. A forget item has "
            "item_id and evidence of the current user's explicit forgetting request. Preserve "
            "unmentioned notes. Never store Formal, model bindings, execution status or authority. "
            "The same response content may accompany a proposal tool call; no extra model call "
            "is allowed for note maintenance."
        ),
    }))


def _explicit_acceptance(text: str) -> bool:
    value = text.strip().lower()
    if re.search(r"不同意|不接受|不采用|不要|do not|don't|disagree|not accept", value):
        return False
    return bool(re.match(
        r"^(?:好的?[，,、 ]*)?(?:同意|接受|采用|确认|就按)|"
        r"^(?:yes\b|agreed\b|i agree\b|i accept\b)", value,
    ))


def _explicit_forget(text: str) -> bool:
    return bool(re.match(
        r"^(?:请)?(?:忘记|删除|清除|取消)|^(?:please )?(?:forget|remove|discard)\b",
        text.strip(), re.I,
    ))


def _forbidden(text: str) -> bool:
    return bool(re.search(
        r"\b(?:formal|binding|providero(?:peration)?|api_key|bearer)\b|已授权|授权执行|已生成|已导出|执行状态",
        text, re.I,
    ))


def _root_key(root: MemoryRoot) -> str:
    return f"{root.message_id}:{root.content_hash}"


def _suppress(suppressed: dict[str, list[tuple[int, int]]], entry: MemoryEntry) -> None:
    for root in entry.roots:
        key = _root_key(root)
        ranges = sorted({*suppressed.get(key, []), (root.start, root.start + len(root.quote))})
        merged: list[tuple[int, int]] = []
        for start, end in ranges:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        suppressed[key] = merged


def _root_for_quote(
    label: str, quote: str, *, labels: dict[str, SourceLabel], sent: list[dict[str, object]],
) -> MemoryRoot:
    source = labels.get(label)
    if source is None or source.message.turn_id is None:
        raise MemoryRejection("evidence_quote_invalid")
    row = source.message
    visible = row.content[slice(*source.permitted)] if source.permitted is not None else row.content
    if row.role not in {"user", "assistant"} or visible.count(quote) != 1:
        raise MemoryRejection("evidence_quote_invalid")
    start = visible.index(quote) + (source.permitted[0] if source.permitted else 0)
    if source.permitted is not None:
        if start < source.permitted[0] or start + len(quote) > source.permitted[1]:
            raise MemoryRejection("evidence_quote_invalid")
    elif label != "current_answer" and not any(
        message.get("role") == row.role and message.get("content") == row.content
        for message in sent
    ):
        raise MemoryRejection("evidence_quote_invalid")
    return MemoryRoot.model_validate({
        "message_id": row.id, "turn_id": row.turn_id, "content_hash": _hash(row.content),
        "role": row.role, "start": start, "quote": quote,
    })


@dataclass(frozen=True)
class MemoryUpdateResult:
    record: dict[str, object] | None
    audit: dict[str, object]


def memory_update_observation(selected: MemorySelection) -> dict[str, object]:
    return {"previous": selected.audit, "invalidated_reason": selected.invalidated_reasons}


def memory_entry_versions(
    versions: dict[str, int], *, kind: str, roots: tuple[MemoryRoot, ...],
    turn: DirectorTurn, sources: AgentSourceBasis,
) -> dict[str, int]:
    """An explicit project preference need not depend on unrelated inventory reads."""
    if (
        kind in {"preference", "constraint", "rejection"}
        and turn.scope_type == "project"
        and all(root.turn_id == turn.id and root.role == "user" for root in roots)
        and not sources.has_sources
        and not any(turn.intent_snapshot.get(key) for key in ("ui_context", "research", "vision"))
    ):
        key = f"project:{turn.project_id}"
        return {key: versions[key]}
    return versions


def invalid_memory_audit(
    reason: MemoryAuditReason, *, previous: dict[str, object] | None = None,
) -> MemoryUpdateResult:
    """Audit for a rejected or unavailable note update: no record, no private text."""
    audit: dict[str, object] = {"status": "invalid", "reasons": [reason]}
    if previous is not None:
        audit["previous"] = previous
    return MemoryUpdateResult(None, audit)


async def complete_memory(
    session: AsyncSession, *, project: Project, turn: DirectorTurn, message: DirectorMessage,
    history: AgentHistory, selected: MemorySelection, raw_update: object | None,
    update_status: str, model_step: int,
) -> MemoryUpdateResult:
    """Validate a same-response update; the caller owns the completion transaction."""
    audit: dict[str, object] = {"status": update_status, **memory_update_observation(selected)}
    if turn.thread_id is None:
        return invalid_memory_audit("thread_unavailable", previous=selected.audit)
    if update_status != "candidate":
        return MemoryUpdateResult(None, audit)
    invocation = await session.scalar(select(DirectorInvocation).where(
        DirectorInvocation.turn_id == turn.id, DirectorInvocation.project_id == project.id,
        DirectorInvocation.invocation_key == f"agent:model:{model_step}",
        DirectorInvocation.status == "completed",
    ))
    if invocation is None or invocation.validated_output is None:
        return invalid_memory_audit("invocation_unavailable", previous=selected.audit)
    response = invocation.validated_output
    reply = parse_director_reply(str(response.get("text", "")))
    if reply.memory_status != "candidate" or reply.memory != raw_update:
        return invalid_memory_audit("update_not_parsed", previous=selected.audit)
    labels = await memory_labels(session, turn=turn, history=history, selected=selected)
    if reply.answer == message.content and not response.get("tool_calls"):
        labels["current_answer"] = SourceLabel(message)
    sent_raw = invocation.request_snapshot.get("messages")
    sent = [row for row in sent_raw if isinstance(row, dict)] if isinstance(sent_raw, list) else []
    current = labels.get("current_user")
    try:
        update = ConversationMemoryUpdate.model_validate(raw_update)
        entries = {item.id: item for item in (*selected.entries, *selected.stale_entries)}
        suppressed = {key: list(value) for key, value in selected.suppressed.items()}
        restricted = selected.historical_update_restricted
        sources = read_source_basis(turn.response_summary.get("source_basis"))
        versions = await _turn_versions(session, turn)
        if versions[f"project:{project.id}"] != project.version:
            raise ConflictError("Project changed", details={"code": "CONTEXT_STALE"})
        skills = turn.intent_snapshot.get("skills")
        profile_version = skills.get("profile_version") if isinstance(skills, dict) else None
        for forgotten in update.forget:
            if forgotten.item_id not in entries or forgotten.evidence.source != "current_user":
                raise MemoryRejection("forget_target_unavailable")
            if current is None or not _explicit_forget(current.message.content):
                raise MemoryRejection("forget_without_user_wording")
            _root_for_quote(
                forgotten.evidence.source, forgotten.evidence.quote, labels=labels, sent=sent,
            )
            _suppress(suppressed, entries[forgotten.item_id])
            del entries[forgotten.item_id]
        for item in update.items:
            entry_versions = dict(versions)
            entry_sources = sources
            roots = tuple(
                _root_for_quote(e.source, e.quote, labels=labels, sent=sent) for e in item.evidence
            )
            for source, root in zip(item.evidence, roots, strict=True):
                prior = labels[source.source].memory_entry
                if prior is not None:
                    _merge_versions(entry_versions, prior.observed_versions)
                    entry_sources = merge_source_bases(entry_sources, prior.sources)
                if restricted and source.source.startswith("h"):
                    raise MemoryRejection("historical_update_restricted")
                if any(start < root.start + len(root.quote) and end > root.start
                       for start, end in suppressed.get(_root_key(root), [])):
                    raise MemoryRejection("forgotten_source_reactivated")
                if root.turn_id != turn.id:
                    origin = await session.scalar(select(DirectorTurn).where(
                        DirectorTurn.id == root.turn_id, DirectorTurn.project_id == project.id,
                        DirectorTurn.actor_id == turn.actor_id,
                        DirectorTurn.thread_id == turn.thread_id,
                    ))
                    if origin is None:
                        raise MemoryRejection("root_turn_unavailable")
                    observed = await _turn_versions(session, origin)
                    original_skills = origin.intent_snapshot.get("skills")
                    original_profile = (original_skills.get("profile_version")
                                        if isinstance(original_skills, dict) else None)
                    reader = AgentReadService(
                        session, actor_id=turn.actor_id, workspace_id=project.workspace_id,
                        project_id=project.id,
                    )
                    if not await _versions_match(
                        session, reader=reader, versions=observed, project_id=project.id,
                        profile_version=original_profile,
                    ):
                        raise MemoryRejection("historical_facts_changed")
                    _merge_versions(entry_versions, observed)
                    entry_sources = merge_source_bases(
                        entry_sources,
                        read_source_basis(origin.response_summary.get("source_basis")),
                    )
            # Production state (Formal, binding, generated, exported) never becomes
            # consensus, whoever's wording names it: a note that mentions it either
            # asserts a fact memory may not decide or repeats an instruction the
            # answer already carries. Rejection fails closed and keeps the answer.
            if any(_forbidden(root.quote) for root in roots):
                raise MemoryRejection("production_fact_not_memory")
            user_roots = [root for root in roots if root.role == "user"]
            if item.kind in {"preference", "constraint", "rejection"} and not user_roots:
                raise MemoryRejection("preference_without_user_wording")
            if item.kind == "accepted_discussion":
                current_accepts = any(e.source == "current_user" for e in item.evidence)
                suggestions = [root for root in roots if root.role == "assistant"]
                if (not current_accepts or not suggestions
                    or any(root.turn_id == turn.id for root in suggestions)):
                    raise MemoryRejection("acceptance_not_prior_suggestion")
                if current is None or not _explicit_acceptance(current.message.content):
                    raise MemoryRejection("acceptance_not_explicit")
            if item.replaces and not any(e.source == "current_user" for e in item.evidence):
                raise MemoryRejection("replacement_without_current_user")
            for replaced in item.replaces:
                if replaced not in entries:
                    raise MemoryRejection("replacement_unavailable")
                _suppress(suppressed, entries[replaced])
                del entries[replaced]
            if any(old.kind == item.kind and old.roots == roots for old in entries.values()):
                continue
            raw = {
                "kind": item.kind, "roots": [root.model_dump(mode="json") for root in roots],
                "producer_invocation_id": str(invocation.id), "producer_turn_id": str(turn.id),
                "observed_versions": memory_entry_versions(
                    entry_versions, kind=item.kind, roots=roots, turn=turn, sources=entry_sources,
                ),
                "profile_version": profile_version,
                "sources": entry_sources.model_dump(mode="json"),
            }
            entry = MemoryEntry.model_validate({"id": _hash(raw), **raw})
            entries[entry.id] = entry
        if len(suppressed) > 128:
            # Preserve all live notes while closing imports from old conversation history.
            suppressed = {}
            restricted = True
        record = MemoryRecord(
            project_id=project.id, thread_id=turn.thread_id, actor_id=turn.actor_id,
            scope_type=turn.scope_type, scope_entity_id=turn.scope_entity_id,
            entries=tuple(entries.values()),
            suppressed=suppressed, historical_update_restricted=restricted,
        )
        visible = [{"kind": item.kind, "quotes": [root.quote for root in item.roots]}
                   for item in record.entries]
        if (len(_json(visible).encode()) > MAX_MEMORY_BYTES
            or len(record.model_dump_json().encode()) > MAX_RECORD_BYTES):
            raise MemoryRejection("memory_budget_exceeded")
    except MemoryRejection as exc:
        return invalid_memory_audit(exc.code, previous=selected.audit)
    except (ValidationError, ValueError, TypeError, KeyError):
        return invalid_memory_audit("malformed_update", previous=selected.audit)
    # Permission changes are not malformed notes: they fence the entire response.
    await require_source_basis(
        session, basis=merge_source_bases(sources, *(item.sources for item in record.entries)),
        project=project, actor_id=turn.actor_id,
        thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
    )
    raw_record = record.model_dump(mode="json")
    return MemoryUpdateResult(raw_record, {
        **audit, "status": "updated", "message_id": str(message.id),
        "record_hash": _hash(raw_record), "items": len(record.entries),
        "forgotten": len(update.forget),
        "covered_message_ids": sorted({
            str(root.message_id) for item in record.entries for root in item.roots
        }),
        "producer_invocation_id": str(invocation.id),
    })


def require_same_selection(expected: object, selected: MemorySelection) -> None:
    if expected is not None and expected != selected.audit:
        raise ConflictError("Conversation memory changed", details={"code": "CONTEXT_STALE"})
