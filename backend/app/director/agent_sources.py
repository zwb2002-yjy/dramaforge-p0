"""Reauthorize the frozen sources of model-visible Director context."""

from __future__ import annotations

import re
from collections.abc import Sequence
from hashlib import sha256
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.from_artifact_service import MediaSource, read_media_origin_snapshots
from app.assets.knowledge_references import KnowledgeReferenceService
from app.assets.models import ProjectFileRevision, ScriptDocument
from app.assets.research_models import ResearchResult, ResearchResultRevision
from app.assets.research_source_access import research_source_permissions
from app.assets.source_use import vision_source_revisions
from app.assets.source_use_models import SourceUseRevision, SourceUseSubject
from app.assets.vision_files import FileVisualSource
from app.assets.vision_media import resolve_visual_source
from app.assets.vision_public import public_media_context_source, public_visual_source
from app.contracts.film_story_additions import FilmSceneAddition, FilmStoryAdditionReceipt
from app.contracts.film_story_updates import (
    FilmStoryUpdateReceipt,
    ShotStoryText,
    film_story_text_hash,
)
from app.director.asset_sources import AssetSourceRead, asset_source_key, require_asset_reads
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.library_citations import LibraryReference, validate_library_references
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.research_discussion import (
    KnowledgeDiscussionRef,
    ResearchDiscussionRef,
    require_discussion_source,
)
from app.director.text_transport import content_hash, director_egress_decision
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    MAX_MEDIA_CONTEXT_SOURCES,
    PLAN_SOURCE_BASIS,
    KnowledgeContextAccess,
    LibraryContextAccess,
    MediaContextSourceGrant,
)
from app.shared.story_provenance import (
    MAX_STORY_DERIVATION_DEPTH,
    SHOT_SUGGESTION_DISCARDED_EVENT,
    SHOT_SUGGESTION_SAVED_EVENT,
    SHOT_SUGGESTION_SELECTED_EVENT,
    STORY_CONTENT_AUTHORED_EVENT,
    STORY_CONTENT_DERIVED_EVENT,
    STORY_CONTENT_GENERATED_EVENT,
    DetachedShotReadRef,
    FormalEditReadRef,
    FormalSourceReadRef,
    FormalStoryReadRef,
    GeneratedStoryReadRef,
    ShotSuggestionDesignSaved,
    ShotSuggestionDraftSelection,
    StoryAuthoredReceipt,
    StoryDerivationReceipt,
    StoryEntityVersion,
    StoryGeneratedReceipt,
    StorySourceReadRef,
)
from app.shared.vision import MAX_VISION_PARTS, SourceMediaInput

SOURCE_BASIS_VERSION: Final = "agent_source_basis_v1"
_CONTEXT_USES = {
    "provider": frozenset({"creation", "external_processing"}),
    "render": frozenset({"creation", "export"}),
}
SourceKind = Literal["research", "vision"]
_VISUAL_PARTS: TypeAdapter[list[SourceMediaInput]] = TypeAdapter(
    Annotated[list[SourceMediaInput], Field(min_length=1, max_length=MAX_VISION_PARTS)]
)


class AgentSourceOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: UUID
    kind: SourceKind
    snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    formal_read: FormalSourceReadRef | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


def _source_key(origin: AgentSourceOrigin) -> tuple[UUID, SourceKind, str]:
    formal = origin.formal_read
    return (
        origin.turn_id, origin.kind, content_hash(formal.model_dump(mode="json")) if formal else "",
    )


def _library_key(ref: LibraryReference) -> tuple[str, str, UUID, UUID, str]:
    return (ref.scope, ref.kind, ref.doc_id, ref.revision_id, str(ref.chunk_id or ""))


class AgentSourceBasis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["agent_source_basis_v1"] = SOURCE_BASIS_VERSION
    origins: tuple[AgentSourceOrigin, ...] = Field(default=(), max_length=128)
    library_refs: tuple[LibraryReference, ...] = Field(
        default=(), max_length=128, exclude_if=lambda refs: not refs,
    )
    asset_reads: tuple[AssetSourceRead, ...] = Field(
        default=(), max_length=128, exclude_if=lambda ids: not ids,
    )

    @property
    def has_sources(self) -> bool:
        return bool(self.origins or self.library_refs or self.asset_reads)

    def includes_library_reference(self, ref: LibraryReference) -> bool:
        return any(current.same_source(ref) for current in self.library_refs)

    @model_validator(mode="after")
    def canonical_origins(self) -> Self:
        identities = [_source_key(source) for source in self.origins]
        if identities != sorted(set(identities)):
            raise ValueError("Sources must be unique and in canonical order")
        library_ids = [_library_key(ref) for ref in self.library_refs]
        if library_ids != sorted(set(library_ids)):
            raise ValueError("Library references must be unique and in canonical order")
        if self.asset_reads != tuple(sorted(set(self.asset_reads), key=asset_source_key)):
            raise ValueError("Asset reads must be unique and in canonical order")
        hashes: dict[tuple[UUID, SourceKind], str] = {}
        for source in self.origins:
            if hashes.setdefault((source.turn_id, source.kind), source.snapshot_hash) != (
                source.snapshot_hash
            ):
                raise ValueError("A source origin must have one frozen content hash")
        return self


def _unproven() -> ValidationAppError:
    return ValidationAppError(
        "无法核对派生内容的完整来源", details={"code": "CONTEXT_SOURCE_UNPROVEN"},
    )


def read_source_basis(raw: object) -> AgentSourceBasis:
    # An explicit empty record is a fact. A missing record cannot certify a historical reply.
    if not isinstance(raw, dict) or not {"version", "origins"} <= raw.keys():
        raise _unproven()
    try:
        return AgentSourceBasis.model_validate(raw)
    except ValidationError as exc:
        raise _unproven() from exc


def merge_source_bases(*bases: AgentSourceBasis) -> AgentSourceBasis:
    origins: dict[tuple[UUID, SourceKind, str], AgentSourceOrigin] = {}
    library: dict[tuple[str, str, UUID, UUID, str], LibraryReference] = {}
    assets: set[AssetSourceRead] = set()
    for basis in bases:
        assets.update(basis.asset_reads)
        for source in basis.origins:
            key = _source_key(source)
            if key in origins and origins[key] != source:
                raise _unproven()
            origins[key] = source
        for ref in basis.library_refs:
            ref_key = _library_key(ref)
            prior = library.get(ref_key)
            if prior is not None and prior.content_hash != ref.content_hash:
                raise _unproven()
            if prior is None or prior.origin_turn_id is None:
                library[ref_key] = ref
    try:
        return AgentSourceBasis(
            origins=tuple(origins[key] for key in sorted(origins)),
            library_refs=tuple(library[ref_key] for ref_key in sorted(library)),
            asset_reads=tuple(sorted(assets, key=asset_source_key)),
        )
    except ValidationError as exc:
        raise _unproven() from exc


def direct_source_basis(turn: DirectorTurn, kind: SourceKind) -> AgentSourceBasis:
    snapshot = turn.intent_snapshot.get(kind)
    if not isinstance(snapshot, dict) or not snapshot:
        raise _unproven()
    return AgentSourceBasis(origins=(
        AgentSourceOrigin(turn_id=turn.id, kind=kind, snapshot_hash=content_hash(snapshot)),
    ))


type StoryMember = tuple[Literal["episode", "scene", "shot"], UUID]
type StoryPath = list[tuple[StoryEntityVersion, tuple[UUID, ...]]]
_GENERATED_STORY_COMMANDS = {
    "episode": frozenset({"story.upsert_episode"}),
    "scene": frozenset({"story.upsert_scene"}),
    "shot": frozenset({
        "story.upsert_shot", "shot.update_image_prompt", "shot.update_video_prompt",
    }),
}


