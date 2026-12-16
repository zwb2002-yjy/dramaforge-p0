"""Source-bound memory selection, prompt projection and local turn settlement."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.agent_read_service import AgentReadService
from app.contracts.agent import (
    AgentMessage,
    ConversationMemoryUpdate,
    MemoryItemInput,
    parse_director_reply,
)
from app.director.agent_history import AgentHistory, HistorySearchHit, HistorySearchInput, _started
from app.director.agent_sources import (
    AgentSourceBasis,
    merge_source_bases,
    read_source_basis,
    require_source_basis,
)
from app.director.assistant_models import DirectorMessage, DirectorPersonalSkillRevision
from app.director.invocation_models import DirectorInvocation
from app.director.memory_intent import (
    SourceLabel,
    _explicit_acceptance,
    _explicit_forget,
    _forbidden,
    _root_key,
    _suppress,
)
from app.director.memory_records import (
    MAX_MEMORY_BYTES,
    MAX_RECORD_BYTES,
    MEMORY_KEY,
    DirectorMemoryRead,
    MemoryAuditReason,
    MemoryEntry,
    MemoryRecord,
    MemoryRecovery,
    MemoryRejection,
    MemoryRoot,
    MemorySelection,
    _hash,
    _json,
    _merge_versions,
    _turn_versions,
    _utc,
    _versions_match,
    read_local_record,
    thread_stability_allowed,
)
from app.director.memory_scope import (
    LEVELS,
    MemoryFocus,
    Scope,
    confirms_exception,
    confirms_scope_choice,
    conflicting_quotes,
    resolve_focus,
    supports_correction,
)
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, ValidationAppError

__all__ = [
    "MEMORY_KEY", "DirectorMemoryRead", "MemoryEntry", "MemoryRoot", "MemorySelection",
    "MemorySelectionCache", "MemoryUpdateResult", "complete_memory", "include_memory_hits",
    "invalid_memory_audit", "memory_labels", "memory_message", "memory_update_observation",
    "require_same_selection", "select_memory",
]


_INHERITABLE_KINDS = frozenset({"preference", "constraint", "rejection"})


def _fits(entries: tuple[MemoryEntry, ...]) -> bool:
    return len(entries) <= 16 and len(_json([
        item.visible_note() for item in entries
    ]).encode()) <= MAX_MEMORY_BYTES


async def include_memory_hits(
    session: AsyncSession, *, history: AgentHistory, memory: MemorySelection,
    search: HistorySearchInput,
) -> AgentHistory:
    """After visible transcript matches, search only approved verbatim quotes.

    A corrected preference can be valid even when its original *turn* included
    invalidated context. Never fetch the surrounding text of such a turn.
    """
    hits = list(history.search_hits)
    seen = {hit.message_id for hit in hits}
    for item in sorted(memory.entries, key=lambda i: i.id in memory.inherited_ids):
        for root in item.roots:
            if len(hits) >= search.limit:
                return replace(history, search_hits=tuple(hits))
            if root.message_id in seen or search.query.casefold() not in root.quote.casefold():
                continue
            source = await session.get(DirectorTurn, root.turn_id)
            if source is None or source.thread_id != item.source_thread_id:
                continue
            hits.append(HistorySearchHit(
                turn_id=root.turn_id, message_id=root.message_id, role=root.role,
                excerpt=root.quote, at=_started(source), source_thread_id=source.thread_id,
                scope_type=item.scope_type, scope_entity_id=item.scope_entity_id,
            ))
            seen.add(root.message_id)
    return replace(history, search_hits=tuple(hits))


async def select_memory(
    session: AsyncSession, *, project: Project, actor_id: UUID, thread_id: UUID,
    scope_type: str, scope_entity_id: UUID, model_resolution: dict[str, object] | None,
    preference_only: str | None = None, focus: MemoryFocus | None = None,
    strict_versions: bool = False,
) -> MemorySelection:
    local = await read_local_record(
        session, project=project, actor_id=actor_id, thread_id=thread_id,
        scope_type=scope_type, scope_entity_id=scope_entity_id,
        model_resolution=model_resolution, preference_only=preference_only,
        strict_versions=strict_versions,
    )
    # Reading the source thread for display or saving a skill never imports ancestors.
    if preference_only is not None:
        return local
    inherited: list[MemoryEntry] = []
    # A thread read shows only its own notes. Verify any foreign dependencies without
    # exposing the parent quotes in the thread read or counting them as local writes.
    chain = focus
    if chain is None and scope_type != "project" and (
        local.answer_dependencies or any(item.exception_to for item in local.entries)
    ):
        chain = await resolve_focus(
            AgentReadService(session, actor_id=actor_id, workspace_id=project.workspace_id,
                             project_id=project.id),
            project_id=project.id, scope_type=scope_type, scope_entity_id=scope_entity_id,
        )
    if chain and scope_type != "project":
        for parent in await chain.ancestor_threads(session, thread_scope=scope_type):
            notes = await read_local_record(
                session, project=project, actor_id=actor_id, thread_id=parent.id,
                scope_type=parent.scope_type, scope_entity_id=parent.scope_entity_id,
                model_resolution=model_resolution, strict_versions=strict_versions,
            )
            inherited.extend(item for item in notes.entries if (
                item.kind in _INHERITABLE_KINDS
                and not item.sources.has_sources and all(r.role == "user" for r in item.roots)
                and item.scope_type and chain.path.get(item.scope_type) == item.scope_entity_id
            ))
        # Removing a saved personal skill must also stop automatic reuse of its quote.
        if inherited:
            revoked = set(await session.scalars(select(
                DirectorPersonalSkillRevision.source_preference_id,
            ).where(
                DirectorPersonalSkillRevision.actor_id == actor_id,
                DirectorPersonalSkillRevision.project_id == project.id,
                DirectorPersonalSkillRevision.source_preference_id.in_([i.id for i in inherited]),
            )))
            skill_roots = {r for i in inherited if i.id in revoked for r in i.roots}
            inherited = [i for i in inherited if skill_roots.isdisjoint(i.roots)]

    def applies(item: MemoryEntry) -> bool:
        if not focus:
            return True
        if not item.scope_type or focus.path.get(item.scope_type) != item.scope_entity_id:
            return False
        return item.scope_type == focus.leaf or item.kind in _INHERITABLE_KINDS

    candidates = [*inherited, *(i for i in local.entries if applies(i))]
    stale = [i for i in local.stale_entries if applies(i)]
    reasons = dict(local.stale_reasons)
    live = {i.id for i in candidates}

    def answer_allowed(note: MemoryEntry) -> bool:
        return local.answer_dependencies.get(note.id, frozenset()).issubset(live)

    # An answer can quote another derived note. Remove the whole dependent chain, even
    # when the roots are in a different order or the exception itself has gone stale.
    while True:
        missing = {
            item.id for item in candidates if item.id in live and (
                (item.exception_to and item.exception_to not in live)
                or not answer_allowed(item)
            )
        }
        if not missing:
            break
        live.difference_update(missing)
    stale = [i for i in stale if answer_allowed(i)]
    for item in candidates:
        if (item.exception_to and item.exception_to not in live and item not in inherited
                and answer_allowed(item)):
            stale.append(item)
            reasons[item.id] = "exception_parent_changed"
    if focus is None:
        live.difference_update(item.id for item in inherited)
    visible = tuple(i for i in candidates if i.id in live)
    if focus and not _fits(visible):
        raise ValidationAppError(
            "当前范围的要求无法同时放入记忆，请缩小范围或明确替换已有条目。",
            details={"code": "MEMORY_BUDGET_EXCEEDED", "request_accepted": False},
        )
    hidden = {r.turn_id for i in local.owned if i.id not in live for r in i.roots}
    if local.suppressed:
        hidden.update(t for t in await session.scalars(select(DirectorMessage.turn_id).where(
            DirectorMessage.thread_id == thread_id, DirectorMessage.project_id == project.id,
            DirectorMessage.id.in_(local.suppressed_message_ids),
        )) if t is not None)
    return replace(
        local, entries=visible, focus=focus, stale_entries=tuple(stale), stale_reasons=reasons,
        inherited_ids=frozenset(i.id for i in inherited if i.id in live),
        hidden_turns=frozenset(hidden),
    )


@dataclass
class MemorySelectionCache:
    """Reuse only local, unprotected records serialized by the current project thread.

    Parent writers and source permissions can change independently of this lease.
    Re-check them on each guard, including restore and final settlement.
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
        focus: MemoryFocus | None = None,
    ) -> MemorySelection:
        turn = await session.get(DirectorTurn, turn_id)
        assert turn is not None
        snapshot = turn.intent_snapshot
        strict_versions = bool(snapshot.get("question_message_id"))
        # These versions were read at acceptance, not inferred from today's UI selection.
        focus_versions = snapshot.get("memory_focus_versions")
        if focus_versions is not None:
            reader = AgentReadService(
                session, actor_id=actor_id, workspace_id=project.workspace_id,
                project_id=project.id,
            )
            if not isinstance(focus_versions, dict) or not await _versions_match(
                session, reader=reader, versions=focus_versions,
                project_id=project.id, profile_version=None, check_profile=False,
            ):
                raise ConflictError("Conversation focus changed", details={"code": "CONTEXT_STALE"})
        if (not strict_versions and self.turn_id == turn_id
                and self.selection is not None and scope_type == "project"
                and not self.selection.sources.has_sources and self.selection.focus == focus
                and not self.selection.stale_entries
                and all(i.thread_stable for i in self.selection.entries)):
            return self.selection
        selection = await select_memory(
            session, project=project, actor_id=actor_id, thread_id=thread_id,
            scope_type=scope_type, scope_entity_id=scope_entity_id,
            model_resolution=model_resolution, focus=focus, strict_versions=strict_versions,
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
    notes = [item.visible_note() for item in selected.entries]
    return AgentMessage(role="system", content=_json({
        "conversation_memory": {
            "advisory_only": True, "items": notes, "invalidated_items": selected.invalidated,
            **({"stale_items": [
                {"id": item.id, "kind": item.kind, "reason": selected.stale_reasons.get(item.id)}
                for item in selected.stale_entries
            ]} if selected.stale_entries else {}),
            "historical_update_restricted": selected.historical_update_restricted,
            "source_labels": source_refs,
            "requested_scope": selected.focus.requested if selected.focus else None,
            "inherited_read_only": sorted(selected.inherited_ids),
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
            "When the next step depends on a choice only the user can make, the answer is the "
            "question and the key question is {\"options\":[2 to 4 short distinct choices]} so the "
            "user can tap one. Ask only when you cannot proceed sensibly; otherwise recommend and "
            "continue. Choices are creative answers, never Apply, Save, Formal or Export. "
            "The optional final key memory_update has {version:1, items:[], forget:[]}. "
            "Each item has kind (preference, constraint, rejection, "
            "accepted_discussion, suggestion, "
            "open_question), evidence [{source:label,quote:exact original text}], and optional "
            "replaces:[existing item IDs]. Use the user's requested_scope or explicit wording. "
            "Keep exact scope words in the quote. Do not pin incidental edits. Ask if scope or "
            "a conflict is ambiguous. For an explicit local exception set exception_to to the "
            "broader rule ID and keep that rule. Never edit or copy inherited notes. "
            "Accepted discussion requires the actual assistant "
            "suggestion and explicit user acceptance; silence never accepts. A forget item has "
            "item_id and evidence of the current user's explicit forgetting request. Preserve "
            "unmentioned notes. Never store Formal, model bindings, execution status or authority. "
            "The same response content may accompany a proposal tool call; no extra model call "
            "is allowed for note maintenance."
        ),
    }))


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
    turn: DirectorTurn, sources: AgentSourceBasis, scope: Scope, focus: MemoryFocus,
) -> dict[str, int]:
    """An explicit project preference need not depend on unrelated inventory reads."""
    if (
        kind in {"preference", "constraint", "rejection"}
        and (scope != "project" or thread_stability_allowed(turn, scope, focus.path[scope]))
        and turn.scope_type == "project"
        and all(root.turn_id == turn.id and root.role == "user" for root in roots)
        and not sources.has_sources
        and not any(turn.intent_snapshot.get(key) for key in ("research", "vision"))
    ):
        keys = {f"project:{turn.project_id}", f"{scope}:{focus.path[scope]}"}
        return {key: value for key, value in versions.items() if key in keys}
    return versions


