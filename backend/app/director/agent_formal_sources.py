"""Resolve the formal story and vision references a turn is allowed to re-read."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.source_use import vision_source_revisions
from app.assets.vision_public import public_visual_source
from app.contracts.film_story_additions import FilmStoryAdditionReceipt
from app.contracts.film_story_updates import (
    FilmStoryUpdateReceipt,
)
from app.director.agent_source_basis import (
    AgentSourceBasis,
    _unproven,
    merge_source_bases,
    read_source_basis,
)
from app.director.agent_story_sources import (
    StoryMember,
    _applied_members,
    _detached_shot_basis,
    _generated_story_basis,
    _story_apply_plan,
    _story_derivations,
    _story_event_sources,
    _story_update_plan,
)
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.text_transport import content_hash
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
)
from app.shared.story_provenance import (
    SHOT_SUGGESTION_SAVED_EVENT,
    DetachedShotReadRef,
    FormalEditReadRef,
    FormalSourceReadRef,
    FormalStoryReadRef,
    ShotSuggestionDesignSaved,
    StoryEntityVersion,
    StorySourceReadRef,
)
from app.shared.vision import SourceMediaInput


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
        if basis.library_refs or basis.asset_reads or basis.material_reads:
            attached.append(AgentSourceBasis(
                library_refs=basis.library_refs, asset_reads=basis.asset_reads,
                material_reads=basis.material_reads,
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
