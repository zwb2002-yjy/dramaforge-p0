"""Freeze dialogue read targets and validate question receipts without binding a goal."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.contracts.agent import stored_question
from app.director.agent_contracts import AgentRequest, fingerprint
from app.director.agent_facts import goal_state_fact, master_run_basis, stale_question
from app.director.agent_sessions import AgentSessions
from app.director.assistant_models import DirectorMessage
from app.director.film_plan_bridge import FilmPlanBridge
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun
from app.director.master_runs import latest_pending_film_plan, pending_film_basis
from app.director.natural_goal import discover_natural_film_targets
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError


async def require_question(
    session: AsyncSession, request: AgentRequest, latest: DirectorTurn | None,
) -> DirectorTurn:
    stale = stale_question()
    if latest is None or latest.status != "completed":
        raise stale
    message = await session.scalar(select(DirectorMessage).where(
        DirectorMessage.id == request.question_message_id,
        DirectorMessage.thread_id == latest.thread_id,
        DirectorMessage.project_id == latest.project_id,
        DirectorMessage.turn_id == latest.id, DirectorMessage.ordinal == 1,
        DirectorMessage.role == "assistant",
    ))
    question = stored_question(message.metadata_json.get("question")) if message else None
    ui = request.ui_context.model_dump(mode="json") if request.ui_context else None
    if (question is None or request.content not in question.options
            or latest.intent_snapshot.get("ui_context") != ui
            or latest.input_versions != request.expected_versions):
        raise stale
    # A damaged summary must not turn a sourced option into a source-free one.
    sent = await session.scalar(select(DirectorInvocation.request_snapshot["source_basis"]).where(
        DirectorInvocation.project_id == latest.project_id,
        DirectorInvocation.turn_id == latest.id,
        DirectorInvocation.invocation_key == f"agent:model:{latest.step_count}",
        DirectorInvocation.status == "completed",
        DirectorInvocation.intent_version == fingerprint(latest.intent_snapshot),
    ))
    if sent is None or sent != latest.response_summary.get("source_basis"):
        raise stale
    if latest.master_run_id is not None:
        run = await session.get(DirectorMasterRun, latest.master_run_id)
        if (run is None or run.project_id != latest.project_id or run.actor_id != latest.actor_id
                or run.source_thread_id != latest.thread_id
                or latest.intent_snapshot.get("goal_state") != goal_state_fact(run).model_dump(
                    mode="json",
                )):
            raise stale
    return latest


async def natural_film_context(
    session: AsyncSession, *, sessions: AgentSessions, film: FilmPlanBridge,
    project: Project, thread_id: UUID, request: AgentRequest,
    retry_source: DirectorTurn | None,
) -> dict[str, object]:
    """Capture a read target; accepting ordinary dialogue never binds or pauses a run."""
    actor_id = sessions.actor_id
    run_id = request.master_run_id
    if run_id is None:
        goals = await discover_natural_film_targets(
            session, project_id=project.id, workspace_id=project.workspace_id,
            actor_id=actor_id, thread_id=thread_id,
        )
        if len(goals) != 1:
            found: dict[str, object] = {"natural_goal_ambiguous": len(goals) > 1}
            if retry_source is not None and (
                retry_source.intent_snapshot.get("natural_goal_ambiguous") != (len(goals) > 1)
                or "master_run_basis" in retry_source.intent_snapshot
            ):
                raise ConflictError("原对话中的制作目标已变化，请重新发起。")
            return found
        run_id = goals[0]
    planner = await film.planner(session, project)
    run = await planner._locked(run_id)
    if (
        run.source_thread_id != thread_id or run.actor_id != actor_id
        or run.workspace_id != project.workspace_id or run.archived_at is not None
    ):
        raise NotFoundError("Director goal scope not found")
    if (
        request.expected_run_revision is not None
        and run.revision != request.expected_run_revision
    ):
        raise ConflictError(
            "目标版本已变化", details={"code": "MASTER_RUN_VERSION_CONFLICT"},
        )
    facts: dict[str, object] = {
        "master_run_basis": master_run_basis(run),
        "pending_film_basis": pending_film_basis(
            run, await latest_pending_film_plan(session, run),
        ),
        "goal_state": goal_state_fact(run).model_dump(mode="json"),
        "film_revision_bases": [
            base.model_dump(mode="json") for base in await planner.film_revision_bases(run)
        ],
    }
    if retry_source is not None and any(
        retry_source.intent_snapshot.get(key) != facts[key]
        for key in ("master_run_basis", "pending_film_basis", "film_revision_bases")
    ):
        raise ConflictError("原对话所依据的制作方案已变化，请重新发起。")
    return facts