async def _suppression_order(session: AsyncSession, selected: MemorySelection) -> list[str]:
    if selected.suppression_order or not selected.suppressed:
        return list(selected.suppression_order)
    # Old JSONB maps have no insertion order. Recover a deterministic chronology
    # from their original turns; unknown/deleted sources sort first.
    times = {str(message_id): _utc(created) for message_id, created in (
        await session.execute(select(DirectorMessage.id, DirectorTurn.created_at).join(
            DirectorTurn, DirectorTurn.id == DirectorMessage.turn_id,
        ).where(DirectorMessage.id.in_(selected.suppressed_message_ids)))
    )}
    return sorted(selected.suppressed, key=lambda key: (
        times.get(key.split(":", 1)[0], datetime.min.replace(tzinfo=UTC)), key,
    ))


async def _trim_suppression(
    session: AsyncSession, *, turn: DirectorTurn, suppressed: dict[str, list[tuple[int, int]]],
    order: list[str], history_before: datetime | None,
) -> datetime | None:
    evicted = order[:-128]
    if not evicted:
        return history_before
    for key in evicted:
        message_id = UUID(key.split(":", 1)[0])
        origin = await session.scalar(select(DirectorTurn).join(
            DirectorMessage, DirectorMessage.turn_id == DirectorTurn.id,
        ).where(
            DirectorMessage.id == message_id, DirectorMessage.project_id == turn.project_id,
            DirectorMessage.thread_id == turn.thread_id, DirectorTurn.actor_id == turn.actor_id,
        ))
        # A deleted/unproven root has no recoverable timestamp. Bound the entire
        # existing past, while allowing independently evidenced future turns.
        cutoff = _utc(origin.created_at if origin else turn.created_at)
        history_before = max(_utc(history_before), cutoff) if history_before else cutoff
        del suppressed[key]
    del order[:-128]
    return history_before


