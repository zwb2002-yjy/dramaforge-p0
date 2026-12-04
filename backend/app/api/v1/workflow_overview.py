"""Workflow overview API (WF13) — project-wide wire-visible read model.

Read-only aggregation of the existing execution truth.  No new persistence and
no Provider access.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.access.models import Project
from app.access.projects import ProjectService
from app.api.deps import CurrentUser, SessionDep, require_selected_workspace
from app.assets.models import Episode, Scene, Shot
from app.director.workflows.workflow_read_models import (
    ProductionWorkflowOverview,
    build_project_production_overview,
)
from app.shared.errors import ValidationAppError

router = APIRouter(tags=["production-workflow"], dependencies=[Depends(require_selected_workspace)])


class ProductionWorkflowOverviewResponse(BaseModel):
    overview: ProductionWorkflowOverview


@router.get(
    "/projects/{project_id}/production-workflow/overview",
    response_model=ProductionWorkflowOverviewResponse,
)
async def get_project_production_overview(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProductionWorkflowOverviewResponse:
    """Episode → Scene → Shot workflow state + scene production statuses."""
    from app.production.model_contract import resolve_project_keyframe_manifest
    from app.providers.manifest import ModelManifest

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        (
            await session.execute(
                select(Episode, Scene)
                .join(Scene, Scene.episode_id == Episode.id)
                .where(Episode.project_id == project_id)
                .order_by(Episode.episode_number, Scene.scene_number)
            )
        )
        .tuples()
        .all()
    )
    shots = (
        (
            await session.execute(
                select(Shot).where(Shot.project_id == project_id).order_by(Shot.shot_number)
            )
        )
        .scalars()
        .all()
    )
    shots_by_scene: dict[UUID, list[Shot]] = {}
    for shot in shots:
        shots_by_scene.setdefault(shot.scene_id, []).append(shot)
    # Resolve the workspace keyframe manifest once so each scene's shots carry an
    # honest EXACT / APPROXIMATE / UNSUPPORTED capability assessment (read-only).
    manifests_by_scene: dict[UUID, ModelManifest] = {}
    try:
        project = await session.get(Project, project_id)
        if project is not None:
            manifest = await resolve_project_keyframe_manifest(
                session,
                project=project,
            )
            if isinstance(manifest, ModelManifest):
                scene_ids = {scene.id for _, scene in rows}
                manifests_by_scene = {sid: manifest for sid in scene_ids}
    except (ValidationError, ValidationAppError):
        manifests_by_scene = {}
    overview = build_project_production_overview(
        project_id=project_id,
        scenes=list(rows),
        shots_by_scene=shots_by_scene,
        manifests_by_scene=manifests_by_scene,
    )
    return ProductionWorkflowOverviewResponse(overview=overview)
