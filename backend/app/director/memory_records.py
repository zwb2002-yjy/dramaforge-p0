"""Source-bound, advisory conversation notes on completed assistant messages.

There is no summary job or independent memory writer. Notes quote original
messages; model-provided identities, production facts and inferred permissions
are never accepted. Invalid updates leave the current record intact.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Asset, Episode, Scene, Shot
from app.director.agent_sources import (
    AgentSourceBasis,
    merge_source_bases,
    require_source_basis,
)
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.memory_scope import MemoryFocus, Scope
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
    "scope_unconfirmed",
    "exception_unconfirmed",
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


def _utc(value: datetime) -> datetime:
    """SQLite returns naive UTC while PostgreSQL returns an aware timestamp."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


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
    # Absent fields must stay absent when checking the digest of a historical note.
    scope_type: Scope | None = Field(default=None, exclude_if=lambda v: v is None)
    scope_entity_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    source_thread_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    replaces: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    exception_to: str | None = Field(default=None, exclude_if=lambda v: v is None)
    independent_of_profile: bool = Field(default=False, exclude_if=lambda v: not v)
    # This is assigned by complete_memory from verified evidence; model output
    # has no field with which to opt into the relaxed check.
    stability: Literal["thread", "scoped", "promoted"] | None = Field(
        default=None, exclude_if=lambda v: v is None,
    )
    promoted_from: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    promoted_item_id: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @property
    def thread_stable(self) -> bool:
        direct = (
            self.independent_of_profile
            and self.kind in {"preference", "constraint", "rejection"}
            and not self.sources.has_sources
            and self.scope_type == "project" and self.scope_entity_id is not None
            and self.source_thread_id is not None and self.exception_to is None
            and all(root.role == "user" and root.turn_id == self.producer_turn_id
                    for root in self.roots)
        )
        if self.stability == "promoted":
            return (direct and self.promoted_from == self.source_thread_id
                    and self.promoted_item_id is not None)
        return direct and self.stability == "thread"

    @property
    def promotion_eligible(self) -> bool:
        return (
            self.stability != "promoted" and self.scope_type not in (None, "project")
            and self.scope_entity_id is not None and self.source_thread_id is not None
            and self.kind in {"preference", "constraint", "rejection"}
            and not self.sources.has_sources and self.exception_to is None
            and all(root.role == "user" for root in self.roots)
        )

    def visible_note(self) -> dict[str, object]:
        return {
            "id": self.id, "kind": self.kind, "quotes": [root.quote for root in self.roots],
            "scope_type": self.scope_type, "scope_entity_id": str(self.scope_entity_id),
            **({"exception_to": self.exception_to} if self.exception_to else {}),
        }

    @property
    def personal_skill_eligible(self) -> bool:
        return (self.scope_type == "project" and self.kind == "preference"
                and not self.sources.has_sources and not self.exception_to
                and all(root.role == "user" for root in self.roots))


class MemoryRecovery(_Frozen):
    version: Literal[1] = 1
    parent_message_id: UUID | None
    parent_record_hash: str | None
    retained_ids: tuple[str, ...] = Field(max_length=16)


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
    # New records carry explicit order; absent means a pre-change record.
    suppression_order: tuple[str, ...] | None = Field(
        default=None, max_length=128, exclude_if=lambda v: v is None,
    )
    # Only history at or before this UTC time is hidden by suppression overflow.
    history_before: datetime | None = Field(default=None, exclude_if=lambda v: v is None)