def _discard_shared_quotes(entries: dict[str, MemoryEntry], removed: MemoryEntry) -> None:
    # A different label on the same quote cannot resurrect a forgotten rule.
    for identity, candidate in list(entries.items()):
        if any(_root_key(a) == _root_key(b) and a.start < b.start + len(b.quote)
               and b.start < a.start + len(a.quote)
               for a in removed.roots for b in candidate.roots):
            del entries[identity]


def _check_rule_change(
    item: MemoryItemInput, *, scope: Scope, rules: list[MemoryEntry],
    roots: tuple[MemoryRoot, ...], current: DirectorMessage | None, turn_id: UUID,
    question_turn_id: UUID | None,
) -> None:
    """Only the user's own competing directions can establish a local exception."""
    if item.kind in {"suggestion", "open_question"} and not item.exception_to:
        return
    broader: set[str] = set()
    same: set[str] = set()
    confirmed = True
    choice = current is not None and confirms_scope_choice(current.content, scope) and any(
        root.message_id == current.id and root.quote.strip() == current.content.strip()
        for root in roots
    )
    for rule in rules:
        if not rule.scope_type or rule.kind in {"suggestion", "open_question"}:
            continue
        # Check sibling items in either order. Previously confirmed child exceptions
        # are re-evaluated on read when the user changes a parent rule.
        narrower = LEVELS.index(rule.scope_type) > LEVELS.index(scope)
        if narrower and rule.producer_turn_id != turn_id:
            continue
        for root in roots:
            if root.role != "user":
                continue
            conflicts = [
                clause for old in rule.roots if old.role == "user"
                for clause in conflicting_quotes(old.quote, root.quote)
            ]
            if not conflicts:
                continue
            if rule.producer_turn_id == turn_id:
                raise MemoryRejection("exception_unconfirmed")
            if rule.scope_type == scope:
                same.add(rule.id)
            else:
                broader.add(rule.id)
                if choice and root.turn_id == question_turn_id:
                    continue
                if current is None or root.message_id != current.id or not all(
                    confirms_exception(clause, scope, current.content) for clause in conflicts
                ):
                    confirmed = False
    if broader or item.exception_to:
        if not confirmed or not item.exception_to or broader != {item.exception_to}:
            raise MemoryRejection("exception_unconfirmed")
        # An exception does not itself authorize removal of unrelated local notes.
        if set(item.replaces) - same:
            raise MemoryRejection("replacement_unavailable")
    if same and set(item.replaces) != same:
        raise MemoryRejection("exception_unconfirmed")


