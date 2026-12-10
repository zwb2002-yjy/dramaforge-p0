"""Prove committed story derivations back to their authored or generated receipts."""

from __future__ import annotations

from collections.abc import Sequence
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import ScriptDocument
from app.contracts.film_story_additions import FilmSceneAddition, FilmStoryAdditionReceipt
from app.contracts.film_story_updates import (
    FilmStoryUpdateReceipt,
    ShotStoryText,
    film_story_text_hash,
)
from app.director.agent_source_basis import AgentSourceBasis, _unproven, read_source_basis
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.text_transport import content_hash
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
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
    GeneratedStoryReadRef,
    ShotSuggestionDesignSaved,
    ShotSuggestionDraftSelection,
    StoryAuthoredReceipt,
    StoryDerivationReceipt,
    StoryEntityVersion,
    StoryGeneratedReceipt,
)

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


