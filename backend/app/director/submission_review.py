"""Reconcile terminal Agent calls against their original durable receipts."""

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import String, cast, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.director.invocation_models import DirectorInvocation
from app.director.turn_models import DirectorTurn

SubmissionCheck = Literal["pending", "unverifiable", "verified"]
_TERMINAL = ("failed", "cancelled", "stale")
_INDETERMINATE = ("submission_started", "unknown_submission")


def submission_check(turn: DirectorTurn) -> SubmissionCheck | None:
    if turn.status not in _TERMINAL or turn.transport_status not in _INDETERMINATE:
        return None
    recorded = turn.response_summary.get("submission_check")
    if isinstance(recorded, dict):
        if recorded.get("status") == "verified":
            return "verified"
        if recorded.get("status") == "unverifiable":
            return "unverifiable"
    return "pending"


async def review_pending_submissions(session: AsyncSession) -> None:
    """Recheck evidence only. The synchronous chat contract has no remote poll ID."""
    state = DirectorTurn.response_summary["submission_check"]["status"].as_string()
    original = (
        select(DirectorInvocation.id)
        .where(
            DirectorInvocation.turn_id == DirectorTurn.id,
            DirectorInvocation.project_id == DirectorTurn.project_id,
            DirectorInvocation.invocation_key == (
                literal("agent:model:") + cast(DirectorTurn.step_count, String)
            ),
            DirectorInvocation.status == "completed",
        )
        .correlate(DirectorTurn)
        .scalar_subquery()
    )
    candidates = await session.execute(
        select(DirectorTurn, original.label("verified_invocation"))
        .join(Project, Project.id == DirectorTurn.project_id)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(
            DirectorTurn.turn_kind == "agent",
            DirectorTurn.status.in_(_TERMINAL),
            DirectorTurn.transport_status.in_(_INDETERMINATE),
            Project.deleted_at.is_(None),
            DirectorTurn.workspace_id == Workspace.id,
            DirectorTurn.actor_id == Workspace.owner_user_id,
            User.is_active.is_(True),
            or_(
                state.is_(None), state == "pending",
                (state == "unverifiable") & original.is_not(None),
            ),
        )
        .order_by(DirectorTurn.created_at, DirectorTurn.id)
        .limit(30)
        .with_for_update(of=DirectorTurn, skip_locked=True)
    )
    for turn, receipt_id in candidates.tuples():
        await select_access_scope(
            session, project_id=turn.project_id,
            workspace_id=turn.workspace_id, user_id=turn.actor_id,
        )
        turn.response_summary = {
            **turn.response_summary,
            "submission_check": {
                "status": "verified" if receipt_id else "unverifiable",
                "checked_at": datetime.now(UTC).isoformat(),
                **({"invocation_id": str(receipt_id)} if receipt_id else {}),
            },
        }
        turn.revision += 1
