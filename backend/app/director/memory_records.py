"""Source-bound, advisory conversation notes on completed assistant messages.

There is no summary job or independent memory writer. Notes quote original
messages; model-provided identities, production facts and inferred permissions
are never accepted. Invalid updates leave the current record intact.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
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
    scope_type: Scope | None = None
    scope_entity_id: UUID | None = None
    source_thread_id: UUID | None = None
    exception_to: str | None = None
    stale_reason: str | None = None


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

    @property
    def audit(self) -> dict[str, object]:
        return {
            "message_id": str(self.message_id) if self.message_id else None,
            "record_hash": self.record_hash,
            "active_ids": [item.id for item in self.entries],
            **({"inherited_ids": sorted(self.inherited_ids)} if self.inherited_ids else {}),
            **({"focus": self.focus.model_dump(mode="json")} if self.focus else {}),
            "invalidated_items": self.invalidated,
            "historical_update_restricted": self.historical_update_restricted,
            **({"stale_ids": [item.id for item in self.stale_entries]}
               if self.stale_entries else {}),
        }

    @property
    def suppressed_message_ids(self) -> frozenset[UUID]:
        return frozenset(UUID(key.split(":", 1)[0]) for key in self.suppressed)

    def allows(self, turn: DirectorTurn) -> bool:
        """A mixed or revoked group is omitted as a whole, including its answer."""
        if self.historical_update_restricted or turn.id in self.hidden_turns:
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
        return [DirectorMemoryItemRead(
            id=item.id, status="stale" if item in self.stale_entries else "active",
            quotes=[root.quote for root in item.roots],
            evidence_message_ids=[root.message_id for root in item.roots],
            scope_type=item.scope_type, scope_entity_id=item.scope_entity_id,
            source_thread_id=item.source_thread_id, exception_to=item.exception_to,
            stale_reason=self.stale_reasons.get(item.id),
            personal_skill_eligible=(item in self.entries and item.id not in self.inherited_ids
                                     and item.personal_skill_eligible),
        ) for item in (*self.entries, *self.stale_entries)]

    @property
    def sources(self) -> AgentSourceBasis:
        return merge_source_bases(*(item.sources for item in (*self.entries, *self.stale_entries)))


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
    project_id: UUID, profile_version: int | None, check_profile: bool = True,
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
        if row is None or row.id != target or row.version != expected:
            return False
    return True


async def _root_dependencies(
    session: AsyncSession, root: MemoryRoot, *, project: Project, actor_id: UUID, thread_id: UUID,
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


async def read_local_record(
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
        or_(DirectorMessage.metadata_json[MEMORY_KEY].as_string().is_not(None),
            DirectorTurn.response_summary["memory_update"]["status"].as_string() == "updated"),
        DirectorTurn.project_id == project.id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id, DirectorTurn.turn_kind == "agent",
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
        if not isinstance(summary, dict) or summary.get("record_hash") != digest:
            raise ValueError("memory digest changed")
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
    root_checks: dict[str, frozenset[str] | None] = {}
    answer_dependencies: dict[str, frozenset[str]] = {}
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
        version_key = _hash([item.observed_versions, item.profile_version,
                             item.independent_of_profile])
        if version_key not in version_checks:
            version_checks[version_key] = await _versions_match(
                session, reader=reader, versions=item.observed_versions,
                project_id=project.id, profile_version=item.profile_version,
                check_profile=not item.independent_of_profile,
            )
        roots_valid = True
        dependencies: set[str] = set()
        for root in item.roots:
            key = _hash(root.model_dump(mode="json"))
            if key not in root_checks:
                root_checks[key] = await _root_dependencies(
                    session, root, project=project, actor_id=actor_id, thread_id=thread_id,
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
                    thread_id=thread_id, model_resolution=model_resolution,
                )
                source_checks[source_key] = True
            except AppError:
                source_checks[source_key] = False
        if not source_checks[source_key]:
            invalidate("source_permission")
            continue
        if (not item.scope_type or not item.scope_entity_id or item.source_thread_id != thread_id):
            invalidate("scope_unconfirmed")
            stale.append(item)
        elif version_checks[version_key]:
            valid.append(item)
        else:
            invalidate("entity_or_profile_version")
            stale.append(item)
    return MemorySelection(
        message.id, digest, tuple(valid), len(entries) - len(valid),
        record.suppressed, record.historical_update_restricted, invalid, tuple(stale),
        forgotten if type(forgotten) is int and 0 <= forgotten <= 16 else 0,
        owned=record.entries, answer_dependencies=answer_dependencies,
        stale_reasons={item.id: ("entity_or_profile_version" if item.scope_type
                                 else "scope_unconfirmed") for item in stale},
    )
