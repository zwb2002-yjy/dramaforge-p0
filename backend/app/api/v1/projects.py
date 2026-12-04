"""Projects API."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy import select

from app.access.guard import select_access_scope
from app.access.models import Project, ProjectCreativeProfile
from app.access.project_intent import ProjectIntent, ProjectUpdateImpact
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.schemas.projects import (
    CreativeDirectionBody,
    CreativeDirectionRead,
    ExecutionPlanRead,
    ExecutionRead,
    FormalKeyframeBody,
    FormalKeyframeRead,
    FormalVideoBody,
    FormalVideoRead,
    ProjectCreate,
    ProjectCreativeProfileRead,
    ProjectRead,
    ProjectUpdate,
    RepairCloseBody,
    RepairCreateBody,
    RepairExecuteRead,
    RepairStepExecuteBody,
    RepairStepPlanBody,
    ShotDesignRead,
    ShotDesignUpdate,
    WorkspaceStateRead,
    WorkspaceStateUpdate,
)
from app.api.schemas.workbench import ShotWorkbenchRead
from app.assets.schemas import editable_shot_director_state
from app.assets.voice import VoiceOptionsRead
from app.contracts.domain_events import FormalSelected, ProjectChanged
from app.contracts.production_commands import ExecutionBody, ExecutionPlanBody
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun
from app.production.application.commands import (
    ProductionCommands,
    execution_receipt,
)
from app.production.application.commands import (
    execution_input as _execution_input,
)
from app.production.application.events import (
    append_delivery_facts_changed,
    append_production_notice,
)
from app.production.formal_selection import set_formal_keyframe, set_formal_video
from app.production.repair_service import (
    RepairPlanRead,
    RepairRequestRead,
    RepairService,
    RepairStepPlanRead,
    record_repair_adoption,
)
from app.production.trace import ExecutionTraceRead, build_execution_trace
from app.production.workbench_execution import (
    WorkbenchExecutionService,
)
from app.providers.voice_config import voice_options_for_project
from app.shared.enums import ProjectStage
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.workbench.scene_service import ShotWorkbenchService
from app.workbench.shot_service import ShotDesignService
from app.workbench.workspace_state_service import WorkspaceStateService

router = APIRouter(tags=["projects"], dependencies=[Depends(require_selected_workspace)])


def _profile_read(profile: ProjectCreativeProfile) -> ProjectCreativeProfileRead:
    return ProjectCreativeProfileRead(
        id=profile.id,
        project_id=profile.project_id,
        selected_genre=profile.selected_genre,
        selected_style_ids=list(profile.selected_style_ids or []),
        selected_skill_ids=list(profile.selected_skill_ids or []),
        selected_shot_language=profile.selected_shot_language,
        asset_slot_requirements=dict(profile.asset_slot_requirements or {}),
        strategy_snapshot={
            key: value
            for key, value in (profile.strategy_snapshot or {}).items()
            if key in {
                "creative_capabilities",
                "creative_direction",
                "creative_direction_comparison",
            }
        },
        version=profile.version,
    )


def _project_read(
    project: Project,
    profile: ProjectCreativeProfile,
) -> ProjectRead:
    intent = ProjectIntent.model_validate(project)
    return ProjectRead(
        id=project.id,
        workspace_id=project.workspace_id,
        name=project.name,
        stage=(
            project.stage
            if isinstance(project.stage, ProjectStage)
            else ProjectStage(project.stage)
        ),
        aspect_ratio=project.aspect_ratio,
        target_platform=project.target_platform,
        work_type=intent.work_type,
        creative_goal=intent.creative_goal,
        audience=intent.audience,
        planned_duration_seconds=intent.planned_duration_seconds,
        planned_episode_count=intent.planned_episode_count,
        provider_dispatch_frozen=project.provider_dispatch_frozen,
        version=project.version,
        creative_profile=_profile_read(profile),
    )


async def _profile_for_project(
    session: SessionDep,
    project_id: UUID,
) -> ProjectCreativeProfile:
    profile = await session.scalar(
        select(ProjectCreativeProfile).where(ProjectCreativeProfile.project_id == project_id)
    )
    if profile is None:
        raise NotFoundError("project creative profile not found")
    return profile


@router.post("/projects", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectCreate,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProjectRead:
    project = await ProjectService(session).create_project(
        workspace_id=body.workspace_id,
        name=body.name,
        aspect_ratio=body.aspect_ratio,
        actor=user,
        work_type=body.work_type,
        creative_goal=body.creative_goal,
        audience=body.audience,
        planned_duration_seconds=body.planned_duration_seconds,
        planned_episode_count=body.planned_episode_count,
        target_platform=body.target_platform,
        genre_key=body.genre_key,
        style_key=body.style_key,
    )
    await session.commit()
    # ``SET LOCAL`` RLS context is cleared by commit.  Re-apply the new
    # project's scope before reading the profile for the response.
    await select_access_scope(
        session,
        user_id=user.id,
        workspace_id=project.workspace_id,
        project_id=project.id,
    )
    profile = await _profile_for_project(session, project.id)
    return _project_read(project, profile)


@router.get("/workspaces/{workspace_id}/projects", response_model=list[ProjectRead])
async def list_workspace_projects(
    workspace_id: UUID, user: CurrentUser, session: SessionDep
) -> list[ProjectRead]:
    projects = await ProjectService(session).list_projects_for_owner(
        workspace_id=workspace_id, actor=user
    )
    result: list[ProjectRead] = []
    for project in projects:
        # Creative profiles are deliberately project-scoped by FORCE RLS.
        # A workspace-wide profile query therefore sees zero rows. Rebind the
        # project context for each already-authorized Project before reading
        # its profile; never weaken the database policy for lobby convenience.
        await select_access_scope(
            session,
            user_id=user.id,
            workspace_id=workspace_id,
            project_id=project.id,
        )
        profile = await _profile_for_project(session, project.id)
        result.append(_project_read(project, profile))
    return result


@router.get("/projects/{project_id}", response_model=ProjectRead)
async def get_project(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProjectRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    profile = await _profile_for_project(session, project.id)
    return _project_read(project, profile)


@router.post("/projects/{project_id}/intent-preview", response_model=ProjectUpdateImpact)
async def preview_project_update(
    project_id: UUID, body: ProjectUpdate, user: CurrentUser, session: SessionDep, _: CsrfDep,
) -> ProjectUpdateImpact:
    return await ProjectService(session).preview_project_update(
        project_id=project_id, actor=user, expected_version=body.expected_version,
        updates=body.model_dump(exclude_unset=True, exclude={"expected_version"}),
    )


@router.patch("/projects/{project_id}", response_model=ProjectRead)
async def update_project(
    project_id: UUID, body: ProjectUpdate, user: CurrentUser, session: SessionDep, _: CsrfDep,
) -> ProjectRead:
    project = await ProjectService(session).update_project(
        project_id=project_id, actor=user, expected_version=body.expected_version,
        updates=body.model_dump(exclude_unset=True, exclude={"expected_version"}),
    )
    if project.version != body.expected_version:
        await append_production_notice(
            session, project_id=project.id, actor_id=user.id,
            notice=ProjectChanged(project_id=project.id, project_version=project.version),
        )
    await session.commit()
    await select_access_scope(
        session, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    return _project_read(project, await _profile_for_project(session, project.id))


@router.get("/projects/{project_id}/creative-direction", response_model=CreativeDirectionRead)
async def get_creative_direction(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> CreativeDirectionRead:
    version, direction, comparison = await ProjectService(session).get_creative_direction(
        project_id=project_id, actor=user
    )
    return CreativeDirectionRead(
        profile_version=version, direction=direction, comparison=comparison
    )


@router.post("/projects/{project_id}/creative-direction", response_model=CreativeDirectionRead)
async def set_creative_direction(
    project_id: UUID,
    body: CreativeDirectionBody,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> CreativeDirectionRead:
    """One explicit direction note with profile-version CAS; no implicit rewrite."""
    service = ProjectService(session)
    if not body.direction and body.comparison is not None:
        raise ValidationAppError("清除创作方向时不能保留旧方向比较")
    if body.comparison and body.comparison.source_message_id:
        await service.get_project_for_owner(project_id=project_id, actor=user)
        origin = await session.scalar(
            select(DirectorMessage.id)
            .join(DirectorThread, DirectorThread.id == DirectorMessage.thread_id)
            .where(
                DirectorMessage.id == body.comparison.source_message_id,
                DirectorMessage.project_id == project_id,
                DirectorMessage.role == "assistant",
                DirectorThread.project_id == project_id,
                DirectorThread.scope_type == "project",
                DirectorThread.scope_entity_id == project_id,
            )
        )
        if origin is None:
            raise NotFoundError("本项目中找不到该方向讨论")
    version, direction = await service.set_creative_direction(
        project_id=project_id,
        actor=user,
        expected_profile_version=body.expected_profile_version,
        direction=body.direction,
        comparison=body.comparison,
    )
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return CreativeDirectionRead(
        profile_version=version, direction=direction, comparison=body.comparison
    )


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
    expected_version: int = Query(ge=1),
) -> Response:
    project = await ProjectService(session).lock_project_for_deletion(
        project_id=project_id,
        actor=user,
        expected_version=expected_version,
    )
    active_run = await session.scalar(
        select(NodeRun.id)
        .where(
            NodeRun.project_id == project_id,
            NodeRun.status.in_(("queued", "running", "cancel_requested")),
        )
        .limit(1)
    )
    active_turn = await session.scalar(
        select(DirectorTurn.id)
        .where(
            DirectorTurn.project_id == project_id,
            DirectorTurn.status.in_(("queued", "thinking", "awaiting_user", "awaiting_execution")),
        )
        .limit(1)
    )
    if active_run is not None or active_turn is not None:
        raise ConflictError(
            "项目仍有生成或导演任务未结束，请先完成或取消任务后再删除。",
            details={"code": "PROJECT_ACTIVE_WORK"},
        )
    # Keep production and provider history under their original immutable IDs.
    project.deleted_at = datetime.now(UTC)
    project.provider_dispatch_frozen = True
    project.version += 1
    project.updated_at = project.deleted_at
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/projects/{project_id}/voice-options", response_model=VoiceOptionsRead)
async def get_voice_options(
    project_id: UUID, user: CurrentUser, session: SessionDep
) -> VoiceOptionsRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    return await voice_options_for_project(session, project=project)


@router.get("/projects/{project_id}/workspace-state", response_model=WorkspaceStateRead)
async def get_workspace_state(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> WorkspaceStateRead:
    state = await WorkspaceStateService(session).get_workspace_state(
        project_id=project_id, actor=user
    )
    return WorkspaceStateRead(state=state)


@router.patch("/projects/{project_id}/workspace-state", response_model=WorkspaceStateRead)
async def update_workspace_state(
    project_id: UUID,
    body: WorkspaceStateUpdate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> WorkspaceStateRead:
    state = await WorkspaceStateService(session).update_workspace_state(
        project_id=project_id, actor=user, state=dict(body.state)
    )
    await session.commit()
    return WorkspaceStateRead(state=state)


@router.patch(
    "/projects/{project_id}/shots/{shot_id}/design",
    response_model=ShotDesignRead,
)
async def update_shot_design(
    project_id: UUID,
    shot_id: UUID,
    body: ShotDesignUpdate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ShotDesignRead:
    shot = await ShotDesignService(session).update_shot_design(
        project_id=project_id,
        shot_id=shot_id,
        actor=user,
        expected_version=body.expected_version,
        director_state=(
            body.director_state.model_dump() if body.director_state is not None else None
        ),
        image_prompt=body.image_prompt,
        video_prompt=body.video_prompt,
        suggestion=body.suggestion,
    )
    await append_delivery_facts_changed(session, project_id=project_id, actor_id=user.id)
    await session.commit()
    return ShotDesignRead(
        id=shot.id,
        project_id=shot.project_id,
        scene_id=shot.scene_id,
        shot_number=shot.shot_number,
        version=shot.version,
        director_state=editable_shot_director_state(shot.director_state or {}),
        image_prompt=shot.image_prompt,
        video_prompt=shot.video_prompt,
        updated_at=shot.updated_at,
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/workbench",
    response_model=ShotWorkbenchRead,
)
async def get_shot_workbench(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ShotWorkbenchRead:
    workbench = await ShotWorkbenchService(session).get_workbench(
        project_id=project_id, shot_id=shot_id, actor=user
    )
    return ShotWorkbenchRead.model_validate(workbench)


# ---------------------------------------------------------------------------
# P4-07 New Execution API: execution-plan preview + executions dispatch.
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{project_id}/shots/{shot_id}/execution-plan",
    response_model=ExecutionPlanRead,
)
async def create_execution_plan(
    project_id: UUID,
    shot_id: UUID,
    body: ExecutionPlanBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ExecutionPlanRead:
    """Preview a frozen execution plan. Never calls a Provider."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_execution_input(project_id, shot_id, body),
        allow_unaccepted_approximations=True,
    )
    # Advisory: real pure Compiler mapping, not transport-verified Provider wire.
    # Keep it outside the executable plan fingerprint.
    compiler_contract_preview = await service.preview_compiler_contract(project=project, plan=plan)
    return ExecutionPlanRead(
        plan=plan,
        plan_fingerprint=plan.plan_fingerprint or "",
        compiler_contract_preview=compiler_contract_preview,
    )


