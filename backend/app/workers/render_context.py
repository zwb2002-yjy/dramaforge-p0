"""Resolve full-film-derived context at the existing local render boundary."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.models import Episode
from app.contracts.planned_execution import PlannedExecution
from app.contracts.render_context import (
    RenderContextSaveRef,
    RenderContextSourceEvidence,
)
from app.director.agent_sources import (
    AgentSourceBasis,
    freeze_media_context_sources,
    merge_source_bases,
    read_source_basis,
)
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import plan_hash
from app.director.proposal_models import DirectorProposalItem
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash as saved_timeline_hash
from app.execution.models import NodeRun
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
    RENDER_CONTEXT_SOURCE_EVIDENCE,
    RENDER_PLAN_CONTEXT_SOURCES,
    MediaContextSourceGrant,
    media_execution_hash,
)


def _source_changed() -> ValidationAppError:
    return ValidationAppError(
        "本地成片读取的派生内容或导出许可已变化。",
        details={"code": "RENDER_CONTEXT_SOURCE_CHANGED"},
    )


async def freeze_planned_render_context(
    session: AsyncSession, *, scope: PlannedExecution, plan: DirectorMasterRunPlan,
    episode_number: int, edit_session_id: UUID, timeline_version: int, timeline_hash: str,
) -> RenderContextSourceEvidence | None:
    source_basis = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
    if not source_basis.origins:
        if plan.plan_data.get(RENDER_PLAN_CONTEXT_SOURCES):
            raise _source_changed()
        return None
    project = await session.get(Project, scope.project_id)
    thread = await session.scalar(select(DirectorMasterRun.source_thread_id).where(
        DirectorMasterRun.id == scope.master_run_id,
        DirectorMasterRun.project_id == scope.project_id,
        DirectorMasterRun.workspace_id == scope.workspace_id,
        DirectorMasterRun.actor_id == scope.actor_id,
    ))
    if (
        project is None or project.workspace_id != scope.workspace_id or thread is None
        or plan.id != scope.plan_id or plan.revision != scope.plan_revision
        or plan.plan_hash != scope.plan_hash or plan.master_run_id != scope.master_run_id
        or plan.created_by_actor_id != scope.actor_id or plan.project_id != scope.project_id
    ):
        raise _source_changed()
    grants = await freeze_media_context_sources(
        session, basis=source_basis, project=project, actor_id=scope.actor_id,
        thread_id=thread, purpose="render",
    )
    if not grants or [grant.model_dump(mode="json") for grant in grants] != plan.plan_data.get(
        RENDER_PLAN_CONTEXT_SOURCES,
    ):
        raise _source_changed()
    return RenderContextSourceEvidence(
        project_id=scope.project_id, actor_id=scope.actor_id, execution=scope,
        episode_number=episode_number, edit_session_id=edit_session_id,
        timeline_version=timeline_version, timeline_hash=timeline_hash,
        source_basis_hash=media_execution_hash(source_basis.model_dump(mode="json")),
        grants=grants,
    )


async def require_planned_render_sources(
    session: AsyncSession, run: NodeRun, *, scope: PlannedExecution,
    plan: DirectorMasterRunPlan, episode_number: int,
) -> None:
    """Recheck the same Plan and source proof before media reads and result publication."""
    raw = run.input_snapshot or {}
    if not read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS)).origins:
        if RENDER_CONTEXT_SOURCE_EVIDENCE in raw or plan.plan_data.get(RENDER_PLAN_CONTEXT_SOURCES):
            raise _source_changed()
        return
    version, timeline_hash = raw.get("timeline_version"), raw.get("timeline_hash")
    if type(version) is not int or not isinstance(timeline_hash, str):
        raise _source_changed()
    try:
        edit_session_id = UUID(str(raw.get("edit_session_id")))
    except ValueError as exc:
        raise _source_changed() from exc
    expected = await freeze_planned_render_context(
        session, scope=scope, plan=plan, episode_number=episode_number,
        edit_session_id=edit_session_id, timeline_version=version, timeline_hash=timeline_hash,
    )
    if raw.get(RENDER_CONTEXT_SOURCE_EVIDENCE) != (
        expected.model_dump(mode="json") if expected else None
    ):
        raise _source_changed()


async def resolve_manual_render_context(
    session: AsyncSession, *, project_id: UUID, actor_id: UUID, edit_session_id: UUID,
    timeline_version: int, timeline_hash: str,
) -> RenderContextSourceEvidence | None:
    actor = await session.get(User, actor_id)
    if actor is None:
        raise _source_changed()
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=actor,
    )
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    edit = await session.scalar(select(EditSession).where(
        EditSession.id == edit_session_id, EditSession.project_id == project.id,
    ).execution_options(populate_existing=True))
    if (
        edit is None or edit.version < timeline_version
        or (
            edit.version == timeline_version and saved_timeline_hash(edit.timeline) != timeline_hash
        )
    ):
        raise _source_changed()
    if edit.episode_id is None:
        # Complete-film Save always writes the canonical per-episode EditSession.
        return None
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
    ).order_by(DirectorBusinessFlowStepAttempt.id))).all()
    origins: list[RenderContextSaveRef] = []
    by_thread: dict[UUID, AgentSourceBasis] = {}
    for attempt, plan, run, decision in rows:
        receipt = attempt.receipt_ref or {}
        version, digest = receipt.get("timeline_version"), receipt.get("timeline_hash")
        if type(version) is not int or not isinstance(digest, str):
            raise _source_changed()
        if version > timeline_version:
            continue
        if (
            receipt.get("episode_id") != str(edit.episode_id)
            or (version == timeline_version and digest != timeline_hash)
            or run.workspace_id != project.workspace_id or run.actor_id != actor_id
            or plan.created_by_actor_id != actor_id or plan.master_run_id != run.id
            or plan.revision != attempt.plan_revision
            or plan_hash(plan.schema_version, plan.plan_data) != plan.plan_hash
            or decision.status != "accepted" or decision.payload.get("plan_hash") != plan.plan_hash
        ):
            raise _source_changed()
        basis = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
        if not basis.origins:
            continue
        by_thread[run.source_thread_id] = merge_source_bases(
            by_thread.get(run.source_thread_id, AgentSourceBasis()), basis,
        )
        origins.append(RenderContextSaveRef(
            plan_id=plan.id, plan_revision=plan.revision, plan_hash=plan.plan_hash,
            save_attempt_id=attempt.id, saved_version=version, saved_hash=digest,
        ))
    if not origins:
        return None
    episode_number = await session.scalar(select(Episode.episode_number).where(
        Episode.id == edit.episode_id, Episode.project_id == project.id,
    ))
    if episode_number is None:
        raise _source_changed()
    resolved: dict[str, MediaContextSourceGrant] = {}
    for thread_id, basis in sorted(by_thread.items()):
        grants = await freeze_media_context_sources(
            session, basis=basis, project=project, actor_id=actor_id,
            thread_id=thread_id, purpose="render",
        )
        if not grants:
            raise _source_changed()
        for grant in grants:
            key = media_execution_hash(grant.model_dump(mode="json", exclude={"input_role"}))
            resolved[key] = grant
    grants = tuple(
        grant.model_copy(update={"input_role": f"context:{index}"})
        for index, grant in enumerate(resolved.values())
    )
    return RenderContextSourceEvidence(
        project_id=project.id, actor_id=actor_id, origin_saves=tuple(origins),
        episode_number=episode_number, edit_session_id=edit.id, timeline_version=timeline_version,
        timeline_hash=timeline_hash,
        source_basis_hash=media_execution_hash(
            merge_source_bases(*by_thread.values()).model_dump(mode="json"),
        ),
        grants=grants,
    )


async def require_manual_render_sources(session: AsyncSession, run: NodeRun) -> None:
    raw = run.input_snapshot or {}
    version, digest = raw.get("timeline_version"), raw.get("timeline_hash")
    if type(version) is not int or not isinstance(digest, str):
        raise _source_changed()
    try:
        edit_session_id = UUID(str(raw.get("edit_session_id")))
    except ValueError as exc:
        raise _source_changed() from exc
    proof = await resolve_manual_render_context(
        session, project_id=run.project_id, actor_id=run.created_by,
        edit_session_id=edit_session_id,
        timeline_version=version, timeline_hash=digest,
    )
    if raw.get(RENDER_CONTEXT_SOURCE_EVIDENCE) != (
        proof.model_dump(mode="json") if proof else None
    ):
        raise _source_changed()