async def _story_derivations(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    members: Sequence[StoryEntityVersion],
) -> list[StoryPath]:
    """Follow committed structural edges while retaining both sides of a merge."""
    paths: list[StoryPath] = []
    pending: list[StoryPath] = [[(member, ())] for member in members]
    for _ in range(MAX_STORY_DERIVATION_DEPTH + 1):
        if not pending:
            return paths
        events = list(await session.scalars(select(EventLog).where(
            EventLog.project_id == project.id,
            EventLog.event_type == STORY_CONTENT_DERIVED_EVENT,
            EventLog.aggregate_id.in_({path[-1][0].id for path in pending}),
        ).order_by(EventLog.event_id).limit(1025)))
        if len(events) > 1024:
            raise _unproven()
        by_target: dict[UUID, list[EventLog]] = {}
        for row in events:
            by_target.setdefault(row.aggregate_id, []).append(row)
        following: list[StoryPath] = []
        for chain in pending:
            target, path = chain[-1]
            copied = False
            for row in by_target.get(target.id, []):
                try:
                    edge = StoryDerivationReceipt.model_validate(row.payload)
                except ValidationError as exc:
                    raise _unproven() from exc
                if (
                    row.schema_version != 1 or row.actor_id != actor_id
                    or row.aggregate_type != target.kind
                    or (edge.target.kind, edge.target.id) != (target.kind, target.id)
                ):
                    raise _unproven()
                if edge.operation == "scene_merge" and edge.target.version > target.version:
                    continue
                if (
                    edge.target.version > target.version or row.event_id in path
                    or len(path) >= MAX_STORY_DERIVATION_DEPTH
                ):
                    raise _unproven()
                if edge.operation != "scene_merge":
                    if copied:
                        raise _unproven()
                    copied = True
                following.append([*chain, (edge.source, (*path, row.event_id))])
            if not copied:
                paths.append(chain)
        if len(paths) + len(following) > 1024:
            raise _unproven()
        pending = following
    raise _unproven()


def _applied_members(
    receipt: dict[str, object], expected: dict[StoryMember, StoryEntityVersion],
) -> dict[StoryMember, StoryEntityVersion]:
    episodes = receipt.get("episodes")
    if not isinstance(episodes, dict) or not episodes:
        raise _unproven()
    found = {}
    for episode in episodes.values():
        if not isinstance(episode, dict):
            raise _unproven()
        for key, root in expected.items():
            identity = str(root.id)
            if root.kind == "episode":
                if episode.get("episode_id") != identity:
                    continue
                version = episode.get("episode_version")
            else:
                ids = episode.get(f"{root.kind}_ids")
                versions = episode.get(f"{root.kind}_versions")
                if not isinstance(ids, list) or not isinstance(versions, dict):
                    raise _unproven()
                if identity not in ids and identity not in versions:
                    continue
                if ids.count(identity) != 1:
                    raise _unproven()
                version = versions.get(identity)
            if type(version) is not int or not 1 <= version <= root.version or key in found:
                raise _unproven()
            found[key] = StoryEntityVersion(kind=root.kind, id=root.id, version=version)
    return found


