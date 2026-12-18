"""Track an accepted detached suggestion through a real Shot design save."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.errors import ConflictError
from app.shared.production_source_evidence import media_execution_hash
from app.shared.story_provenance import (
    SHOT_SUGGESTION_DISCARDED_EVENT,
    SHOT_SUGGESTION_SAVED_EVENT,
    SHOT_SUGGESTION_SELECTED_EVENT,
    ShotSuggestionDesignSaved,
    ShotSuggestionDraftRef,
    ShotSuggestionDraftSelection,
    StoryEntityVersion,
)

type ShotPromptField = Literal["image_prompt", "video_prompt"]


@dataclass(frozen=True)
class PendingShotSuggestion:
    event_id: UUID
    selection: ShotSuggestionDraftSelection


def _changed(pending: PendingShotSuggestion | None = None) -> ConflictError:
    return ConflictError(
        "The accepted suggestion for this shot changed. Keep the draft and recover its source.",
        details={
            "code": "SHOT_SUGGESTION_DRAFT_STALE",
            **({"pending_suggestion": pending.selection.ref.model_dump(mode="json")}
               if pending is not None else {}),
        },
    )


def accepted_suggestion_ref(turn: DirectorTurn) -> ShotSuggestionDraftRef:
    decision = turn.response_summary.get("user_decision")
    if (
        turn.turn_kind != "workflow" or turn.scope_type != "shot" or turn.proposal_id is not None
        or turn.request_summary.get("task") != "shot_director_suggestion"
        or turn.transport_status != "succeeded"
        or not turn.output_snapshot or not turn.output_hash or not isinstance(decision, dict)
        or decision.get("decision") != "accept"
        or decision.get("accepted_operation_indices") != [0]
        or decision.get("output_hash") != turn.output_hash
        or media_execution_hash(turn.output_snapshot) != turn.output_hash
    ):
        raise _changed()
    return ShotSuggestionDraftRef(turn_id=turn.id, output_hash=turn.output_hash)


async def _pending(
    session: AsyncSession, *, project_id: UUID, shot_id: UUID, actor_id: UUID,
) -> PendingShotSuggestion | None:
    closed = aliased(EventLog)
    terminal = select(closed.id).where(
        closed.project_id == project_id, closed.actor_id == actor_id,
        closed.aggregate_type == "shot", closed.aggregate_id == shot_id,
        closed.event_type.in_((SHOT_SUGGESTION_SAVED_EVENT, SHOT_SUGGESTION_DISCARDED_EVENT)),
        func.replace(closed.payload["selection_event_id"].as_string(), "-", "")
        == func.replace(cast(EventLog.event_id, String), "-", ""),
    ).correlate(EventLog).exists()
    events = list(await session.scalars(select(EventLog).where(
        EventLog.project_id == project_id, EventLog.actor_id == actor_id,
        EventLog.aggregate_type == "shot", EventLog.aggregate_id == shot_id,
        EventLog.event_type == SHOT_SUGGESTION_SELECTED_EVENT, ~terminal,
    ).limit(2)))
    if not events:
        return None
    if len(events) != 1 or events[0].schema_version != 1:
        raise _changed()
    try:
        selection = ShotSuggestionDraftSelection.model_validate(events[0].payload)
    except ValidationError as exc:
        raise _changed() from exc
    return PendingShotSuggestion(events[0].event_id, selection)


def _record(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    actor_id: UUID,
    event_type: str,
    payload: dict[str, object],
) -> None:
    session.add(EventLog(
        project_id=project_id, actor_id=actor_id, aggregate_type="shot",
        aggregate_id=shot_id, event_type=event_type, schema_version=1, payload=payload,
    ))


def _discard(
    session: AsyncSession, *, project_id: UUID, shot_id: UUID, actor_id: UUID,
    pending: PendingShotSuggestion,
) -> None:
    _record(
        session, project_id=project_id, shot_id=shot_id, actor_id=actor_id,
        event_type=SHOT_SUGGESTION_DISCARDED_EVENT, payload={
            "selection_event_id": str(pending.event_id),
            "ref": pending.selection.ref.model_dump(mode="json"),
        },
    )


async def select_shot_suggestion_draft(
    session: AsyncSession, *, turn: DirectorTurn,
) -> None:
    ref = accepted_suggestion_ref(turn)
    base = turn.output_snapshot.get("base_shot_version")
    if type(base) is not int or base < 1:
        raise _changed()
    pending = await _pending(
        session, project_id=turn.project_id, shot_id=turn.scope_entity_id, actor_id=turn.actor_id,
    )
    if pending is not None:
        if pending.selection.ref == ref:
            return
        _discard(
            session, project_id=turn.project_id, shot_id=turn.scope_entity_id,
            actor_id=turn.actor_id, pending=pending,
        )
    selection = ShotSuggestionDraftSelection(
        ref=ref, base_shot_version=base,
    )
    _record(
        session, project_id=turn.project_id, shot_id=turn.scope_entity_id,
        actor_id=turn.actor_id, event_type=SHOT_SUGGESTION_SELECTED_EVENT,
        payload=selection.model_dump(mode="json"),
    )


async def discard_shot_suggestion_draft(session: AsyncSession, *, turn: DirectorTurn) -> None:
    ref = accepted_suggestion_ref(turn)
    pending = await _pending(
        session, project_id=turn.project_id, shot_id=turn.scope_entity_id, actor_id=turn.actor_id,
    )
    if pending is None:
        return
    if pending.selection.ref != ref:
        raise _changed(pending)
    _discard(
        session, project_id=turn.project_id, shot_id=turn.scope_entity_id,
        actor_id=turn.actor_id, pending=pending,
    )


async def require_shot_suggestion_save(
    session: AsyncSession, *, project_id: UUID, shot_id: UUID, actor_id: UUID,
    ref: ShotSuggestionDraftRef | None,
) -> PendingShotSuggestion | None:
    pending = await _pending(session, project_id=project_id, shot_id=shot_id, actor_id=actor_id)
    if pending is None:
        if ref is not None:
            raise ConflictError(
                "This suggestion no longer has an open draft selection.",
                details={"code": "SHOT_SUGGESTION_DRAFT_CLOSED"},
            )
        return None
    if ref is None:
        raise ConflictError(
            "Recover the accepted suggestion or discard it before saving these prompts.",
            details={
                "code": "SHOT_SUGGESTION_DRAFT_REQUIRED",
                "pending_suggestion": pending.selection.ref.model_dump(mode="json"),
            },
        )
    if pending.selection.ref != ref:
        raise _changed(pending)
    turn = await session.scalar(select(DirectorTurn).where(
        DirectorTurn.id == ref.turn_id, DirectorTurn.project_id == project_id,
        DirectorTurn.actor_id == actor_id, DirectorTurn.scope_entity_id == shot_id,
    ).execution_options(populate_existing=True))
    if turn is None or accepted_suggestion_ref(turn) != ref:
        raise _changed(pending)
    return pending


def record_shot_suggestion_save(
    session: AsyncSession, *, project_id: UUID, shot_id: UUID, actor_id: UUID,
    version: int, pending: PendingShotSuggestion, changed_prompts: dict[ShotPromptField, str],
) -> None:
    receipt = ShotSuggestionDesignSaved(
        selection_event_id=pending.event_id, ref=pending.selection.ref,
        target=StoryEntityVersion(kind="shot", id=shot_id, version=version),
        prompt_hashes={
            field: media_execution_hash(text) for field, text in changed_prompts.items()
        },
    )
    _record(
        session, project_id=project_id, shot_id=shot_id, actor_id=actor_id,
        event_type=SHOT_SUGGESTION_SAVED_EVENT, payload=receipt.model_dump(mode="json"),
    )
