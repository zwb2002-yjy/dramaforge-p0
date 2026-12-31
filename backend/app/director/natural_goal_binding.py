"""Bind a validated ordinary-dialogue draft inside the proposal savepoint."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.director.agent_facts import master_run_basis
from app.director.agent_sessions import AgentSessions
from app.director.film_revision import FilmRevisionBase
from app.director.master_run_state import state_conflict
from app.director.master_runs import (
    MasterRunService,
    is_unconfirmed_film_planning,
    latest_pending_film_plan,
    pending_film_basis,
)
from app.director.natural_goal import NATURAL_BINDING, target_run_id
from app.director.turn_models import DirectorTurn
from app.shared.errors import ValidationAppError


async def bind_natural_plan(
    session: AsyncSession, *, sessions: AgentSessions, turn: DirectorTurn,
    planner: MasterRunService,
    revision_base: FilmRevisionBase | None,
) -> None:
    """Called only inside the proposal savepoint, after typed syntax/source checks."""
    if turn.master_run_id is not None or NATURAL_BINDING in turn.response_summary:
        raise ValidationAppError("本轮已有待确认方案，请基于该方案继续对话。")
    run_id = target_run_id(turn)
    run = None
    if revision_base is not None:
        verified = await planner.revision_film_base(turn, revision_base)
        run = await planner._locked(verified.master_run_id)
    elif run_id is not None and not turn.intent_snapshot.get("film_revision_bases"):
        # A preceding story/cast decision or an explicitly selected unfinished
        # goal can now propose its first film plan without spawning another run.
        run = await planner._locked(run_id)
        pending = await latest_pending_film_plan(session, run)
        if (
            not is_unconfirmed_film_planning(run) or pending is not None
            or run.archived_at is not None or run.actor_id != turn.actor_id
            or run.source_thread_id != turn.thread_id or run.workspace_id != turn.workspace_id
            or turn.intent_snapshot.get("master_run_basis") != master_run_basis(run)
            or turn.intent_snapshot.get("pending_film_basis")
            != pending_film_basis(run, pending)
        ):
            raise state_conflict("MASTER_RUN_PLAN_STALE", "目标已变化，请重新读取方案。")
    if run is None:
        message = await sessions.user_message(session, turn)
        run = await planner.create_for_origin_turn(turn_id=turn.id, goal=message.content)
    else:
        current = await planner.current_plan(run)
        if current is not None:
            await planner.require_revisable_film_plan(current)
            if run.desired_state != "pause":
                # Same control receipt/epoch fence used by explicit revise_goal.
                # If creating the pending proposal fails, the pause also rolls back.
                await planner.control(
                    operation="pause", run_id=run.id, expected_revision=run.revision,
                    reason=f"Director revision draft from turn {turn.id}.",
                )
            turn.plan_revision = current.revision
    turn.master_run_id = run.id
    turn.response_summary = {
        **turn.response_summary,
        NATURAL_BINDING: {
            "master_run_basis": master_run_basis(run),
            "pending_film_basis": pending_film_basis(
                run, await latest_pending_film_plan(session, run),
            ),
        },
    }

