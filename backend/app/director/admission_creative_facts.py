"""Read the creative facts that a Director request can freeze at admission."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.director.agent_contracts import AgentRequest
from app.director.agent_facts import (
    DirectorLedgerRead,
    ProjectIntentFact,
    has_execution_artifact_receipt,
    project_intent_fact,
    read_director_ledger,
)
from app.director.assistant_models import DirectorThread
from app.director.creative_capabilities.agent_skills import build_agent_skill_context
from app.director.creative_capabilities.contracts import ContentStage
from app.director.creative_capabilities.skill_library import WORK_METHODS
from app.shared.errors import ValidationAppError


async def read_creative_admission_facts(
    session: AsyncSession,
    *,
    project: Project,
    project_id: UUID,
    actor_id: UUID,
    thread: DirectorThread,
    request: AgentRequest,
) -> tuple[ProjectCreativeProfile | None, ProjectIntentFact, DirectorLedgerRead, dict[str, object]]:
    """Read the existing profile, intent and receipts before compiling skill guidance."""
    profile = await session.scalar(
        select(ProjectCreativeProfile).where(
            ProjectCreativeProfile.project_id == project_id,
        )
    )
    project_intent = project_intent_fact(project)
    ledger = await read_director_ledger(
        session,
        project=project,
        actor_id=actor_id,
        thread_id=thread.id,
    )
    creative_values: dict[str, object] = {}
    if project_intent.intent.audience:
        creative_values["target_audience"] = project_intent.intent.audience
    if project_intent.intent.planned_duration_seconds is not None:
        creative_values["target_duration"] = str(project_intent.intent.planned_duration_seconds)
    required_context = [*creative_values, "project_intent"]
    has_source = request.research_ref is not None or request.knowledge_ref is not None
    if has_source:
        required_context.append("source_material")
    if await has_execution_artifact_receipt(
        session, project_id=project.id, actor_id=actor_id, thread_id=thread.id,
    ):
        required_context.append("execution_receipt")
    if thread.scope_type in {"scene", "shot"}:
        required_context.append("scene_context")
    stage = {
        "story": ContentStage.SCRIPT,
        "scene": ContentStage.STORYBOARD,
        "shot": ContentStage.SHOT,
    }.get(thread.scope_type)
    work_method_ids = [method.skill_key for method in WORK_METHODS]
    if has_source:
        work_method_ids = ["research-source-basis-v1"]
        if request.intent == "create_goal":
            # Research alone cannot authorize production. These methods only shape its draft.
            work_method_ids.extend((
                "build-film-story-v1", "plan-visual-continuity-v1", "plan-cut-delivery-v1",
            ))
    try:
        skills = build_agent_skill_context(
            selected_skill_ids=profile.selected_skill_ids if profile else [],
            requested_skill_ids=request.skill_ids,
            profile_version=profile.version if profile else None,
            stage=stage,
            project_context=creative_values,
            available_context=required_context,
            work_method_ids=work_method_ids,
        )
    except ValueError as exc:
        raise ValidationAppError(
            str(exc),
            details={
                "code": "DIRECTOR_AGENT_SKILLS_UNAVAILABLE",
                "request_accepted": False,
            },
        ) from exc
    return profile, project_intent, ledger, skills