async def _story_apply_items(
    session: AsyncSession, *, project: Project, actor_id: UUID, receipt: dict[str, object],
    action: Literal["create", "update"],
    mixed_revision: bool = False,
) -> list[DirectorProposalItem]:
    raw_ids = receipt.get("proposal_item_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise _unproven()
    try:
        proposal_id = UUID(str(receipt.get("proposal_id")))
        item_ids = {UUID(str(item)) for item in raw_ids}
    except ValueError as exc:
        raise _unproven() from exc
    proposal = await session.scalar(select(DirectorProposal).where(
        DirectorProposal.id == proposal_id, DirectorProposal.project_id == project.id,
        DirectorProposal.scope_type == "project", DirectorProposal.scope_entity_id == project.id,
        DirectorProposal.created_by == actor_id,
    ))
    items = list(await session.scalars(select(DirectorProposalItem).where(
        DirectorProposalItem.proposal_id == proposal_id,
        DirectorProposalItem.project_id == project.id,
    )))
    if (
        proposal is None or {item.id for item in items} != item_ids or len(item_ids) != len(raw_ids)
        or any(
            item.status != "accepted" or item.payload.get("action") not in
            ({"create", "update"} if mixed_revision else {action}) for item in items
        )
    ):
        raise _unproven()
    return items


async def _approved_story_attempt_plan(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    attempt: DirectorBusinessFlowStepAttempt,
) -> tuple[DirectorMasterRunPlan, UUID]:
    from app.director.complete_film_plan import SCHEMA_VERSION
    from app.director.master_runs import PLAN_COMMAND, plan_hash

    if attempt.command_key != f"flow:{attempt.step_id}:{attempt.attempt_no}":
        raise _unproven()
    found = (await session.execute(select(
        DirectorMasterRunPlan, DirectorMasterRun.source_thread_id, DirectorProposalItem,
    ).join(
        DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id,
    ).join(
        DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
    ).where(
        DirectorMasterRunPlan.id == attempt.plan_id,
        DirectorMasterRunPlan.revision == attempt.plan_revision,
        DirectorMasterRunPlan.project_id == project.id,
        DirectorMasterRunPlan.created_by_actor_id == actor_id,
        DirectorMasterRunPlan.schema_version == SCHEMA_VERSION,
        DirectorMasterRun.id == attempt.supervisor_run_id,
        DirectorMasterRun.project_id == project.id,
        DirectorMasterRun.workspace_id == project.workspace_id,
        DirectorMasterRun.actor_id == actor_id,
        DirectorProposalItem.project_id == project.id,
        DirectorProposalItem.status == "accepted",
        DirectorProposalItem.command == PLAN_COMMAND,
    ))).one_or_none()
    if found is None:
        raise _unproven()
    plan, origin_thread, decision = found
    if (
        plan_hash(plan.schema_version, plan.plan_data) != plan.plan_hash
        or decision.payload.get("plan_id") != str(plan.id)
        or decision.payload.get("plan_hash") != plan.plan_hash
        or decision.payload.get("master_run_id") != str(plan.master_run_id)
    ):
        raise _unproven()
    return plan, origin_thread


async def _story_apply_plan(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    attempt: DirectorBusinessFlowStepAttempt, receipt: dict[str, object],
) -> tuple[DirectorMasterRunPlan, UUID] | None:
    from app.director.complete_film_plan import CompleteFilmPlanInput

    items = await _story_apply_items(
        session, project=project, actor_id=actor_id, receipt=receipt, action="create",
    )
    keys = {str(item.payload.get("idempotency_key")) for item in items}
    if len(keys) != 1:
        raise _unproven()
    if keys != {attempt.command_key}:
        # A later plan reused these already accepted items and did not create the rows.
        return None
    plan, origin_thread = await _approved_story_attempt_plan(
        session, project=project, actor_id=actor_id, attempt=attempt,
    )
    try:
        story = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
    except ValidationError as exc:
        raise _unproven() from exc
    text = story.combined_story
    digest = sha256(text.encode()).hexdigest()
    documents = [item for item in items if item.command == "story.set_script_document"]
    if (
        len(documents) != 1 or documents[0].payload.get("raw_text") != text
        or documents[0].payload.get("content_hash") != digest
        or any(item.command not in {
            "story.set_script_document", "story.upsert_episode", "story.upsert_scene",
            "story.upsert_shot",
        } for item in items)
    ):
        raise _unproven()
    episodes = receipt["episodes"]
    if not isinstance(episodes, dict) or set(episodes) != {
        str(episode.episode_number) for episode in story.episodes
    } or any(
        not isinstance(raw := episodes[str(episode.episode_number)], dict)
        or raw.get("story_hash") != digest
        or raw.get("episode_draft_hash") != sha256(episode.story_markdown.encode()).hexdigest()
        for episode in story.episodes
    ):
        raise _unproven()
    return plan, origin_thread


async def _story_update_plan(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    attempt: DirectorBusinessFlowStepAttempt, receipt: dict[str, object],
    changes: Sequence[FilmStoryUpdateReceipt],
    additions: Sequence[FilmStoryAdditionReceipt],
) -> DirectorMasterRunPlan:
    from app.director.complete_film_plan import (
        CompleteFilmPlanInput,
        FilmStoryUpdatePreview,
        film_story_document,
    )
    from app.director.proposal_commands import (
        FILM_STORY_ADDITION_PAYLOAD,
        FILM_STORY_DOCUMENT_PAYLOAD,
        FILM_STORY_UPDATE_PAYLOAD,
        film_story_addition_id,
    )

    plan, _ = await _approved_story_attempt_plan(
        session, project=project, actor_id=actor_id, attempt=attempt,
    )
    try:
        film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
        previews = TypeAdapter(list[FilmStoryUpdatePreview]).validate_python(
            plan.plan_data.get("story_update_previews"),
        )
    except ValidationError as exc:
        raise _unproven() from exc
    old = {preview.before.entity_id: preview for preview in previews}
    updates = {update.before.entity_id: update for update in film.story_updates}
    if len(changes) != len(updates) or old.keys() != updates.keys() or {
        change.before.entity_id for change in changes
    } != updates.keys():
        raise _unproven()
    if [added.addition for added in additions] != film.story_additions:
        raise _unproven()
    proposal_refs = {
        *(change.proposal_item_id for change in changes if change.proposal_item_id),
        *(item for added in additions for item in added.proposal_item_ids),
    }
    items: list[DirectorProposalItem] = []
    if proposal_refs:
        items = await _story_apply_items(
            session, project=project, actor_id=actor_id, receipt=receipt, action="update",
            mixed_revision=bool(additions),
        )
        if {str(item.payload.get("idempotency_key")) for item in items} != {attempt.command_key}:
            raise _unproven()
    elif "proposal_id" in receipt or "proposal_item_ids" in receipt:
        raise _unproven()
    by_item = {item.id: item for item in items}
    for added in additions:
        addition = added.addition
        positions: list[int | None] = (
            [None, *(shot.shot_number for shot in addition.shots)]
            if isinstance(addition, FilmSceneAddition) else [addition.shot.shot_number]
        )
        for position, member, item_id in zip(
            positions, added.members, added.proposal_item_ids, strict=True,
        ):
            item = by_item.get(item_id)
            identity = film_story_addition_id(project.id, attempt.command_key, addition, position)
            if (
                item is None or item.command != f"story.upsert_{member.kind}"
                or item.expected_target_version is not None
                or item.payload.get("action") != "create"
                or item.payload.get("key") != str(identity)
                or item.payload.get("shot_number") != position
                or item.payload.get(FILM_STORY_ADDITION_PAYLOAD) != addition.model_dump(mode="json")
                or member.entity_id != identity or member.version != 1
                or not _applied_members(receipt, {
                    (member.kind, identity): StoryEntityVersion(
                        kind=member.kind, id=identity, version=member.version,
                    ),
                })
            ):
                raise _unproven()
    for change in changes:
        update = updates[change.before.entity_id]
        previous = old[change.before.entity_id]
        approved = update.after
        body, prompts = True, False
        if isinstance(previous.before_text, ShotStoryText) and isinstance(approved, ShotStoryText):
            body = (previous.before_text.visual_description, previous.before_text.dialogue) != (
                approved.visual_description, approved.dialogue,
            )
            prompts = (previous.before_text.image_prompt, previous.before_text.video_prompt) != (
                approved.image_prompt, approved.video_prompt,
            )
        expected = update.before.model_copy(update={
            "version": update.before.version + int(body) + int(prompts),
            "text_hash": film_story_text_hash(approved),
        })
        if (
            change.before != update.before or change.after != expected
            or previous.before != update.before or previous.after != approved
            or film_story_text_hash(previous.before_text) != update.before.text_hash
            or (change.proposal_item_id is not None) != body
        ):
            raise _unproven()
        if change.proposal_item_id is not None:
            item = by_item.get(change.proposal_item_id)
            if (
                item is None or item.command != f"story.upsert_{update.before.kind}"
                or item.payload.get("action") != "update"
                or item.expected_target_version != update.before.version
                or item.payload.get(FILM_STORY_UPDATE_PAYLOAD) != update.model_dump(mode="json")
            ):
                raise _unproven()
    before = plan.plan_data.get("story_before")
    document = receipt.get("document")
    if not isinstance(document, dict) or not isinstance(before, dict):
        raise _unproven()
    original_document = film_story_document(before)
    if items:
        document_items = [item for item in items if item.command == "story.set_script_document"]
        raw = film.combined_story
        digest = sha256(raw.encode()).hexdigest()
        document_changed = digest != original_document["story_hash"]
        if len(document_items) != int(document_changed) or (
            len(items) != len(proposal_refs) + len(document_items)
            or document.get("story_hash") != digest
        ):
            raise _unproven()
        if document_changed:
            [document_item] = document_items
            if (
                document_item.payload.get(FILM_STORY_DOCUMENT_PAYLOAD) != original_document
                or document_item.payload.get("action") != "update"
                or document_item.payload.get("raw_text") != raw
                or document.get("script_document_id") == original_document["script_document_id"]
            ):
                raise _unproven()
        elif document != original_document:
            raise _unproven()
        try:
            script_id = UUID(str(document.get("script_document_id")))
        except ValueError as exc:
            raise _unproven() from exc
        script = await session.scalar(select(ScriptDocument).where(
            ScriptDocument.id == script_id, ScriptDocument.project_id == project.id,
            ScriptDocument.imported_by == actor_id,
        ))
        if (
            script is None or script.raw_text != raw
            or script.content_hash != document["story_hash"]
            or script.version != document.get("script_version")
        ):
            raise _unproven()
    elif document != original_document:
        raise _unproven()
    return plan


async def _accepted_story_item(
    session: AsyncSession, *, project: Project, actor_id: UUID, target: StoryEntityVersion,
    proposal_id: UUID, item_id: UUID,
) -> tuple[DirectorProposal, DirectorProposalItem]:
    row = (await session.execute(select(DirectorProposal, DirectorProposalItem).join(
        DirectorProposalItem, DirectorProposalItem.proposal_id == DirectorProposal.id,
    ).where(
        DirectorProposal.id == proposal_id, DirectorProposal.project_id == project.id,
        DirectorProposal.created_by == actor_id, DirectorProposalItem.id == item_id,
        DirectorProposalItem.project_id == project.id, DirectorProposalItem.status == "accepted",
        DirectorProposalItem.command.in_(_GENERATED_STORY_COMMANDS[target.kind]),
    ))).one_or_none()
    if row is None:
        raise _unproven()
    proposal, item = row
    if (
        item.expected_target_version is not None and item.expected_target_version >= target.version
        or (
            item.command.startswith("shot.update_")
            and item.payload.get("shot_id") != str(target.id)
        )
    ):
        raise _unproven()
    return proposal, item


async def _require_story_author(
    session: AsyncSession, *, project: Project, actor_id: UUID, receipt: StoryAuthoredReceipt,
) -> None:
    if receipt.operation == "script_import":
        script = await session.scalar(select(ScriptDocument.id).where(
            ScriptDocument.id == receipt.script_document_id,
            ScriptDocument.project_id == project.id, ScriptDocument.imported_by == actor_id,
            ScriptDocument.version == receipt.script_version,
            ScriptDocument.content_hash == receipt.input_hash,
        ))
        if script is None:
            raise _unproven()
        return
    assert receipt.proposal_id is not None and receipt.proposal_item_id is not None
    _, accepted = await _accepted_story_item(
        session, project=project, actor_id=actor_id, target=receipt.target,
        proposal_id=receipt.proposal_id, item_id=receipt.proposal_item_id,
    )
    if (
        accepted.payload.get("action") != "create"
        or accepted.payload.get("_story_request_fingerprint") != receipt.input_hash
    ):
        raise _unproven()


async def _generated_story_basis(
    session: AsyncSession, *, project: Project, actor_id: UUID, target: StoryEntityVersion,
    proposal_id: UUID, item_id: UUID, source_turn_id: UUID,
) -> tuple[UUID, AgentSourceBasis]:
    proposal, _ = await _accepted_story_item(
        session, project=project, actor_id=actor_id, target=target,
        proposal_id=proposal_id, item_id=item_id,
    )
    turns = list(await session.scalars(select(DirectorTurn).where(
        DirectorTurn.proposal_id == proposal.id,
        DirectorTurn.project_id == project.id, DirectorTurn.workspace_id == project.workspace_id,
        DirectorTurn.actor_id == actor_id,
    ).limit(2).execution_options(populate_existing=True)))
    if len(turns) != 1 or turns[0].id != source_turn_id or turns[0].thread_id != proposal.thread_id:
        raise _unproven()
    turn = turns[0]
    if turn.turn_kind != "agent" and (
        turn.turn_kind != "workflow" or turn.scope_type != "story"
        or turn.scope_entity_id != project.id
        or turn.request_summary.get("task") != "story_draft_generation"
        or await session.scalar(select(DirectorThread.id).where(
            DirectorThread.id == proposal.thread_id, DirectorThread.project_id == project.id,
            DirectorThread.created_by == actor_id, DirectorThread.scope_type == "project",
            DirectorThread.scope_entity_id == project.id,
        )) is None
    ):
        raise _unproven()
    return proposal.thread_id, read_source_basis(turn.response_summary.get(PLAN_SOURCE_BASIS))


async def _detached_shot_basis(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    saved: EventLog, receipt: ShotSuggestionDesignSaved,
) -> tuple[UUID, AgentSourceBasis]:
    selected = await session.scalar(select(EventLog).where(
        EventLog.event_id == receipt.selection_event_id, EventLog.project_id == project.id,
        EventLog.actor_id == actor_id, EventLog.aggregate_type == "shot",
        EventLog.aggregate_id == receipt.target.id, EventLog.schema_version == 1,
        EventLog.event_type == SHOT_SUGGESTION_SELECTED_EVENT,
        EventLog.occurred_at <= saved.occurred_at,
    ))
    if selected is None:
        raise _unproven()
    try:
        selection = ShotSuggestionDraftSelection.model_validate(selected.payload)
    except ValidationError as exc:
        raise _unproven() from exc
    if selection.ref != receipt.ref or selection.base_shot_version >= receipt.target.version:
        raise _unproven()
    discarded = await session.scalar(select(EventLog.id).where(
        EventLog.project_id == project.id, EventLog.actor_id == actor_id,
        EventLog.aggregate_id == receipt.target.id, EventLog.aggregate_type == "shot",
        EventLog.event_type == SHOT_SUGGESTION_DISCARDED_EVENT,
        EventLog.payload["selection_event_id"].as_string() == str(selected.event_id),
        EventLog.occurred_at <= saved.occurred_at,
    ).limit(1))
    turn = await session.scalar(select(DirectorTurn).join(
        DirectorThread, DirectorThread.id == DirectorTurn.thread_id,
    ).where(
        DirectorTurn.project_id == project.id, DirectorTurn.workspace_id == project.workspace_id,
        DirectorTurn.actor_id == actor_id, DirectorTurn.id == receipt.ref.turn_id,
        DirectorTurn.turn_kind == "workflow", DirectorTurn.scope_type == "shot",
        DirectorTurn.scope_entity_id == receipt.target.id, DirectorTurn.proposal_id.is_(None),
        DirectorTurn.transport_status == "succeeded",
        DirectorThread.project_id == project.id, DirectorThread.created_by == actor_id,
        DirectorThread.scope_type == "project", DirectorThread.scope_entity_id == project.id,
    ).execution_options(populate_existing=True))
    if discarded is not None or turn is None or turn.thread_id is None:
        raise _unproven()
    output_hash = receipt.ref.output_hash
    if (
        turn.request_summary.get("task") != "shot_director_suggestion"
        or turn.output_hash != output_hash or content_hash(turn.output_snapshot) != output_hash
        or turn.response_summary.get("user_decision") != {
            "decision": "accept", "accepted_operation_indices": [0],
            "rejected_operation_indices": [], "output_hash": output_hash,
        }
    ):
        raise _unproven()
    return turn.thread_id, read_source_basis(turn.response_summary.get(PLAN_SOURCE_BASIS))


async def _story_event_sources(
    session: AsyncSession, *, project: Project, actor_id: UUID, paths: Sequence[StoryPath],
) -> list[GeneratedStoryReadRef | DetachedShotReadRef]:
    identities = {vertex.id for path in paths for vertex, _ in path}
    events = list(await session.scalars(select(EventLog).where(
        EventLog.project_id == project.id, EventLog.aggregate_id.in_(identities),
        EventLog.event_type.in_({
            STORY_CONTENT_AUTHORED_EVENT, STORY_CONTENT_GENERATED_EVENT,
            SHOT_SUGGESTION_SAVED_EVENT,
        }),
    ).order_by(EventLog.event_id).limit(4097)))
    if len(events) > 4096:
        raise _unproven()
    type StoryEvent = StoryAuthoredReceipt | StoryGeneratedReceipt | ShotSuggestionDesignSaved
    grouped: dict[UUID, list[tuple[EventLog, StoryEvent]]] = {}
    evidence: StoryEvent
    for event in events:
        try:
            if event.event_type == STORY_CONTENT_AUTHORED_EVENT:
                evidence = StoryAuthoredReceipt.model_validate(event.payload)
            elif event.event_type == SHOT_SUGGESTION_SAVED_EVENT:
                evidence = ShotSuggestionDesignSaved.model_validate(event.payload)
            else:
                evidence = StoryGeneratedReceipt.model_validate(event.payload)
        except ValidationError as exc:
            raise _unproven() from exc
        if (
            event.schema_version != 1 or event.actor_id != actor_id
            or event.aggregate_type != evidence.target.kind
            or event.aggregate_id != evidence.target.id
        ):
            raise _unproven()
        grouped.setdefault(event.aggregate_id, []).append((event, evidence))

    result: list[GeneratedStoryReadRef | DetachedShotReadRef] = []
    checked: dict[UUID, AgentSourceBasis] = {}
    for path in paths:
        observed = path[0][0]
        for vertex, edges in path:
            for event, evidence in grouped.get(vertex.id, []):
                if vertex.kind != evidence.target.kind:
                    raise _unproven()
                if evidence.target.version > vertex.version:
                    continue
                if isinstance(evidence, StoryAuthoredReceipt):
                    await _require_story_author(
                        session, project=project, actor_id=actor_id, receipt=evidence,
                    )
                    continue
                if isinstance(evidence, ShotSuggestionDesignSaved):
                    if not evidence.prompt_hashes:
                        continue
                    if event.event_id not in checked:
                        _, checked[event.event_id] = await _detached_shot_basis(
                            session, project=project, actor_id=actor_id, saved=event,
                            receipt=evidence,
                        )
                    result.append(DetachedShotReadRef(
                        observed=observed, changed=evidence.target, derivation_event_ids=edges,
                        save_event_id=event.event_id,
                        selection_event_id=evidence.selection_event_id,
                        draft=evidence.ref, source_basis_hash=content_hash(
                            checked[event.event_id].model_dump(mode="json"),
                        ),
                    ))
                    continue
                if evidence.source_turn_id is None:
                    raise _unproven()
                if event.event_id not in checked:
                    _, checked[event.event_id] = await _generated_story_basis(
                        session, project=project, actor_id=actor_id, target=evidence.target,
                        proposal_id=evidence.proposal_id, item_id=evidence.proposal_item_id,
                        source_turn_id=evidence.source_turn_id,
                    )
                result.append(GeneratedStoryReadRef(
                    observed=observed, changed=evidence.target, derivation_event_ids=edges,
                    event_id=event.event_id, proposal_id=evidence.proposal_id,
                    proposal_item_id=evidence.proposal_item_id,
                    source_turn_id=evidence.source_turn_id,
                    source_basis_hash=content_hash(checked[event.event_id].model_dump(mode="json")),
                ))
    return result


async def read_formal_story_refs(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    members: Sequence[StoryEntityVersion],
) -> tuple[StorySourceReadRef, ...]:
    """Bind actual returned records to original successful Apply receipts."""
    if not members:
        return ()
    paths = await _story_derivations(session, project=project, actor_id=actor_id, members=members)
    vertices = (member for path in paths for member, _ in path)
    expected = {
        (vertex.kind, vertex.id): vertex for vertex in sorted(vertices, key=lambda row: row.version)
    }
    attempts = list(await session.scalars(select(DirectorBusinessFlowStepAttempt).where(
        DirectorBusinessFlowStepAttempt.project_id == project.id,
        DirectorBusinessFlowStepAttempt.action_key == "complete_film.apply_story",
        DirectorBusinessFlowStepAttempt.status == "succeeded",
    ).order_by(DirectorBusinessFlowStepAttempt.created_at, DirectorBusinessFlowStepAttempt.id)
        .limit(257)))
    if len(attempts) > 256:
        raise _unproven()
    claimed: set[StoryMember] = set()
    created: set[StoryMember] = set()
    claimed_updates: set[tuple[StoryMember, str]] = set()
    original_updates: set[tuple[StoryMember, str]] = set()
    origins: dict[StoryMember, list[FormalStoryReadRef]] = {}
    for attempt in attempts:
        receipt = attempt.receipt_ref
        if not isinstance(receipt, dict):
            raise _unproven()
        if "story_update_receipts" in receipt:
            try:
                changes = TypeAdapter(list[FilmStoryUpdateReceipt]).validate_python(
                    receipt["story_update_receipts"],
                )
                additions = TypeAdapter(list[FilmStoryAdditionReceipt]).validate_python(
                    receipt.get("story_addition_receipts", []),
                )
            except ValidationError as exc:
                raise _unproven() from exc
            matching = {}
            for after in [*(change.after for change in changes),
                          *(member for added in additions for member in added.members)]:
                key = (after.kind, after.entity_id)
                root = expected.get(key)
                if root is not None and after.version <= root.version:
                    matching[key] = StoryEntityVersion(
                        kind=after.kind, id=after.entity_id, version=after.version,
                    )
            if not matching:
                continue
            command = receipt.get("story_update_command_key")
            if not isinstance(command, str):
                raise _unproven()
            claimed_updates.update((key, command) for key in matching)
            if command != attempt.command_key:
                continue
            plan = await _story_update_plan(
                session, project=project, actor_id=actor_id, attempt=attempt,
                receipt=receipt, changes=changes, additions=additions,
            )
            original_updates.update((key, command) for key in matching)
        elif "episodes" in receipt and set(receipt) <= {"episodes", "document"}:
            # existing_story_receipt recorded matching input, with no adopted proposal.
            continue
        else:
            matching = _applied_members(receipt, expected)
            if not matching:
                continue
            claimed.update(matching)
            origin = await _story_apply_plan(
                session, project=project, actor_id=actor_id, attempt=attempt, receipt=receipt,
            )
            if origin is None:
                continue
            plan, _ = origin
            if created.intersection(matching):
                raise _unproven()
            created.update(matching)
        read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
        for applied_key, applied in matching.items():
            entries = origins.setdefault(applied_key, [])
            if any(entry.applied.version == applied.version for entry in entries):
                raise _unproven()
            entries.append(FormalStoryReadRef(
                observed=applied, applied=applied, derivation_event_ids=(),
                attempt_id=attempt.id, command_key=attempt.command_key,
                receipt_hash=content_hash(receipt), plan_id=plan.id,
                plan_revision=plan.revision, plan_hash=plan.plan_hash,
            ))
    if created != claimed or original_updates != claimed_updates:
        raise _unproven()
    applied_refs = tuple(
        ref.model_copy(update={"observed": member, "derivation_event_ids": path})
        for chain in paths
        for member, _ in chain[:1]
        for vertex, path in chain
        for ref in origins.get((vertex.kind, vertex.id), [])
        if ref.applied.version <= vertex.version
    )
    generated = await _story_event_sources(session, project=project, actor_id=actor_id, paths=paths)
    return tuple(dict.fromkeys((*applied_refs, *generated)))


async def require_formal_story_refs(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    refs: Sequence[StorySourceReadRef],
) -> None:
    if refs:
        actual = await read_formal_story_refs(
            session, project=project, actor_id=actor_id,
            members=list(dict.fromkeys(ref.observed for ref in refs)),
        )
        if not set(refs).issubset(actual):
            raise _unproven()


async def _formal_story_plan_scope(
    session: AsyncSession, *, project: Project, actor_id: UUID, ref: FormalStoryReadRef,
) -> tuple[DirectorMasterRunPlan, UUID]:
    row = (await session.execute(select(
        DirectorMasterRunPlan, DirectorMasterRun.source_thread_id,
    ).join(
        DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id,
    ).where(
        DirectorMasterRunPlan.id == ref.plan_id, DirectorMasterRunPlan.project_id == project.id,
        DirectorMasterRunPlan.revision == ref.plan_revision,
        DirectorMasterRunPlan.plan_hash == ref.plan_hash,
        DirectorMasterRun.project_id == project.id,
        DirectorMasterRun.workspace_id == project.workspace_id,
        DirectorMasterRun.actor_id == actor_id,
    ))).one_or_none()
    if row is None:
        raise _unproven()
    return row[0], row[1]


def _story_basis_key(ref: FormalSourceReadRef) -> tuple[str, UUID]:
    if isinstance(ref, (FormalStoryReadRef, FormalEditReadRef)):
        return "plan", ref.plan_id
    if isinstance(ref, DetachedShotReadRef):
        return "turn", ref.draft.turn_id
    return "turn", ref.source_turn_id


async def _story_ref_origin(
    session: AsyncSession, *, project: Project, actor_id: UUID, ref: FormalSourceReadRef,
) -> tuple[UUID, AgentSourceBasis]:
    if isinstance(ref, FormalEditReadRef):
        from app.director.formal_edit_sources import read_applied_edit_sources

        found = await read_applied_edit_sources(
            session, project=project, actor_id=actor_id, edit_session_id=ref.edit_session_id,
            timeline_version=ref.timeline_version, timeline_hash=ref.timeline_hash,
        )
        matches = [source for source in found if source.reference == ref]
        if len(matches) != 1:
            raise _unproven()
        source = matches[0]
        return source.thread_id, await _plan_origin_basis(
            session, plan=source.plan, project=project,
            actor_id=actor_id, thread_id=source.thread_id,
        )
    if isinstance(ref, FormalStoryReadRef):
        plan, thread = await _formal_story_plan_scope(
            session, project=project, actor_id=actor_id, ref=ref,
        )
        return thread, await _plan_origin_basis(
            session, plan=plan, project=project, actor_id=actor_id, thread_id=thread,
        )
    if isinstance(ref, DetachedShotReadRef):
        saved = await session.scalar(select(EventLog).where(
            EventLog.project_id == project.id, EventLog.actor_id == actor_id,
            EventLog.aggregate_id == ref.changed.id, EventLog.aggregate_type == "shot",
            EventLog.event_id == ref.save_event_id, EventLog.schema_version == 1,
            EventLog.event_type == SHOT_SUGGESTION_SAVED_EVENT,
        ))
        if saved is None:
            raise _unproven()
        try:
            receipt = ShotSuggestionDesignSaved.model_validate(saved.payload)
        except ValidationError as exc:
            raise _unproven() from exc
        if (
            not receipt.prompt_hashes or receipt.target != ref.changed or receipt.ref != ref.draft
            or receipt.selection_event_id != ref.selection_event_id
        ):
            raise _unproven()
        thread, basis = await _detached_shot_basis(
            session, project=project, actor_id=actor_id, saved=saved, receipt=receipt,
        )
    else:
        thread, basis = await _generated_story_basis(
            session, project=project, actor_id=actor_id, target=ref.changed,
            proposal_id=ref.proposal_id, item_id=ref.proposal_item_id,
            source_turn_id=ref.source_turn_id,
        )
    if ref.source_basis_hash != content_hash(basis.model_dump(mode="json")):
        raise _unproven()
    return thread, basis


async def formal_story_source_basis(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    refs: Sequence[FormalSourceReadRef],
) -> AgentSourceBasis:
    """Bind each original source to a real read; the per-call receipt retains every row."""
    attached: list[AgentSourceBasis] = []
    for ref in {_story_basis_key(ref): ref for ref in refs}.values():
        _, basis = await _story_ref_origin(
            session, project=project, actor_id=actor_id, ref=ref,
        )
        for origin in basis.origins:
            attached.append(AgentSourceBasis(
                origins=(origin.model_copy(update={"formal_read": ref}),),
            ))
        if basis.library_refs or basis.asset_reads:
            attached.append(AgentSourceBasis(
                library_refs=basis.library_refs, asset_reads=basis.asset_reads,
            ))
    return merge_source_bases(*attached)


async def vision_revision_basis(
    session: AsyncSession, *, project_id: UUID, parts: list[SourceMediaInput],
) -> list[str]:
    revisions = await vision_source_revisions(
        session, project_id=project_id,
        artifact_ids=[part.artifact_id for part in parts if part.kind == "artifact"],
        file_revision_ids=tuple(part.file_revision_id for part in parts if part.kind == "file"),
    )
    for part in parts:
        if part.kind == "public_asset":
            _, stamp = await public_visual_source(session, project_id, part)
            revisions.append(stamp)
    return sorted(revisions)


type ResolvedVisionSource = tuple[SourceMediaInput, MediaSource | FileVisualSource]


async def _require_vision_source(
    session: AsyncSession, *, project: Project, snapshot: dict[str, object],
    model_resolution: dict[str, object],
) -> tuple[dict[str, object], list[ResolvedVisionSource]]:
    try:
        parts = _VISUAL_PARTS.validate_python(snapshot.get("parts"))
    except ValidationError as exc:
        raise _unproven() from exc
    admission = await director_egress_decision(
        session, project=project, resolution=model_resolution, vision=True,
    )
    if not admission.allowed:
        raise ValidationAppError(
            "当前目的地无法使用画面派生内容", details={"code": admission.reason_code},
        )
    resolved = [
        (part, await resolve_visual_source(session, project.id, part, lock=True))
        for part in parts
    ]
    revisions = await vision_revision_basis(session, project_id=project.id, parts=parts)
    if revisions != snapshot.get("source_revisions"):
        raise _unproven()
    return {"source_revisions": revisions, "egress": admission.evidence()}, resolved


async def _origin_snapshots(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID | None, ancestry: frozenset[tuple[str, UUID]] = frozenset(),
    library_uses: frozenset[str] = frozenset({"research"}),
    frozen_render: bool = False,
) -> list[tuple[AgentSourceOrigin, dict[str, object]]]:
    await require_asset_reads(session, project.id, basis.asset_reads)
    if basis.library_refs:
        await validate_library_references(
            session, actor_id=actor_id, workspace_id=project.workspace_id, project_id=project.id,
            refs=basis.library_refs, required_uses=library_uses,
            frozen_render=frozen_render,
        )
    if not basis.origins:
        return []
    direct = [source for source in basis.origins if source.formal_read is None]
    if direct and thread_id is None:
        raise _unproven()
    required = {source.turn_id for source in direct}
    turns = {turn.id: turn for turn in await session.scalars(select(DirectorTurn).where(
        DirectorTurn.id.in_(required), DirectorTurn.project_id == project.id,
        DirectorTurn.workspace_id == project.workspace_id, DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id, DirectorTurn.turn_kind == "agent",
    ).execution_options(populate_existing=True))} if required else {}
    if turns.keys() != required:
        raise _unproven()
    snapshots: dict[tuple[UUID, SourceKind], tuple[AgentSourceOrigin, dict[str, object]]] = {}
    for source in direct:
        turn = turns[source.turn_id]
        snapshot = turn.intent_snapshot.get(source.kind)
        if (
            not isinstance(snapshot, dict)
            or content_hash(snapshot) != source.snapshot_hash
            or source not in read_source_basis(turn.response_summary.get("source_basis")).origins
        ):
            raise _unproven()
        snapshots[(source.turn_id, source.kind)] = (source, snapshot)
    qualified: dict[FormalSourceReadRef, list[AgentSourceOrigin]] = {}
    for source in basis.origins:
        if source.formal_read is not None:
            qualified.setdefault(source.formal_read, []).append(source)
    await require_formal_story_refs(
        session, project=project, actor_id=actor_id,
        refs=[ref for ref in qualified if not isinstance(ref, FormalEditReadRef)],
    )
    for ref, sources in qualified.items():
        key = _story_basis_key(ref)
        if key in ancestry or len(ancestry) >= MAX_STORY_DERIVATION_DEPTH:
            raise _unproven()
        origin_thread, original = await _story_ref_origin(
            session, project=project, actor_id=actor_id, ref=ref,
        )
        identities = {(src.turn_id, src.kind, src.snapshot_hash) for src in original.origins}
        if any((src.turn_id, src.kind, src.snapshot_hash) not in identities for src in sources):
            raise _unproven()
        inherited = await _origin_snapshots(
            session, basis=original, project=project, actor_id=actor_id,
            thread_id=origin_thread, ancestry=ancestry | {key}, library_uses=library_uses,
            frozen_render=frozen_render,
        )
        for source, snapshot in inherited:
            identity = (source.turn_id, source.kind)
            prior = snapshots.get(identity)
            if prior is not None and prior[0].snapshot_hash != source.snapshot_hash:
                raise _unproven()
            snapshots[identity] = (source, snapshot)
        if len(snapshots) > 128:
            raise _unproven()
    return [snapshots[key] for key in sorted(snapshots)]


async def require_source_basis(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
    library_uses: frozenset[str] = frozenset({"research"}),
) -> list[dict[str, object]]:
    """Restore origin metadata and decide current permission without sending source media."""
    admissions = []
    for source, snapshot in await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
        library_uses=library_uses,
    ):
        if source.kind == "research":
            proof = await require_discussion_source(
                session, project=project, actor_id=actor_id,
                snapshot=snapshot, resolution=model_resolution,
            )
        else:
            proof, _ = await _require_vision_source(
                session, project=project, snapshot=snapshot, model_resolution=model_resolution,
            )
        admissions.append({"origin": source.model_dump(mode="json"), **proof})
    return admissions


