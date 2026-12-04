"""Read the original complete-film Save facts for one EditSession version."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_models import DirectorProposalItem
from app.director.text_transport import content_hash
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash as saved_timeline_hash
from app.shared.errors import ValidationAppError
from app.shared.story_provenance import FormalEditReadRef


@dataclass(frozen=True)
class AppliedEditSource:
    reference: FormalEditReadRef
    plan: DirectorMasterRunPlan
    thread_id: UUID
    episode_id: UUID


def _unproven() -> ValidationAppError:
    return ValidationAppError(
        "The saved EditSession has unverifiable source evidence",
        details={"code": "SOURCE_USE_CONTEXT_UNPROVEN"},
    )


async def read_applied_edit_sources(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    edit_session_id: UUID,
    timeline_version: int,
    timeline_hash: str,
) -> list[AppliedEditSource]:
    """Find real Save ancestry without authorizing any processing purpose."""
    from app.director.master_runs import PLAN_COMMAND, plan_hash

    edit = await session.scalar(select(EditSession).where(
        EditSession.id == edit_session_id, EditSession.project_id == project.id,
    ).execution_options(populate_existing=True))
    if (
        edit is None or edit.version < timeline_version
        or (
            edit.version == timeline_version and saved_timeline_hash(edit.timeline) != timeline_hash
        )
    ):
        raise _unproven()
    if edit.episode_id is None:
        return []
    rows = (await session.execute(select(
        DirectorBusinessFlowStepAttempt, DirectorMasterRunPlan,
        DirectorMasterRun, DirectorProposalItem,
    ).join(
        DirectorMasterRunPlan, DirectorMasterRunPlan.id == DirectorBusinessFlowStepAttempt.plan_id,
    ).join(
        DirectorMasterRun,
        DirectorMasterRun.id == DirectorBusinessFlowStepAttempt.supervisor_run_id,
    ).join(
        DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
    ).where(
        DirectorBusinessFlowStepAttempt.project_id == project.id,
        DirectorBusinessFlowStepAttempt.action_key == "complete_film.save_edit",
        DirectorBusinessFlowStepAttempt.status == "succeeded",
        DirectorBusinessFlowStepAttempt.receipt_ref["edit_session_id"].as_string() == str(edit.id),
        DirectorMasterRunPlan.project_id == project.id,
        DirectorMasterRun.project_id == project.id,
        DirectorProposalItem.project_id == project.id,
    ).order_by(DirectorBusinessFlowStepAttempt.id))).all()
    sources: list[AppliedEditSource] = []
    for attempt, plan, run, decision in rows:
        receipt = attempt.receipt_ref or {}
        version, digest = receipt.get("timeline_version"), receipt.get("timeline_hash")
        if type(version) is not int or not isinstance(digest, str):
            raise _unproven()
        if version > timeline_version:
            continue
        if (
            receipt.get("episode_id") != str(edit.episode_id)
            or (version == timeline_version and digest != timeline_hash)
            or run.workspace_id != project.workspace_id or run.actor_id != actor_id
            or plan.created_by_actor_id != actor_id or plan.master_run_id != run.id
            or plan.revision != attempt.plan_revision
            or plan_hash(plan.schema_version, plan.plan_data) != plan.plan_hash
            or decision.command != PLAN_COMMAND or decision.status != "accepted"
            or decision.payload.get("plan_id") != str(plan.id)
            or decision.payload.get("plan_hash") != plan.plan_hash
        ):
            raise _unproven()
        sources.append(AppliedEditSource(
            reference=FormalEditReadRef(
                edit_session_id=edit.id, timeline_version=timeline_version,
                timeline_hash=timeline_hash, save_attempt_id=attempt.id,
                save_command_key=attempt.command_key, save_receipt_hash=content_hash(receipt),
                saved_version=version, saved_hash=digest, plan_id=plan.id,
                plan_revision=plan.revision, plan_hash=plan.plan_hash,
            ),
            plan=plan, thread_id=run.source_thread_id, episode_id=edit.episode_id,
        ))
    return sources