async def _execution_read(session: SessionDep, run: NodeRun) -> ExecutionRead:
    receipt = await execution_receipt(session, run)
    return ExecutionRead(**receipt.model_dump())


@router.get(
    "/projects/{project_id}/shots/{shot_id}/executions/receipt",
    response_model=ExecutionRead,
)
async def get_execution_receipt(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    stage: Literal["image_keyframe", "video"],
    idempotency_key: str = Query(min_length=1, max_length=2000),
) -> ExecutionRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    run = await WorkbenchExecutionService(session, user_id=user.id).find_command_receipt(
        project_id=project_id,
        shot_id=shot_id,
        stage=stage,
        command_key=idempotency_key,
    )
    if run is None:
        raise NotFoundError("Execution command has no committed receipt")
    return await _execution_read(session, run)


@router.post(
    "/projects/{project_id}/shots/{shot_id}/executions",
    response_model=ExecutionRead,
)
async def create_execution(
    project_id: UUID,
    shot_id: UUID,
    body: ExecutionBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key",
        min_length=1,
        max_length=2000,
    ),
) -> ExecutionRead:
    """Dispatch one shot execution. The server re-validates the plan
    fingerprint / expected shot version / accepted approximations before
    creating the queued NodeRun (03 §37)."""
    receipt = await ProductionCommands(session).submit_user_execution(
        actor=user,
        project_id=project_id,
        shot_id=shot_id,
        body=body,
        command_key=idempotency_key,
    )
    await session.commit()
    return ExecutionRead(**receipt.model_dump())