async def authorized_history_vision_sources(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object], turn_ids: set[UUID],
) -> dict[UUID, list[ResolvedVisionSource]]:
    """Read the exact prior vision input under the current actor and destination."""
    origins = tuple(
        origin for origin in basis.origins
        if origin.turn_id in turn_ids and origin.kind == "vision" and origin.formal_read is None
    )
    if {origin.turn_id for origin in origins} != turn_ids:
        raise _unproven()
    resolved: dict[UUID, list[ResolvedVisionSource]] = {}
    for origin, snapshot in await _origin_snapshots(
        session, basis=AgentSourceBasis(origins=origins), project=project,
        actor_id=actor_id, thread_id=thread_id,
    ):
        _, resolved[origin.turn_id] = await _require_vision_source(
            session, project=project, snapshot=snapshot, model_resolution=model_resolution,
        )
    return resolved


def _media_source_blocked() -> ValidationAppError:
    return ValidationAppError(
        "成片要求的上下文来源未允许本次制作或交付",
        details={"code": "SOURCE_USE_BLOCKED"},
    )


def _unsupported_media_source() -> ValidationAppError:
    return ValidationAppError(
        "当前来源无法形成可验证的媒体生产谱系",
        details={"code": "MEDIA_CONTEXT_SOURCE_UNSUPPORTED"},
    )


