"""Small shared projections for Director context assembly and history checks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.director.agent_admission import stale_question
from app.director.agent_contracts import fingerprint
from app.director.agent_sources import (
    AgentSourceBasis,
    merge_source_bases,
    read_source_basis,
)
from app.director.turn_models import DirectorTurn


def admission_clock(admitted_at: datetime, offset: int | None) -> dict[str, object]:
    instant = admitted_at.astimezone(UTC)
    clock: dict[str, object] = {"now": instant.isoformat()}
    if offset is not None:
        clock["utc_offset_minutes"] = offset
        clock["local_date"] = (instant + timedelta(minutes=offset)).date().isoformat()
    return clock


def with_question_sources(turn: DirectorTurn, basis: AgentSourceBasis) -> AgentSourceBasis:
    """Never reinterpret an unproven historical choice as independent user wording."""
    snapshot = turn.intent_snapshot
    request = turn.request_summary.get("request")
    message_id = request.get("question_message_id") if isinstance(request, dict) else None
    if message_id is None and "question_message_id" not in snapshot:
        return basis
    if (not message_id or snapshot.get("question_message_id") != message_id
            or not snapshot.get("question_turn_id") or fingerprint(snapshot) != turn.context_hash):
        raise stale_question()
    return merge_source_bases(basis, read_source_basis(snapshot.get("question_source_basis")))