def _check_replacement(
    old: MemoryEntry, *, item: MemoryItemInput, roots: tuple[MemoryRoot, ...],
    current: DirectorMessage, peers: list[MemoryEntry],
) -> None:
    if item.kind == "accepted_discussion" and old.kind == "suggestion" and any(
        root.role == "assistant" and root in old.roots for root in roots
    ):
        return
    # A correction may refer to an old quotation outside the new evidence substring
    # (the workbench prepares exactly this form). A second unrelated ID is not consent.
    unique = sum(peer.kind == old.kind for peer in peers) == 1
    current_quotes = [root.quote for root in roots if root.message_id == current.id]
    if any(
        supports_correction(source.quote, current.content, evidence=quote, unique=unique)
        for source in old.roots for quote in current_quotes
    ):
        return
    if (unique and item.kind == old.kind == "preference" and any(
        re.match(r"我偏好|我更喜欢|i prefer\b", quote.strip(), re.I)
        for quote in current_quotes
    )):
        return
    raise MemoryRejection("replacement_unavailable")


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
    # Admission verifies the choice against the latest assistant question. Only its
    # own visible user request can supply the detail omitted by a scope-only reply.
    question_id = turn.intent_snapshot.get("question_message_id")
    question_turn_id = next((
        label.message.turn_id for key, label in labels.items()
        if key.startswith("h") and label.message.role == "assistant"
        and str(label.message.id) == question_id
    ), None)
    try:
        update = ConversationMemoryUpdate.model_validate(raw_update)
        focus = selected.focus
        if not focus:
            raise MemoryRejection("selection_unavailable")
        # Carry forward only proven survivors. Repair requires fresh user evidence
        # and preserves the closed history boundary.
        if selected.invalidated_reasons.get("record") and (
            not selected.historical_update_restricted or not update.items or update.forget
            or any(item.replaces or item.exception_to or any(
                e.source != "current_user" for e in item.evidence
            ) for item in update.items)
        ):
            raise MemoryRejection("historical_update_restricted")
        entries = {item.id: item for item in selected.owned}
        writable = {i.id for i in (*selected.entries, *selected.stale_entries)} & entries.keys()
        suppressed = {key: list(value) for key, value in selected.suppressed.items()}
        suppression_order = await _suppression_order(session, selected)
        restricted = selected.historical_update_restricted
        history_before = selected.history_before
        sources = read_source_basis(turn.response_summary.get("source_basis"))
        versions = await _turn_versions(session, turn)
        if versions[f"project:{project.id}"] != project.version:
            raise ConflictError("Project changed", details={"code": "CONTEXT_STALE"})
        skills = turn.intent_snapshot.get("skills")
        profile_version = skills.get("profile_version") if isinstance(skills, dict) else None
        for forgotten in update.forget:
            if (forgotten.item_id not in writable or forgotten.item_id not in entries
                    or forgotten.evidence.source != "current_user"):
                raise MemoryRejection("forget_target_unavailable")
            if current is None or not _explicit_forget(current.message.content):
                raise MemoryRejection("forget_without_user_wording")
            _root_for_quote(
                forgotten.evidence.source, forgotten.evidence.quote, labels=labels, sent=sent,
            )
            forgotten_entry = entries.pop(forgotten.item_id)
            _suppress(suppressed, forgotten_entry, suppression_order)
            _discard_shared_quotes(entries, forgotten_entry)
        for item in update.items:
            entry_versions = dict(versions)
            entry_sources = sources
            roots = tuple(
                _root_for_quote(e.source, e.quote, labels=labels, sent=sent) for e in item.evidence
            )
            for source, root in zip(item.evidence, roots, strict=True):
                prior = labels[source.source].memory_entry
                if prior is not None:
                    if prior.id not in writable:
                        raise MemoryRejection("root_turn_unavailable")
                    _merge_versions(entry_versions, prior.observed_versions)
                    entry_sources = merge_source_bases(entry_sources, prior.sources)
                if selected.history_closed and source.source.startswith("h"):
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
                    if (source.source.startswith("h") and history_before is not None
                            and _utc(origin.created_at) <= _utc(history_before)):
                        raise MemoryRejection("historical_update_restricted")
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
            # An assistant cannot make an inherited quote writable by repeating it.
            if any(
                original.quote in root.quote
                for root in roots if root.role == "assistant"
                for note in selected.entries if note.id in selected.inherited_ids
                for original in note.roots
            ):
                raise MemoryRejection("root_turn_unavailable")
            # Formal state, model bindings and execution receipts are never memory.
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
            wording = " ".join(r.quote for r in user_roots if r.turn_id == turn.id)
            explicit_only = (
                focus.leaf != turn.scope_type and not item.replaces
                and item.kind in {"preference", "constraint", "rejection"}
                and not re.search(r"记住|以后|始终|一直|remember|always", wording, re.I)
            )
            scope = focus.target(wording, explicit_only=explicit_only)
            if (not scope or scope not in focus.path
                    or LEVELS.index(scope) < LEVELS.index(turn.scope_type)):
                raise MemoryRejection("scope_unconfirmed")
            if scope != "project" and f"{scope}:{focus.path[scope]}" not in versions:
                raise MemoryRejection("observed_versions_invalid")
            rules = [
                i for i in selected.entries if i.id in selected.inherited_ids or i.id in entries
            ]
            rules.extend(i for i in entries.values() if i.producer_turn_id == turn.id)
            _check_rule_change(
                item, scope=scope, roots=roots, current=current.message if current else None,
                rules=rules, turn_id=turn.id, question_turn_id=question_turn_id,
            )
            for replaced in item.replaces:
                if (current is None or replaced not in writable or replaced not in entries
                        or entries[replaced].scope_entity_id != focus.path[scope]):
                    raise MemoryRejection("replacement_unavailable")
                _check_replacement(
                    entries[replaced], item=item, roots=roots, current=current.message,
                    peers=[
                        i for i in (*selected.entries, *selected.stale_entries)
                        if i.scope_entity_id == focus.path[scope] and i.id in writable
                    ],
                )
                old_entry = entries.pop(replaced)
                _suppress(suppressed, old_entry, suppression_order)
                _discard_shared_quotes(entries, old_entry)
            if any(old.kind == item.kind and old.roots == roots for old in entries.values()):
                continue
            raw = {
                "kind": item.kind, "roots": [root.model_dump(mode="json") for root in roots],
                "scope_type": scope, "scope_entity_id": str(focus.path[scope]),
                "source_thread_id": str(turn.thread_id),
                **({"replaces": item.replaces} if item.replaces else {}),
                **({"exception_to": item.exception_to} if item.exception_to else {}),
                "producer_invocation_id": str(invocation.id), "producer_turn_id": str(turn.id),
                "observed_versions": memory_entry_versions(
                    entry_versions, kind=item.kind, roots=roots, turn=turn, sources=entry_sources,
                    scope=scope, focus=focus,
                ),
                "profile_version": profile_version,
                "sources": entry_sources.model_dump(mode="json"),
            }
            if (item.kind in {"preference", "constraint", "rejection"}
                    and not entry_sources.has_sources
                    and all(r.turn_id == turn.id and r.role == "user" for r in roots)):
                raw["independent_of_profile"] = True
            raw["stability"] = (
                "thread" if raw.get("independent_of_profile") and not item.exception_to
                and current is not None and current.message.created_by == turn.actor_id
                and all(r.message_id == current.message.id for r in roots)
                and thread_stability_allowed(turn, scope, focus.path[scope]) else "scoped"
            )
            entry = MemoryEntry.model_validate({"id": _hash(raw), **raw})
            entries[entry.id] = entry
        if any(
            entry.producer_turn_id == turn.id and entry.exception_to
            and entry.exception_to not in entries
            and entry.exception_to not in selected.inherited_ids
            for entry in entries.values()
        ):
            raise MemoryRejection("exception_unconfirmed")
        if len(suppressed) > 128:
            cutoff = await _trim_suppression(
                session, turn=turn, suppressed=suppressed, order=suppression_order,
                history_before=history_before,
            )
            if not selected.history_closed:
                history_before = cutoff
            restricted = True
        if not _fits(tuple(entries.values())):
            raise MemoryRejection("memory_budget_exceeded")
        record = MemoryRecord(
            project_id=project.id, thread_id=turn.thread_id, actor_id=turn.actor_id,
            scope_type=turn.scope_type, scope_entity_id=turn.scope_entity_id,
            entries=tuple(entries.values()),
            suppressed=suppressed, historical_update_restricted=restricted,
            suppression_order=tuple(suppression_order), history_before=history_before,
        )
        if len(record.model_dump_json().encode()) > MAX_RECORD_BYTES:
            raise MemoryRejection("memory_budget_exceeded")
    except MemoryRejection as exc:
        return invalid_memory_audit(exc.code, previous=selected.audit)
    except (ValidationError, ValueError, TypeError, KeyError):
        return invalid_memory_audit("malformed_update", previous=selected.audit)
    # Permission changes are not malformed notes: they fence the entire response.
    await require_source_basis(
        session, basis=merge_source_bases(sources, *(
            entry.sources for entry in record.entries if entry.producer_turn_id == turn.id
        )),
        project=project, actor_id=turn.actor_id,
        thread_id=turn.thread_id, model_resolution=dict(turn.model_resolution),
    )
    raw_record = record.model_dump(mode="json")
    recovery = MemoryRecovery(
        parent_message_id=selected.message_id,
        parent_record_hash=selected.committed_record_hash or selected.record_hash,
        retained_ids=tuple(sorted({i.id for i in selected.owned} & entries.keys())),
    ).model_dump(mode="json")
    return MemoryUpdateResult(raw_record, {
        **audit, "status": "updated", "message_id": str(message.id),
        "record_hash": _hash(raw_record), "items": len(record.entries),
        "forgotten": len(update.forget),
        "covered_message_ids": sorted({
            str(root.message_id) for item in record.entries for root in item.roots
        }),
        "producer_invocation_id": str(invocation.id),
        "recovery": recovery, "recovery_hash": _hash(recovery),
    })


def require_same_selection(expected: object, selected: MemorySelection) -> None:
    if expected is not None and expected != selected.audit:
        raise ConflictError("Conversation memory changed", details={"code": "CONTEXT_STALE"})