async def _media_research_files(
    session: AsyncSession, *, project_id: UUID, snapshot: dict[str, object], uses: frozenset[str],
) -> dict[UUID, UUID]:
    raw = snapshot.get("ref")
    try:
        ref = ResearchDiscussionRef.model_validate(raw)
    except ValidationError as exc:
        raise _unproven() from exc
    revision = await session.scalar(select(ResearchResultRevision.id).join(
        ResearchResult, ResearchResult.current_revision_id == ResearchResultRevision.id,
    ).where(
        ResearchResult.id == ref.result_id,
        ResearchResult.project_id == project_id,
        ResearchResult.archived_at.is_(None),
        ResearchResultRevision.result_id == ref.result_id,
        ResearchResultRevision.project_id == project_id,
        ResearchResultRevision.id == ref.revision_id,
        ResearchResultRevision.content_hash == ref.content_hash,
    ).with_for_update(read=True, of=ResearchResult))
    if revision is None:
        raise _media_source_blocked()
    current = await research_source_permissions(
        session, project_id, {revision}, {*uses, "research"}, lock=True,
    )
    original = snapshot.get("source_grants")
    if current is None or not isinstance(original, dict) or current.keys() != original.keys():
        raise _media_source_blocked()
    if not current:
        raise _unsupported_media_source()
    return {UUID(file_id): UUID(rev) for file_id, rev in sorted(current.items())}


