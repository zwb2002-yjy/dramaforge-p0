"""Scope and durable binding of a draft proposed from ordinary Director dialogue."""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.complete_film_plan import SCHEMA_VERSION as COMPLETE_FILM_SCHEMA
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_run_plan_contract import PLAN_COMMAND
from app.director.proposal_models import DirectorProposalItem
from app.director.story_cast_setup import STORY_CAST_COMMANDS
from app.director.turn_models import DirectorTurn

NATURAL_BINDING = "natural_film_draft_binding"
NATURAL_GUIDANCE = (
    "In ordinary Director chat, answer questions, status checks and brainstorming without "
    "creating a goal. For a clear request for a production proposal or to make a film, "
    "read the saved materials and use project_delivery_plan_propose to make the actual "
    "pending approval card, not just a written outline. For requested changes to the current "
    "film plan, read its exact film_revision_bases and submit a scoped revision; do not "
    "start another version from scratch. A complete_film starts a fresh plan: only use it "
    "when no plan exists for the request or the user clearly asks for a separate goal. If "
    "the target or a necessary creative decision is unclear, ask one focused question in "
    "plain dialogue. Only approval starts production. Do not claim proposed work is made or saved."
)
NATURAL_GUIDANCE_HASH = sha256(NATURAL_GUIDANCE.encode()).hexdigest()


def is_natural_turn(turn: DirectorTurn) -> bool:
    return turn.intent_snapshot.get("intent") == "director"


def under_natural_draft_binding(turn: DirectorTurn) -> bool:
    return is_natural_turn(turn) and isinstance(turn.response_summary.get(NATURAL_BINDING), dict)


def target_run_id(turn: DirectorTurn) -> UUID | None:
    basis = turn.intent_snapshot.get("master_run_basis")
    if not isinstance(basis, dict) or not isinstance(run_id := basis.get("run_id"), str):
        return None
    try:
        return UUID(run_id)
    except ValueError:
        return None


def film_basis(turn: DirectorTurn, key: str) -> object:
    # Tool execution may bind the draft or pause its exact target under the existing
    # control fence. Keep the original invocation/intent hashes immutable.
    bound = turn.response_summary.get(NATURAL_BINDING) if is_natural_turn(turn) else None
    if isinstance(bound, dict):
        return bound.get(key)
    return turn.intent_snapshot.get(key)


async def discover_natural_film_targets(
    session: AsyncSession, *, project_id: UUID, workspace_id: UUID, actor_id: UUID, thread_id: UUID,
) -> list[UUID]:
    """An unambiguous existing film, not an arbitrary unfinished/failed planning Turn."""
    candidates = select(DirectorMasterRunPlan.id).where(
        DirectorMasterRunPlan.project_id == project_id,
        DirectorMasterRunPlan.master_run_id == DirectorMasterRun.id,
        DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
    )
    pending = candidates.join(
        DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
    ).where(
        DirectorProposalItem.project_id == project_id,
        DirectorProposalItem.command == PLAN_COMMAND,
        DirectorProposalItem.status == "pending",
    )
    adopted_cast = select(DirectorTurn.id).join(
        DirectorProposalItem, DirectorProposalItem.proposal_id == DirectorTurn.proposal_id,
    ).where(
        DirectorTurn.id == DirectorMasterRun.origin_turn_id,
        DirectorTurn.project_id == project_id,
        DirectorTurn.actor_id == actor_id,
        DirectorTurn.thread_id == thread_id,
        DirectorTurn.intent_snapshot["intent"].as_string() == "director",
        DirectorProposalItem.project_id == project_id,
        DirectorProposalItem.command.in_(STORY_CAST_COMMANDS),
        DirectorProposalItem.status == "accepted",
    )
    rows = await session.scalars(select(DirectorMasterRun.id).where(
        DirectorMasterRun.project_id == project_id,
        DirectorMasterRun.workspace_id == workspace_id,
        DirectorMasterRun.actor_id == actor_id,
        DirectorMasterRun.source_thread_id == thread_id,
        DirectorMasterRun.archived_at.is_(None),
        or_(
            and_(
                DirectorMasterRun.status.in_(("running", "waiting", "paused")),
                candidates.where(
                    DirectorMasterRunPlan.id == DirectorMasterRun.current_plan_id,
                ).exists(),
            ),
            and_(
                DirectorMasterRun.status == "planning", DirectorMasterRun.desired_state == "run",
                DirectorMasterRun.current_plan_id.is_(None),
                or_(pending.exists(), adopted_cast.exists()),
            ),
        ),
    ).order_by(DirectorMasterRun.created_at.desc()).limit(2))
    return list(rows)
