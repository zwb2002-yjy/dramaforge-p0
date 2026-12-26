"""List the public coordination fields without loading a Director Turn snapshot."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.api.public_metadata import source_metadata_present
from app.director.turn_models import DirectorTurn


class DirectorTurnSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    thread_id: UUID | None
    turn_kind: Literal["agent", "workflow"]
    origin_agent_turn_id: UUID | None
    scope_type: str
    scope_entity_id: UUID
    request_key: str
    status: str
    wait_reason: str | None
    transport_status: str
    runtime_execution_id: UUID | None
    runtime_revision: int | None
    revision: int
    step_count: int
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    proposal_id: UUID | None
    proposal_ids: list[UUID] = Field(default_factory=list)
    node_run_ids: list[UUID]
    task: str | None
    user_instruction: str | None
    intent_kind: str | None
    suggestion_summary: str | None
    suggestion_decision: str | None
    next_action: str | None
    model_pass_count: int | None
    source_evidence_redacted: bool


async def list_turn_summaries(
    session: AsyncSession, *, project_id: UUID, scope_type: str | None,
    scope_entity_id: UUID | None, limit: int,
) -> list[DirectorTurnSummary]:
    require_project_scope(session, project_id)
    turn = DirectorTurn
    workflow = turn.turn_kind == "workflow"
    intent, request, response, output = (
        turn.intent_snapshot, turn.request_summary, turn.response_summary, turn.output_snapshot,
    )
    stmt = select(
        turn.id, turn.project_id, turn.thread_id, turn.turn_kind, turn.origin_agent_turn_id,
        turn.scope_type, turn.scope_entity_id, turn.request_key, turn.status, turn.wait_reason,
        turn.transport_status, turn.runtime_execution_id, turn.runtime_revision, turn.revision,
        turn.step_count, turn.last_error, turn.created_at, turn.updated_at, turn.proposal_id,
        turn.node_run_ids,
        output["proposal_ids"].label("proposal_ids"),
        request["task"].as_string().label("task"),
        case((workflow, intent["user_instruction"].as_string())).label("user_instruction"),
        case((workflow, intent["kind"].as_string())).label("intent_kind"),
        func.coalesce(
            func.nullif(func.trim(output["change_summary"].as_string()), ""),
            func.nullif(func.trim(output["suggested_change"].as_string()), ""),
            func.nullif(func.trim(output["rationale"].as_string()), ""),
        ).label("suggestion_summary"),
        response["user_decision"]["decision"].as_string().label("suggestion_decision"),
        response["coordination"]["current_action"]["action"].as_string().label("next_action"),
        response["context"]["pass_count"].as_integer().label("model_pass_count"),
        or_(
            source_metadata_present(
                session, intent, intent["scope"], turn.model_resolution, request, response, output,
            ),
            (turn.turn_kind == "agent")
            & source_metadata_present(session, intent, keys=frozenset({"vision", "research"})),
        ).label("source_evidence_redacted"),
    ).where(turn.project_id == project_id)
    if scope_type is not None:
        stmt = stmt.where(turn.scope_type == scope_type)
    if scope_entity_id is not None:
        stmt = stmt.where(turn.scope_entity_id == scope_entity_id)
    rows = await session.execute(stmt.order_by(turn.created_at.desc(), turn.id.desc()).limit(limit))
    return [
        DirectorTurnSummary.model_validate({
            **row, "proposal_ids": row["proposal_ids"] or [],
        }) for row in rows.mappings()
    ]