async def _media_knowledge_inputs(
    session: AsyncSession, *, project: Project, actor_id: UUID, origin: AgentSourceOrigin,
    snapshot: dict[str, object], offset: int, purpose: Literal["provider", "render"],
) -> list[MediaContextSourceGrant]:
    try:
        ref = KnowledgeDiscussionRef.model_validate(snapshot.get("ref"))
    except ValidationError as exc:
        raise _unproven() from exc
    actor = await session.get(User, actor_id)
    if actor is None:
        raise _unproven()
    admission = await KnowledgeReferenceService(
        session, actor=actor, project_id=project.id, workspace_id=project.workspace_id,
    ).media_context_snapshot(ref.reference_id, ref.revision_id, ref.content_hash, purpose=purpose)

    def access(
        kind: Literal["file", "knowledge_only"], source_projects: dict[UUID, UUID],
    ) -> KnowledgeContextAccess:
        return KnowledgeContextAccess(
            source_kind=kind, source_projects=source_projects,
            knowledge_entry_id=admission.entry_id, knowledge_revision_id=admission.revision_id,
            knowledge_head_revision_id=admission.head_revision_id,
            knowledge_content_hash=admission.content_hash, pins=admission.pins,
        )

    if not admission.has_source_links:
        return [MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            content_hash=admission.content_hash, input_role=f"context:{offset}",
            source_revisions={}, access=access("knowledge_only", {}),
        )]
    if not admission.files:
        raise _unsupported_media_source()
    if offset + len(admission.files) > MAX_MEDIA_CONTEXT_SOURCES:
        raise _unproven()
    return [
        MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            file_revision_id=file.file_revision_id, content_hash=file.content_hash,
            input_role=f"context:{index}", source_revisions={file.subject_id: file.revision_id},
            access=access("file", {file.subject_id: file.project_id}),
        ) for index, file in enumerate(admission.files, offset)
    ]