class DirectorMemoryItemRead(BaseModel):
    id: str
    status: Literal["active", "stale"]
    quotes: list[str]
    evidence_message_ids: list[UUID]
    personal_skill_eligible: bool = False
    scope_type: Scope | None = None
    scope_entity_id: UUID | None = None
    source_thread_id: UUID | None = None
    exception_to: str | None = None
    stale_reason: str | None = None
    promoted: bool = False
    promoted_from: UUID | None = None
    promotion_eligible: bool = False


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
    focus: MemoryFocus | None = None
    owned: tuple[MemoryEntry, ...] = ()
    inherited_ids: frozenset[str] = frozenset()
    hidden_turns: frozenset[UUID] = frozenset()
    stale_reasons: dict[str, str] = field(default_factory=dict)
    # Resolve these from the quoted answers' own frozen turns, including existing records.
    # This is a read projection only. Never copy parent notes into a child's record.
    answer_dependencies: dict[str, frozenset[str]] = field(default_factory=dict)
    suppression_order: tuple[str, ...] = ()
    history_before: datetime | None = None
    recovered_from: UUID | None = None
    committed_record_hash: str | None = None
    promoted_item_ids: frozenset[str] = frozenset()
    promotion_fingerprint: str | None = None

    @property
    def audit(self) -> dict[str, object]:
        return {
            "message_id": str(self.message_id) if self.message_id else None,
            "record_hash": self.record_hash,
            **({"committed_record_hash": self.committed_record_hash}
               if self.committed_record_hash else {}),
            "active_ids": [item.id for item in self.entries],
            **({"inherited_ids": sorted(self.inherited_ids)} if self.inherited_ids else {}),
            **({"focus": self.focus.model_dump(mode="json")} if self.focus else {}),
            "invalidated_items": self.invalidated,
            "historical_update_restricted": self.historical_update_restricted,
            **({"history_before": self.history_before.isoformat()}
               if self.history_before else {}),
            **({"recovered_from": str(self.recovered_from)} if self.recovered_from else {}),
            **({"stale_ids": [item.id for item in self.stale_entries]}
               if self.stale_entries else {}),
            **({"promotion_fingerprint": self.promotion_fingerprint}
               if self.promotion_fingerprint is not None else {}),
        }

    @property
    def suppressed_message_ids(self) -> frozenset[UUID]:
        return frozenset(UUID(key.split(":", 1)[0]) for key in self.suppressed)

    @property
    def history_closed(self) -> bool:
        return self.historical_update_restricted and self.history_before is None

    def allows_task_root(self, turn: DirectorTurn) -> bool:
        """Authorize a persisted root without requiring the current focus to match."""
        root_message_id = getattr(turn, "task_root_message_id", None)
        if root_message_id is None or self.history_closed or turn.id in self.hidden_turns:
            return False
        if (self.history_before is not None
                and _utc(turn.created_at) <= _utc(self.history_before)):
            return False
        if root_message_id in self.suppressed_message_ids:
            return False
        update = turn.response_summary.get("memory_update")
        return not (
            isinstance(update, dict)
            and update.get("status") == "invalid"
        )

    def allows(self, turn: DirectorTurn) -> bool:
        """A mixed or revoked group is omitted as a whole, including its answer."""
        if (self.history_closed or turn.id in self.hidden_turns
                or (self.history_before is not None
                    and _utc(turn.created_at) <= _utc(self.history_before))):
            return False
        # The unresolved direction is still available to the user in the transcript.
        # Do not promote it to a later instruction through history or search.
        update = turn.response_summary.get("memory_update")
        if isinstance(update, dict) and update.get("status") == "invalid" and (
            update.get("reasons") in (["exception_unconfirmed"], ["replacement_unavailable"])
        ):
            return False
        previous = turn.intent_snapshot.get("conversation_memory_selection")
        if not isinstance(previous, dict) or not self.focus:
            return not turn.intent_snapshot.get("ui_context")
        raw = previous.get("focus")
        if raw is None:
            return not turn.intent_snapshot.get("ui_context") and not previous.get("active_ids")
        try:
            origin = MemoryFocus.model_validate(raw)
        except ValidationError:
            return False
        # A project-wide discussion admitted without a selected object can remain
        # part of the same thread after the user focuses a scene or shot.
        project_wide = (
            turn.scope_type == "project" and not turn.intent_snapshot.get("ui_context")
            and origin.requested is None and origin.path == {"project": turn.project_id}
            and self.focus.path.get("project") == turn.project_id
        )
        if (
            origin.ambiguous or self.focus.ambiguous
            or not (project_wide or origin.path == self.focus.path)
        ):
            return False
        prior = previous.get("active_ids")
        live = {item.id for item in self.entries}
        return isinstance(prior, list) and all(isinstance(i, str) and i in live for i in prior)

    def public_items(self) -> list[DirectorMemoryItemRead]:
        promoted_sources = set(self.promoted_item_ids)
        return [DirectorMemoryItemRead(
            id=item.id, status="stale" if item in self.stale_entries else "active",
            quotes=[root.quote for root in item.roots],
            evidence_message_ids=[root.message_id for root in item.roots],
            scope_type=item.scope_type, scope_entity_id=item.scope_entity_id,
            source_thread_id=item.source_thread_id, exception_to=item.exception_to,
            stale_reason=self.stale_reasons.get(item.id),
            promoted=(item.stability == "promoted" or item.id in promoted_sources),
            promoted_from=(item.promoted_from
                           or (item.source_thread_id if item.id in promoted_sources else None)),
            promotion_eligible=(item in self.entries and item.id not in self.inherited_ids
                                and item.promotion_eligible and item.id not in promoted_sources),
            personal_skill_eligible=(item in self.entries and item.id not in self.inherited_ids
                                     and item.personal_skill_eligible),
        ) for item in (*self.entries, *self.stale_entries)]

    @property
    def sources(self) -> AgentSourceBasis:
        return merge_source_bases(*(item.sources for item in (*self.entries, *self.stale_entries)))


