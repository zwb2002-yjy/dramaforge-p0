"""Project HTTP routes (S1.2 + V1 CreativeTemplate profile)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.access.creative_direction import StoryDirectionComparison
from app.access.models import Project, ProjectCreativeProfile
from app.access.project_intent import DurationSeconds, ProjectIntent, ProjectUpdateImpact, WorkType
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.v1 import workbench as _workbench
from app.contracts.domain_events import ProjectChanged
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.execution.models import NodeRun
from app.production.application.events import append_production_notice
from app.shared.db import set_rls_context
from app.shared.enums import ProjectStage
from app.shared.errors import ConflictError, NotFoundError

router = APIRouter(tags=["projects"], dependencies=[Depends(require_selected_workspace)])

router.include_router(_workbench.router)


class ProjectCreate(ProjectIntent):
    work_type: WorkType = Field(...)
    workspace_id: UUID
    name: str = Field(min_length=1, max_length=160)
    aspect_ratio: str = Field(pattern="^(9:16|16:9)$")
    target_platform: str = Field(default="general", max_length=40)
    start_type: Literal["TEMPLATE", "FREE"] = "FREE"
    template_key: str | None = Field(default=None, max_length=80)
    template_version: str | None = Field(default=None, max_length=40)
    director_autonomy: Literal["AUTO", "ASSIST", "MANUAL"] = "ASSIST"
    genre_key: str | None = Field(default=None, max_length=80)
    style_key: str | None = Field(default=None, max_length=80)


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, strict=True)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    work_type: WorkType | None = None
    creative_goal: str | None = Field(default=None, max_length=16000)
    audience: str | None = Field(default=None, max_length=2000)
    planned_duration_seconds: DurationSeconds | None = None
    planned_episode_count: int | None = Field(default=None, strict=True, ge=1, le=2147483647)


class ProjectCreativeProfileRead(BaseModel):
    id: UUID
    project_id: UUID
    start_type: str
    created_from_template_key: str | None
    template_version: str | None
    template_contract_hash: str | None
    director_autonomy: str
    selected_genre: str | None
    selected_style_ids: list[str]
    selected_skill_ids: list[str]
    selected_shot_language: str | None
    asset_slot_requirements: dict[str, object]
    strategy_snapshot: dict[str, object]
    version: int


class ProjectRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    workspace_id: UUID
    name: str
    stage: ProjectStage
    aspect_ratio: str
    target_platform: str
    work_type: WorkType | None
    creative_goal: str
    audience: str
    planned_duration_seconds: DurationSeconds | None
    planned_episode_count: int | None
    provider_dispatch_frozen: bool
    version: int
    creative_profile: ProjectCreativeProfileRead


class CreativeProfileUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    director_autonomy: Literal["AUTO", "ASSIST", "MANUAL"]


def _profile_read(profile: ProjectCreativeProfile) -> ProjectCreativeProfileRead:
    return ProjectCreativeProfileRead(
        id=profile.id,
        project_id=profile.project_id,
        start_type=profile.start_type,
        created_from_template_key=profile.created_from_template_key,
        template_version=profile.template_version,
        template_contract_hash=profile.template_contract_hash,
        director_autonomy=profile.director_autonomy,
        selected_genre=profile.selected_genre,
        selected_style_ids=list(profile.selected_style_ids or []),
        selected_skill_ids=list(profile.selected_skill_ids or []),
        selected_shot_language=profile.selected_shot_language,
        asset_slot_requirements=dict(profile.asset_slot_requirements or {}),
        strategy_snapshot=dict(profile.strategy_snapshot or {}),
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
        start_type=body.start_type,
        template_key=body.template_key,
        template_version=body.template_version,
        director_autonomy=body.director_autonomy,
        genre_key=body.genre_key,
        style_key=body.style_key,
    )
    await session.commit()
    # ``SET LOCAL`` RLS context is cleared by commit.  Re-apply the new
    # project's scope before reading the profile for the response.
    await set_rls_context(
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
        await set_rls_context(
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
    await set_rls_context(
        session, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    return _project_read(project, await _profile_for_project(session, project.id))



class CreativeDirectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_profile_version: int = Field(ge=1)
    direction: str = Field(min_length=1, max_length=4000)
    comparison: StoryDirectionComparison | None = None


class CreativeDirectionRead(BaseModel):
    profile_version: int
    direction: str
    comparison: StoryDirectionComparison | None = None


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


@router.patch(
    "/projects/{project_id}/creative-profile",
    response_model=ProjectCreativeProfileRead,
)
async def update_project_creative_profile(
    project_id: UUID,
    body: CreativeProfileUpdateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ProjectCreativeProfileRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    profile = await session.scalar(
        select(ProjectCreativeProfile)
        .where(ProjectCreativeProfile.project_id == project_id)
        .with_for_update()
    )
    if profile is None:
        raise NotFoundError("project creative profile not found")
    if profile.version != body.expected_version:
        raise ConflictError(
            "creative profile version conflict",
            details={
                "expected_version": body.expected_version,
                "actual_version": profile.version,
            },
        )
    if profile.director_autonomy == body.director_autonomy:
        return _profile_read(profile)
    await DirectorTurnService(session).mark_project_stale(
        project_id=project_id,
        reason=f"User changed Director autonomy to {body.director_autonomy}.",
    )
    await DirectorRuntimeControlService(session).mark_project_stale(
        project_id=project_id,
    )
    profile.director_autonomy = body.director_autonomy
    profile.version = (profile.version or 1) + 1
    profile.updated_at = datetime.now(UTC)
    await session.commit()
    return _profile_read(profile)