async def _media_revision_subjects(
    session: AsyncSession, *, project_id: UUID, revisions: set[UUID], current: bool = False,
) -> dict[UUID, tuple[UUID, UUID | None]]:
    query = select(
        SourceUseRevision.id, SourceUseRevision.subject_id, SourceUseSubject.file_revision_id,
    ).join(
        SourceUseSubject, SourceUseSubject.id == SourceUseRevision.subject_id,
    ).where(
        SourceUseRevision.project_id == project_id, SourceUseSubject.project_id == project_id,
        SourceUseRevision.id.in_(revisions),
    )
    if current:
        query = query.where(
            SourceUseSubject.current_revision_id == SourceUseRevision.id,
        ).with_for_update(read=True, of=SourceUseSubject)
    found = {revision: (subject, file) for revision, subject, file in await session.execute(query)}
    if found.keys() != revisions:
        raise _media_source_blocked()
    return found


async def _media_vision_inputs(
    session: AsyncSession, *, project_id: UUID, origin: AgentSourceOrigin,
    snapshot: dict[str, object], offset: int, uses: frozenset[str],
) -> list[MediaContextSourceGrant]:
    try:
        parts = _VISUAL_PARTS.validate_python(snapshot.get("parts"))
        raw_revisions = snapshot.get("source_revisions")
        if not isinstance(raw_revisions, list):
            raise _unproven()
        prior_revisions: set[UUID] = set()
        public_stamps = 0
        for value in raw_revisions:
            if not isinstance(value, str):
                raise _unproven()
            if re.fullmatch(r"[0-9a-f]{64}", value):
                public_stamps += 1
            else:
                prior_revisions.add(UUID(value))
        if public_stamps != sum(part.kind == "public_asset" for part in parts):
            raise _unproven()
    except (ValidationError, TypeError, ValueError) as exc:
        raise _unproven() from exc

    result: list[MediaContextSourceGrant] = []
    admitted_subjects: set[UUID] = set()
    for part in parts:
        if part.kind == "public_asset":
            artifact_id, access, public_revisions = await public_media_context_source(
                session, project_id, part, uses=uses,
            )
            result.append(MediaContextSourceGrant(
                origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
                artifact_id=artifact_id, content_hash=part.expected_content_hash,
                input_role=f"context:{offset + len(result)}", source_revisions=public_revisions,
                access=access,
            ))
            continue
        await resolve_visual_source(session, project_id, part, lock=True)
        revisions = await vision_source_revisions(
            session, project_id=project_id,
            artifact_ids=[part.artifact_id] if part.kind == "artifact" else [],
            file_revision_ids=(part.file_revision_id,) if part.kind == "file" else (),
            required_uses=uses,
        )
        lookup = await _media_revision_subjects(
            session, project_id=project_id, revisions={UUID(key) for key in revisions},
            current=True,
        )
        by_subject = {subject: revision for revision, (subject, _) in lookup.items()}
        admitted_subjects.update(by_subject)
        native_producer_run_id = None
        if not by_subject and part.kind == "artifact":
            originals = await read_media_origin_snapshots(session, project_id, {part.artifact_id})
            native_producer_run_id = originals.get(part.artifact_id, (None, None))[0]
            if native_producer_run_id is None:
                raise _media_source_blocked()
        result.append(MediaContextSourceGrant(
            origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
            artifact_id=part.artifact_id if part.kind == "artifact" else None,
            file_revision_id=part.file_revision_id if part.kind == "file" else None,
            native_producer_run_id=native_producer_run_id,
            content_hash=part.expected_content_hash,
            input_role=f"context:{offset + len(result)}", source_revisions=by_subject,
        ))
    prior = await _media_revision_subjects(
        session, project_id=project_id, revisions=prior_revisions,
    )
    if {subject for subject, _ in prior.values()} != admitted_subjects:
        raise _media_source_blocked()
    return result