@router.post(
    "/projects/{project_id}/shots/{shot_id}/formal-keyframe",
    response_model=FormalKeyframeRead,
)
async def set_shot_formal_keyframe(
    project_id: UUID,
    shot_id: UUID,
    body: FormalKeyframeBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> FormalKeyframeRead:
    """Mark one keyframe artifact as the shot's formal keyframe (03 §38).

    The product entry point enforces human review admission: a candidate may
    only become Formal once a stored human decision approves that exact Artifact.
    """
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = await set_formal_keyframe(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
        expected_shot_version=body.expected_shot_version,
    )
    await append_production_notice(
        session,
        project_id=project.id,
        actor_id=user.id,
        notice=FormalSelected(
            shot_id=shot_id,
            shot_version=shot.version,
            artifact_id=body.artifact_id,
            stage="image_keyframe",
        ),
    )
    # If a repair produced this candidate, record that the user adopted it.
    await record_repair_adoption(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
    )
    await session.commit()
    if shot.formal_keyframe_artifact_id is None:
        raise RuntimeError("formal keyframe selection was not persisted")
    return FormalKeyframeRead(
        shot_id=shot.id,
        formal_keyframe_artifact_id=shot.formal_keyframe_artifact_id,
        version=shot.version,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/formal-video",
    response_model=FormalVideoRead,
)
async def set_shot_formal_video(
    project_id: UUID,
    shot_id: UUID,
    body: FormalVideoBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> FormalVideoRead:
    """Mark one video artifact as the shot's formal video (03 §39).

    Same admission rule as the keyframe entry point: the human decision must be
    about this exact Artifact.
    """
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = await set_formal_video(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
        expected_shot_version=body.expected_shot_version,
    )
    await append_production_notice(
        session,
        project_id=project.id,
        actor_id=user.id,
        notice=FormalSelected(
            shot_id=shot_id, shot_version=shot.version, artifact_id=body.artifact_id, stage="video"
        ),
    )
    await record_repair_adoption(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=body.artifact_id,
    )
    await session.commit()
    if shot.formal_video_artifact_id is None:
        raise RuntimeError("formal video selection was not persisted")
    return FormalVideoRead(
        shot_id=shot.id,
        formal_video_artifact_id=shot.formal_video_artifact_id,
        version=shot.version,
    )


@router.get(
    "/projects/{project_id}/runs/{run_id}/trace",
    response_model=ExecutionTraceRead,
)
async def get_execution_trace(
    project_id: UUID,
    run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ExecutionTraceRead:
    """Structured execution trace for one NodeRun (03 §40)."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await build_execution_trace(
        session,
        project_id=project_id,
        run_id=run_id,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repair-plan",
    response_model=RepairPlanRead,
)
async def get_repair_plan(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> RepairPlanRead:
    """Compute a repair plan from open annotations (03 §57)."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await RepairService(session).build_repair_plan(
        project=project,
        shot_id=shot_id,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs",
    response_model=RepairRequestRead,
    status_code=201,
)
async def create_repair(
    project_id: UUID,
    shot_id: UUID,
    body: RepairCreateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> RepairRequestRead:
    """Persist a confirmed repair intent against the previewed plan hash."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = RepairService(session)
    request = await service.create_repair(
        project=project,
        user=user,
        shot_id=shot_id,
        option=body.repair_option,
        plan_hash=body.plan_hash,
        request_key=body.idempotency_key,
    )
    state = await service.read_repair(project=project, shot_id=shot_id, repair_id=request.id)
    await session.commit()
    return state


@router.get(
    "/projects/{project_id}/shots/{shot_id}/repairs",
    response_model=list[RepairRequestRead],
)
async def list_repairs(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[RepairRequestRead]:
    """Repairs that can be resumed after reopening the page."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await RepairService(session).list_repairs(project=project, shot_id=shot_id)


@router.get(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}",
    response_model=RepairRequestRead,
)
async def read_repair(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> RepairRequestRead:
    """One repair with its stored steps and the next action."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await RepairService(session).read_repair(
        project=project, shot_id=shot_id, repair_id=repair_id
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}/steps",
    response_model=RepairExecuteRead,
)
async def execute_repair_step(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    body: RepairStepExecuteBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> RepairExecuteRead:
    """Dispatch the next confirmed step; review steps are refused here."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = RepairService(session)
    request, step, run = await service.execute_step(
        project=project,
        user=user,
        shot_id=shot_id,
        repair_id=repair_id,
        expected_plan_fingerprint=body.expected_plan_fingerprint,
        expected_step_ordinal=body.expected_step_ordinal,
        expected_compiler_wire_fingerprint=body.expected_compiler_wire_fingerprint,
        accept_approximations=body.accept_approximations,
        idempotency_key=body.idempotency_key,
    )
    # Read before committing: the repair tables are RLS-scoped per transaction,
    # so a post-commit read starts a fresh scope and finds nothing.
    state = await service.read_repair(project=project, shot_id=shot_id, repair_id=request.id)
    await session.commit()
    return RepairExecuteRead(
        node_run_id=run.id,
        status=run.status,
        repair_option=request.option,
        repair_id=request.id,
        step_ordinal=step.ordinal,
        next_action=state.next_action,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}/step-plan",
    response_model=RepairStepPlanRead,
)
async def preview_repair_step(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    body: RepairStepPlanBody | None = None,
) -> RepairStepPlanRead:
    """Read-only media plan preview; no provider submission or queued run."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await RepairService(session).build_step_plan(
        project=project,
        user=user,
        shot_id=shot_id,
        repair_id=repair_id,
        accept_approximations=body.accept_approximations if body else False,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/repairs/{repair_id}/close",
    response_model=RepairRequestRead,
)
async def close_repair(
    project_id: UUID,
    shot_id: UUID,
    repair_id: UUID,
    body: RepairCloseBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> RepairRequestRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    state = await RepairService(session).close_repair(
        project=project,
        shot_id=shot_id,
        repair_id=repair_id,
        reason=body.reason,
    )
    await session.commit()
    return state
