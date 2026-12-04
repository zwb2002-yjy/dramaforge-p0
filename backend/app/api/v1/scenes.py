"""P3-01/P3-03/P3-04 scene summary, workspace snapshot, and structural commands."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.v1.schemas.scenes import (
    AnimaticDialogueTrackRead,
    SceneActionRead,
    SceneMergeHistoryRead,
    SceneOperationPreviewRead,
    SceneSummaryRead,
    SceneWorkspaceRead,
)
from app.assets.from_artifact_service import scene_dialogue_tracks
from app.assets.models import SceneMergeHistory, Shot
from app.assets.scene_service import SceneStructureService
from app.shared.errors import NotFoundError
from app.workbench.scene_service import SceneWorkspaceService
from app.workbench.scene_summary import SceneSummaryService

router = APIRouter(tags=["scenes"], dependencies=[Depends(require_selected_workspace)])


@router.get(
    "/projects/{project_id}/shots/{shot_id}/dialogue-track",
    response_model=AnimaticDialogueTrackRead,
)
async def read_animatic_dialogue_track(
    project_id: UUID, shot_id: UUID, user: CurrentUser, session: SessionDep
) -> AnimaticDialogueTrackRead:
    """Recheck only the current shot before or during audio preview."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    shot = await session.scalar(
        select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
    )
    if shot is None:
        raise NotFoundError("shot not found")
    tracks = await scene_dialogue_tracks(session, project_id, [shot])
    return AnimaticDialogueTrackRead.model_validate(tracks[str(shot_id)])


class SceneReorderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    new_scene_number: int = Field(ge=1, le=2147483647)
    target_scene_id: UUID | None = None


class SceneSplitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at_shot_number: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=160)
    location_name: str | None = Field(default=None, max_length=160)
    time_of_day: str | None = Field(default=None, max_length=40)


class SceneMergeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_scene_id: UUID


class ReorderConfirmation(SceneReorderBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class SplitConfirmation(SceneSplitBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


class MergeConfirmation(SceneMergeBody):
    preview_fingerprint: str = Field(pattern="^[0-9a-f]{64}$")


@router.get(
    "/projects/{project_id}/episodes/{episode_id}/scene-merge-history",
    response_model=list[SceneMergeHistoryRead],
)
async def scene_merge_history(
    project_id: UUID,
    episode_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> list[SceneMergeHistoryRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = await session.scalars(
        select(SceneMergeHistory)
        .where(
            SceneMergeHistory.project_id == project_id, SceneMergeHistory.episode_id == episode_id
        )
        .order_by(SceneMergeHistory.created_at.desc(), SceneMergeHistory.id)
        .limit(limit)
        .offset(offset)
    )
    return [SceneMergeHistoryRead.model_validate(row) for row in rows]


@router.get("/projects/{project_id}/scenes", response_model=list[SceneSummaryRead])
async def list_scene_summaries(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[SceneSummaryRead]:
    summaries = await SceneSummaryService(session).list_summaries(project_id=project_id, actor=user)
    return [SceneSummaryRead.model_validate(summary) for summary in summaries]


@router.get(
    "/projects/{project_id}/scenes/{scene_id}/workspace",
    response_model=SceneWorkspaceRead,
)
async def get_scene_workspace(
    project_id: UUID,
    scene_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> SceneWorkspaceRead:
    workspace = await SceneWorkspaceService(session).get_workspace(
        project_id=project_id, scene_id=scene_id, actor=user
    )
    return SceneWorkspaceRead.model_validate(workspace)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/reorder-preview",
    response_model=SceneOperationPreviewRead,
)
async def reorder_scene_preview(
    project_id: UUID, scene_id: UUID, body: SceneReorderBody, user: CurrentUser, session: SessionDep
) -> SceneOperationPreviewRead:
    preview = await SceneStructureService(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        operation="reorder",
        args=body.model_dump(),
        target_scene_id=body.target_scene_id,
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/reorder",
    response_model=SceneActionRead,
)
async def reorder_scene(
    project_id: UUID,
    scene_id: UUID,
    body: ReorderConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await SceneStructureService(session).reorder(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        new_scene_number=body.new_scene_number,
        target_scene_id=body.target_scene_id,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/copy",
    response_model=SceneActionRead,
    status_code=201,
)
async def copy_scene(
    project_id: UUID,
    scene_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await SceneStructureService(session).copy(
        project_id=project_id, scene_id=scene_id, actor=user
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/split-preview",
    response_model=SceneOperationPreviewRead,
)
async def split_scene_preview(
    project_id: UUID,
    scene_id: UUID,
    body: SceneSplitBody,
    user: CurrentUser,
    session: SessionDep,
) -> SceneOperationPreviewRead:
    preview = await SceneStructureService(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        operation="split",
        args=body.model_dump(),
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/split",
    response_model=SceneActionRead,
    status_code=201,
)
async def split_scene(
    project_id: UUID,
    scene_id: UUID,
    body: SplitConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene = await SceneStructureService(session).split(
        project_id=project_id,
        scene_id=scene_id,
        actor=user,
        at_shot_number=body.at_shot_number,
        title=body.title,
        location_name=body.location_name,
        time_of_day=body.time_of_day,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(id=scene.id, scene_number=scene.scene_number)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/merge-preview",
    response_model=SceneOperationPreviewRead,
)
async def merge_scene_preview(
    project_id: UUID,
    scene_id: UUID,
    body: SceneMergeBody,
    user: CurrentUser,
    session: SessionDep,
) -> SceneOperationPreviewRead:
    preview = await SceneStructureService(session).preview(
        project_id=project_id,
        scene_id=scene_id,
        operation="merge",
        args=body.model_dump(),
        target_scene_id=body.target_scene_id,
        actor=user,
    )
    return SceneOperationPreviewRead.model_validate(preview)


@router.post(
    "/projects/{project_id}/scenes/{scene_id}/merge",
    response_model=SceneActionRead,
)
async def merge_scene(
    project_id: UUID,
    scene_id: UUID,
    body: MergeConfirmation,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> SceneActionRead:
    scene, history_id = await SceneStructureService(session).merge(
        project_id=project_id,
        scene_id=scene_id,
        target_scene_id=body.target_scene_id,
        actor=user,
        preview_fingerprint=body.preview_fingerprint,
    )
    await session.commit()
    return SceneActionRead(
        id=scene.id, scene_number=scene.scene_number, merge_history_id=history_id
    )