async def freeze_media_context_sources(
    session: AsyncSession, *, basis: AgentSourceBasis, project: Project, actor_id: UUID,
    thread_id: UUID | None, purpose: Literal["provider", "render"] = "provider",
) -> tuple[MediaContextSourceGrant, ...]:
    """Check media uses under the Project fence without reading bodies or sending images."""
    grants: list[MediaContextSourceGrant] = []
    uses = _CONTEXT_USES[purpose]
    snapshots = await _origin_snapshots(
        session, basis=basis, project=project, actor_id=actor_id, thread_id=thread_id,
        library_uses=uses | {"research"}, frozen_render=purpose == "render",
    )
    if basis.library_refs or basis.asset_reads:
        origin_ids = ({ref.origin_turn_id for ref in basis.library_refs}
                      | {ref.origin_turn_id for ref in basis.asset_reads})
        origin_bases = {
            turn.id: read_source_basis(turn.response_summary.get("source_basis"))
            for turn in await session.scalars(select(DirectorTurn).where(
                DirectorTurn.id.in_(origin_ids),
                DirectorTurn.project_id == project.id,
                DirectorTurn.workspace_id == project.workspace_id,
                DirectorTurn.actor_id == actor_id,
                DirectorTurn.turn_kind == "agent",
            ))
        }
        for ref in basis.library_refs:
            if (
                ref.origin_turn_id is None or ref.origin_turn_id not in origin_bases
                or not origin_bases[ref.origin_turn_id].includes_library_reference(ref)
            ):
                raise _unproven()
            identity = ref.model_dump(mode="json", exclude={"origin_turn_id"})
            origin_hash = content_hash(identity)
            grants.append(MediaContextSourceGrant(
                origin_turn_id=ref.origin_turn_id, origin_snapshot_hash=origin_hash,
                content_hash=ref.content_hash or origin_hash, input_role=f"context:{len(grants)}",
                source_revisions={}, access=ref.production_access(),
            ))
        for asset in basis.asset_reads:
            if (
                asset.origin_turn_id not in origin_bases
                or asset not in origin_bases[asset.origin_turn_id].asset_reads
            ):
                raise _unproven()
            origin_hash = content_hash(asset.model_dump(mode="json", exclude={"origin_turn_id"}))
            grants.append(MediaContextSourceGrant(
                origin_turn_id=asset.origin_turn_id, origin_snapshot_hash=origin_hash,
                content_hash=origin_hash, input_role=f"context:{len(grants)}", source_revisions={},
                access=LibraryContextAccess(
                    doc_id=asset.asset_id, revision_id=asset.asset_id, source_kind="asset",
                    scope="project", asset_version=asset.asset_version,
                ),
            ))
    for origin, snapshot in snapshots:
        raw_ref = snapshot.get("ref")
        if origin.kind == "vision":
            grants.extend(await _media_vision_inputs(
                session, project_id=project.id, origin=origin, snapshot=snapshot,
                offset=len(grants), uses=uses,
            ))
        elif isinstance(raw_ref, dict) and "reference_id" in raw_ref:
            grants.extend(await _media_knowledge_inputs(
                session, project=project, actor_id=actor_id, origin=origin, snapshot=snapshot,
                offset=len(grants), purpose=purpose,
            ))
        else:
            files = await _media_research_files(
                session, project_id=project.id, snapshot=snapshot, uses=uses,
            )
            if len(grants) + len(files) > MAX_MEDIA_CONTEXT_SOURCES:
                raise _unproven()
            subjects = await _media_revision_subjects(
                session, project_id=project.id, revisions=set(files.values()), current=True,
            )
            documents = dict((await session.execute(select(
                ProjectFileRevision.id, ProjectFileRevision.content_hash,
            ).where(
                ProjectFileRevision.project_id == project.id, ProjectFileRevision.id.in_(files),
            ))).tuples().all())
            if documents.keys() != files.keys():
                raise _media_source_blocked()
            for file_id, revision in files.items():
                subject_id, subject_file = subjects[revision]
                digest = documents[file_id]
                if subject_file != file_id or not digest:
                    raise _media_source_blocked()
                grants.append(MediaContextSourceGrant(
                    origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
                    file_revision_id=file_id, content_hash=digest,
                    input_role=f"context:{len(grants)}",
                    source_revisions={subject_id: revision},
                ))
        if (
            len(grants) > MAX_MEDIA_CONTEXT_SOURCES
            or sum(len(grant.source_revisions) for grant in grants) > 1024
        ):
            raise _unproven()
    return tuple(grants)


async def _plan_origin_basis(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, project: Project, actor_id: UUID,
    thread_id: UUID,
) -> AgentSourceBasis:
    from app.director.master_runs import plan_hash

    run_scope = await session.scalar(select(DirectorMasterRun.id).where(
        DirectorMasterRun.id == plan.master_run_id,
        DirectorMasterRun.project_id == project.id,
        DirectorMasterRun.workspace_id == project.workspace_id,
        DirectorMasterRun.actor_id == actor_id,
        DirectorMasterRun.source_thread_id == thread_id,
    ))
    if (
        plan.project_id != project.id or plan.created_by_actor_id != actor_id
        or run_scope is None or plan_hash(plan.schema_version, plan.plan_data) != plan.plan_hash
    ):
        raise _unproven()
    if plan.created_by_turn_id is not None:
        origin = await session.scalar(select(DirectorTurn.id).where(
            DirectorTurn.id == plan.created_by_turn_id,
            DirectorTurn.master_run_id == plan.master_run_id,
            DirectorTurn.thread_id == thread_id, DirectorTurn.actor_id == actor_id,
            DirectorTurn.project_id == project.id,
            DirectorTurn.workspace_id == project.workspace_id,
            DirectorTurn.turn_kind == "agent",
        ))
        if origin is None:
            raise _unproven()
    return read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))


async def require_plan_sources(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, project: Project, actor_id: UUID,
    thread_id: UUID, model_resolution: dict[str, object],
) -> AgentSourceBasis:
    basis = await _plan_origin_basis(
        session, plan=plan, project=project, actor_id=actor_id, thread_id=thread_id,
    )
    await require_source_basis(
        session, basis=basis, project=project, actor_id=actor_id,
        thread_id=thread_id, model_resolution=model_resolution,
    )
    return basis