async def suppression_order(session: AsyncSession, selected: MemorySelection) -> list[str]:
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


async def trim_suppression(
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
    focus_versions = turn.intent_snapshot.get("memory_focus_versions")
    if isinstance(focus_versions, dict):
        _merge_versions(versions, focus_versions)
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


def thread_stability_allowed(turn: DirectorTurn, scope: Scope | None, target: UUID | None) -> bool:
    selection = turn.intent_snapshot.get("conversation_memory_selection")
    focus = selection.get("focus") if isinstance(selection, dict) else None
    path = focus.get("path") if isinstance(focus, dict) else None
    if (
        scope != "project" or turn.scope_type != "project"
        or target != turn.scope_entity_id or target != turn.project_id
        or not isinstance(path, dict) or path.get("project") != str(turn.project_id)
        or any(turn.intent_snapshot.get(key) for key in (
            "research", "vision", "question_message_id",
        ))
    ):
        return False
    # Workbench sends the focused objects' versions even when pinning a project rule.
    # A version supplied for an object outside that context is an explicit dependency.
    context_versions = {f"{level}:{identity}" for level, identity in path.items()}
    return set(turn.input_versions).issubset(context_versions)


async def _versions_match(
    session: AsyncSession, *, reader: AgentReadService, versions: Mapping[str, object],
    project_id: UUID, profile_version: int | None, check_profile: bool = True,
    check_project_version: bool = True,
) -> bool:
    if check_profile:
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
        if row is None or row.id != target:
            return False
        if (kind != "project" or check_project_version) and row.version != expected:
            return False
    return True


async def memory_focus_versions_match(
    session: AsyncSession, turn: DirectorTurn, project: Project,
) -> bool:
    """Check the objects observed at admission before consuming a choice or storing notes."""
    versions = turn.intent_snapshot.get("memory_focus_versions")
    if versions is None:
        return True
    if not isinstance(versions, dict):
        return False
    reader = AgentReadService(
        session, actor_id=turn.actor_id, workspace_id=project.workspace_id, project_id=project.id,
    )
    return await _versions_match(
        session, reader=reader, versions=versions, project_id=project.id,
        profile_version=None, check_profile=False,
    )


async def _root_dependencies(
    session: AsyncSession, root: MemoryRoot, *, project: Project, actor_id: UUID, thread_id: UUID,
    direct_user: bool = False,
) -> frozenset[str] | None:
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
    if direct_user and (row.role != "user" or row.ordinal != 0 or row.created_by != actor_id):
        return None
    if row.role != root.role or _hash(row.content) != root.content_hash:
        return None
    if row.content[root.start:root.start + len(root.quote)] != root.quote:
        return None
    if row.role == "user":
        return frozenset()
    from app.director.personal_skill import check_turn_personal_skill

    try:
        await check_turn_personal_skill(session, project=project, actor_id=actor_id, turn=turn)
    except ConflictError:
        return None
    # A paraphrase has a new message identity. Its original memory dependencies do not.
    previous = turn.intent_snapshot.get("conversation_memory_selection")
    active = previous.get("active_ids") if isinstance(previous, dict) else None
    if not isinstance(active, list) or not all(isinstance(key, str) for key in active):
        return None
    return frozenset(active)


def _record_message_id(message: DirectorMessage | None, turn: DirectorTurn) -> UUID | None:
    if message is not None:
        return message.id
    audit = turn.response_summary.get("memory_update")
    # Require the turn's independently recorded answer identity to agree with the audit.
    saved = turn.output_snapshot.get("assistant_message_id")
    if (not isinstance(saved, str) or not isinstance(audit, dict)
            or audit.get("message_id") != saved):
        return None
    try:
        return UUID(saved)
    except ValueError:
        return None


async def read_local_record(
    session: AsyncSession, *, project: Project, actor_id: UUID, thread_id: UUID,
    scope_type: str, scope_entity_id: UUID, model_resolution: dict[str, object] | None,
    preference_only: str | None = None, strict_versions: bool = False,
) -> MemorySelection:
    """Recover at most three predecessors, intersecting every intervening survivor audit."""
    # A successful update receipt still fences its predecessors if the message is lost.
    result = await session.execute(select(DirectorMessage, DirectorTurn).select_from(
        DirectorTurn,
    ).outerjoin(DirectorMessage, (
        (DirectorTurn.id == DirectorMessage.turn_id)
        & (DirectorMessage.project_id == project.id)
        & (DirectorMessage.thread_id == thread_id)
        & (DirectorMessage.role == "assistant")
        & (DirectorMessage.ordinal == 1)
    )).where(
        or_(DirectorMessage.metadata_json[MEMORY_KEY].as_string().is_not(None),
            DirectorTurn.response_summary["memory_update"]["status"].as_string() == "updated"),
        DirectorTurn.project_id == project.id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id, DirectorTurn.turn_kind == "agent",
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.status == "completed",
    ).order_by(DirectorTurn.created_at.desc(), DirectorTurn.id.desc()).limit(4))
    candidates = result.all()
    retained: set[str] | None = None
    expected: MemoryRecovery | None = None
    record: MemoryRecord | None = None
    recovered_from: UUID | None = None
    forgotten: object
    if not candidates:
        if scope_type != "project" or scope_entity_id != project.id:
            return MemorySelection(None, None, ())
        record = MemoryRecord(
            project_id=project.id, thread_id=thread_id, actor_id=actor_id,
            scope_type=scope_type, scope_entity_id=scope_entity_id, entries=(),
        )
        head_id, digest, forgotten, committed_hash = None, _hash(None), 0, None
        model_resolution = model_resolution or {}
    else:
        head, head_turn = candidates[0]
        if model_resolution is None:
            model_resolution = dict(head_turn.model_resolution)
        summary = head_turn.response_summary.get("memory_update")
        forgotten = summary.get("forgotten") if isinstance(summary, dict) else None
        committed_hash = summary.get("record_hash") if isinstance(summary, dict) else None
        head_id = _record_message_id(head, head_turn)
        digest = _hash(head.metadata_json.get(MEMORY_KEY) if head is not None
                       and isinstance(head.metadata_json, dict) else None)
    for message, producer in candidates:
        message_id = _record_message_id(message, producer)
        if message_id is None:
            break
        audit = producer.response_summary.get("memory_update")
        if expected is not None and (
            message_id != expected.parent_message_id or not isinstance(audit, dict)
            or audit.get("record_hash") != expected.parent_record_hash
        ):
            break
        metadata = message.metadata_json if message is not None else None
        raw = metadata.get(MEMORY_KEY) if isinstance(metadata, dict) else None
        try:
            if (message is None or not isinstance(audit, dict) or audit.get("status") != "updated"
                    or audit.get("record_hash") != _hash(raw)):
                raise ValueError("memory digest changed")
            parsed = MemoryRecord.model_validate(raw)
            for key, ranges in parsed.suppressed.items():
                identity, separator, content_hash = key.partition(":")
                UUID(identity)
                if (not separator or len(content_hash) != 64
                        or any(start < 0 or end <= start for start, end in ranges)):
                    raise ValueError("invalid suppression")
            if parsed.suppression_order is not None and (
                len(set(parsed.suppression_order)) != len(parsed.suppression_order)
                or set(parsed.suppression_order) != set(parsed.suppressed)
            ):
                raise ValueError("suppression order changed")
            actual_scope = (parsed.project_id, parsed.thread_id, parsed.actor_id,
                            parsed.scope_type, parsed.scope_entity_id)
            if actual_scope != (project.id, thread_id, actor_id, scope_type, scope_entity_id):
                raise ValueError("memory scope changed")
            record = parsed
            if retained is not None:
                record = parsed.model_copy(update={
                    "entries": tuple(i for i in parsed.entries if i.id in retained),
                    "historical_update_restricted": True,
                    # The head may have lost tombstones. Keep transcript recall closed.
                    "history_before": None,
                })
                recovered_from = message_id
            break
        except (ValidationError, ValueError):
            # This server-written evidence is separate from the damaged payload.
            # Retained IDs include removals of aliases sharing a forgotten quote.
            try:
                if not isinstance(audit, dict) or audit.get("status") != "updated":
                    raise ValueError("missing update audit")
                recovery = audit.get("recovery")
                if audit.get("recovery_hash") != _hash(recovery):
                    raise ValueError("recovery digest changed")
                expected = MemoryRecovery.model_validate(recovery)
                previous = audit.get("previous")
                if (expected.parent_message_id is None or not isinstance(previous, dict)
                        or previous.get("message_id") != str(expected.parent_message_id)
                        or previous.get("committed_record_hash", previous.get("record_hash"))
                        != expected.parent_record_hash
                        or audit.get("message_id") != str(message_id)):
                    raise ValueError("unproven predecessor")
                keep = set(expected.retained_ids)
                retained = keep if retained is None else retained & keep
            except (ValidationError, ValueError):
                break
    if record is None:
        return MemorySelection(
            head_id, digest, (), 1, historical_update_restricted=True,
            invalidated_reasons={"record": 1},
            committed_record_hash=committed_hash if isinstance(committed_hash, str) else None,
        )
    reader = AgentReadService(
        session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
    )
    valid = []
    stale: list[MemoryEntry] = []
    invalid: dict[str, int] = {"record": 1} if recovered_from else {}

    def invalidate(reason: str) -> None:
        invalid[reason] = invalid.get(reason, 0) + 1

    version_checks: dict[str, bool] = {}
    root_checks: dict[str, frozenset[str] | None] = {}
    answer_dependencies: dict[str, frozenset[str]] = {}
    source_checks: dict[str, bool] = {}
    producers: dict[tuple[UUID, UUID, UUID], DirectorTurn | None] = {}
    entries = record.entries if preference_only is None else tuple(
        item for item in record.entries
        if item.id == preference_only and item.personal_skill_eligible
    )
    if preference_only is None and scope_type == "project" and scope_entity_id == project.id:
        from app.director.memory_promotions import read_promoted_entries
        entries = (*entries, *await read_promoted_entries(
            session, project_id=project.id, actor_id=actor_id,
        ))
    for item in entries:
        promoted = item.stability == "promoted" and item.promoted_from is not None
        producer_thread_id = (
            item.source_thread_id if promoted and item.source_thread_id else thread_id
        )
        producer_key = (producer_thread_id, item.producer_invocation_id, item.producer_turn_id)
        if producer_key not in producers:
            producers[producer_key] = await session.scalar(
                select(DirectorTurn).join(
                    DirectorInvocation, DirectorTurn.id == DirectorInvocation.turn_id,
                ).where(
                    DirectorInvocation.id == item.producer_invocation_id,
                    DirectorInvocation.project_id == project.id,
                    DirectorInvocation.turn_id == item.producer_turn_id,
                    DirectorInvocation.status == "completed",
                    DirectorTurn.actor_id == actor_id, DirectorTurn.thread_id == producer_thread_id,
                    DirectorTurn.workspace_id == project.workspace_id,
                    DirectorTurn.status == "completed",
                ),
            )
        origin = producers[producer_key]
        if origin is None or item.id != _hash(item.model_dump(mode="json", exclude={"id"})):
            invalidate("producer")
            continue
        thread_stable = item.thread_stable and (
            promoted or thread_stability_allowed(
                origin, item.scope_type, item.scope_entity_id,
            )
        )
        # The explicitly saved personal skill uses its source's original version fence.
        check_project_version = strict_versions or preference_only is not None or not thread_stable
        version_key = _hash([item.observed_versions, item.profile_version,
                             item.independent_of_profile, check_project_version])
        if version_key not in version_checks:
            version_checks[version_key] = await _versions_match(
                session, reader=reader, versions=item.observed_versions,
                project_id=project.id, profile_version=item.profile_version,
                check_profile=not item.independent_of_profile,
                check_project_version=check_project_version,
            )
        roots_valid = True
        dependencies: set[str] = set()
        for root in item.roots:
            key = _hash([root.model_dump(mode="json"), thread_stable, str(producer_thread_id)])
            if key not in root_checks:
                root_checks[key] = await _root_dependencies(
                    session, root, project=project, actor_id=actor_id,
                    thread_id=producer_thread_id, direct_user=thread_stable,
                )
            required = root_checks[key]
            if required is None:
                roots_valid = False
                break
            dependencies.update(required)
        if not roots_valid:
            invalidate("quoted_message")
            continue
        if dependencies:
            answer_dependencies[item.id] = frozenset(dependencies)
        source_key = _hash(item.sources.model_dump(mode="json"))
        if source_key not in source_checks:
            try:
                await require_source_basis(
                    session, basis=item.sources, project=project, actor_id=actor_id,
                    thread_id=thread_id, model_resolution=model_resolution or {},
                )
                source_checks[source_key] = True
            except AppError:
                source_checks[source_key] = False
        if not source_checks[source_key]:
            invalidate("source_permission")
            continue
        if (not item.scope_type or not item.scope_entity_id or (
            item.source_thread_id != thread_id
            and not (promoted and item.promoted_from == item.source_thread_id)
        )):
            invalidate("scope_unconfirmed")
            stale.append(item)
        elif version_checks[version_key] and (
            item.scope_type == "project"
            or f"{item.scope_type}:{item.scope_entity_id}" in item.observed_versions
        ):
            valid.append(item)
        else:
            invalidate("entity_or_profile_version")
            stale.append(item)
    promoted_item_ids = frozenset(
        item.promoted_item_id for item in entries
        if item.stability == "promoted" and item.promoted_item_id
    )
    return MemorySelection(
        head_id, digest, tuple(valid), len(entries) - len(valid) + bool(recovered_from),
        record.suppressed, record.historical_update_restricted, invalid, tuple(stale),
        forgotten if type(forgotten) is int and 0 <= forgotten <= 16 else 0,
        owned=record.entries, answer_dependencies=answer_dependencies,
        suppression_order=record.suppression_order or (), history_before=record.history_before,
        recovered_from=recovered_from,
        committed_record_hash=(committed_hash
                               if recovered_from and isinstance(committed_hash, str) else None),
        stale_reasons={item.id: ("entity_or_profile_version" if item.scope_type
                                 else "scope_unconfirmed") for item in stale},
        promoted_item_ids=promoted_item_ids,
    )
