"""Model profile API (spec §34–§37, §96–§97).

Routes are workspace- or project-scoped per repo convention (mirrors
provider-connections / generations). The API never exposes credentials, base
URLs or raw wire payloads (spec §47/§97); ``model_id`` + option values only.

The route layer lives under ``app.api`` (not ``app.providers``) to keep the
providers layer free of HTTP imports (boundary test §68).
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.access.projects import ProjectService
from app.api.deps import (
    CsrfDep,
    CurrentUser,
    SelectedWorkspace,
    SessionDep,
    require_selected_workspace,
)
from app.providers.execution_preflight import (
    ExecutionModelPreflightRead,
    resolve_execution_model_preflight,
)
from app.providers.model_profiles.models import (
    MediaConfig,
    ModelSlotBinding,
    SimpleModeSelection,
)
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.resolver import ModelBindingResolver
from app.providers.model_profiles.schemas import (
    BindingInput,
    EffectiveBindingRead,
    ModelSlotRead,
    ProfileCreate,
    ProfileRead,
    ProfileSummaryRead,
    ProfileUpdate,
    SimpleModeApply,
)
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.model_profiles.slots import (
    MODEL_SLOT_DEFINITIONS,
    P0_SLOTS,
    ModelSlot,
    slot_definition,
)

router = APIRouter(tags=["model-profiles"])


@router.get(
    "/model-slots",
    response_model=list[ModelSlotRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_model_slots() -> list[ModelSlotRead]:
    return [
        ModelSlotRead(
            id=str(definition.slot),
            display_name=_slot_display_name(definition.slot),
            capabilities=[str(c) for c in definition.required_capabilities],
            description=definition.description,
            p0_scope=definition.slot in P0_SLOTS,
        )
        for definition in MODEL_SLOT_DEFINITIONS.values()
    ]


def _slot_display_name(slot: ModelSlot) -> str:
    return {
        ModelSlot.PLANNING_BRIEF: "策划 / Brief",
        ModelSlot.PLANNING_SCRIPT: "剧本",
        ModelSlot.PLANNING_STORYBOARD: "分镜规划",
        ModelSlot.VISUAL_CHARACTER: "角色图",
        ModelSlot.VISUAL_STORYBOARD: "分镜图",
        ModelSlot.VISUAL_KEYFRAME: "镜头关键帧",
        ModelSlot.VISUAL_IMAGE_EDIT: "图片编辑",
        ModelSlot.VIDEO_SHOT: "镜头视频",
    }.get(slot, str(slot))


def _to_domain_bindings(
    raw: dict[str, BindingInput],
) -> dict[ModelSlot, ModelSlotBinding]:
    result: dict[ModelSlot, ModelSlotBinding] = {}
    for slot_value, item in raw.items():
        try:
            slot = ModelSlot(slot_value)
        except ValueError as exc:
            from app.providers.model_profiles.errors import profile_slot_unknown

            raise profile_slot_unknown(slot_value) from exc
        result[slot] = ModelSlotBinding(
            slot=slot,
            model_id=item.model_id,
            native_options=item.native_options,
            enabled=item.enabled,
        )
    return result


def _assert_workspace_profile(profile: ProductionModelProfile, workspace_id: UUID) -> None:
    if profile.workspace_id != workspace_id:
        from app.shared.errors import NotFoundError

        raise NotFoundError("model profile not found")


def _assert_selected_workspace(workspace_id: UUID, workspace: SelectedWorkspace) -> None:
    if workspace.id != workspace_id:
        from app.shared.errors import NotFoundError

        raise NotFoundError("workspace not found")


@router.get(
    "/workspaces/{workspace_id}/model-profiles",
    response_model=list[ProfileSummaryRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_workspace_profiles(
    workspace_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> list[ProfileSummaryRead]:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profiles = await service.list_workspace_profiles(workspace_id=workspace_id)
    return [
        ProfileSummaryRead(
            id=profile.id,
            workspace_id=profile.workspace_id,
            project_id=profile.project_id,
            name=profile.name,
            version=profile.version,
            is_default=profile.is_default,
            binding_slots=sorted(str(slot) for slot in profile.bindings),
            updated_at=profile.updated_at,
        )
        for profile in profiles
    ]


@router.post(
    "/workspaces/{workspace_id}/model-profiles",
    response_model=ProfileRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_selected_workspace)],
)
async def create_workspace_profile(
    workspace_id: UUID,
    body: ProfileCreate,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProfileRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.create(
        workspace_id=workspace_id,
        actor_id=user.id,
        name=body.name,
        bindings=_to_domain_bindings(body.bindings),
        is_default=body.is_default,
        copy_from=body.copy_from,
    )
    await session.commit()
    return await service.profile_read(profile)


@router.get(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}",
    response_model=ProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_workspace_profile(
    workspace_id: UUID,
    profile_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> ProfileRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    return await service.profile_read(profile)


@router.put(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}",
    response_model=ProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def update_workspace_profile(
    workspace_id: UUID,
    profile_id: UUID,
    body: ProfileUpdate,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProfileRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    bindings = _to_domain_bindings(body.bindings) if body.bindings is not None else None
    profile = await service.update(
        profile_id=profile_id,
        actor_id=user.id,
        name=body.name,
        bindings=bindings,
        is_default=body.is_default,
        expected_version=body.expected_version,
    )
    await session.commit()
    return await service.profile_read(profile)


@router.post(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}/simple-mode",
    response_model=ProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def apply_simple_mode(
    workspace_id: UUID,
    profile_id: UUID,
    body: SimpleModeApply,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProfileRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    profile = await service.apply_simple_mode(
        profile_id=profile_id,
        selection=SimpleModeSelection(
            llm_model_id=body.llm_model_id,
            image_model_id=body.image_model_id,
            video_model_id=body.video_model_id,
        ),
        actor_id=user.id,
        expected_version=body.expected_version,
    )
    await session.commit()
    return await service.profile_read(profile)


@router.delete(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=[Depends(require_selected_workspace)],
)
async def delete_workspace_profile(
    workspace_id: UUID,
    profile_id: UUID,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> Response:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    await service.delete(profile_id=profile_id, actor_id=user.id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/projects/{project_id}/model-profile",
    response_model=ProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_project_profile(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProfileRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProductionModelProfileService(session)
    profile = await service.get_project_profile(project_id=project.id)
    if profile is None:
        from app.providers.model_profiles.errors import profile_not_found

        raise profile_not_found()
    return await service.profile_read(profile)


@router.put(
    "/projects/{project_id}/model-profile",
    response_model=ProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def put_project_profile(
    project_id: UUID,
    body: ProfileUpdate,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProfileRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProductionModelProfileService(session)
    profile = await service.get_project_profile(project_id=project.id)
    if profile is None:
        # Snapshot the workspace default into a project profile on first write
        # (spec §54 Snapshot semantics — the project stops live-inheriting).
        workspace_default = await service.get_workspace_default(workspace_id=project.workspace_id)
        profile = await service.create(
            workspace_id=project.workspace_id,
            actor_id=user.id,
            name="项目模型方案",
            bindings={},
            project_id=project.id,
            copy_from=workspace_default.id if workspace_default is not None else None,
        )
    bindings = _to_domain_bindings(body.bindings) if body.bindings is not None else None
    profile = await service.update(
        profile_id=profile.id,
        actor_id=user.id,
        name=body.name,
        bindings=bindings,
        is_default=None if profile.project_id is not None else body.is_default,
        expected_version=body.expected_version,
    )
    await session.commit()
    return await service.profile_read(profile)


@router.get(
    "/projects/{project_id}/model-bindings/effective",
    response_model=list[EffectiveBindingRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def get_effective_bindings(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[EffectiveBindingRead]:
    """Preview the effective slot→model map for a project (spec §37). This is
    resolution preview only — it never calls a Provider."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProductionModelProfileService(session)
    profile = await service.get_effective_for_project(project=project)
    if profile is None:
        return []
    from app.providers.model_profiles.service import parse_bindings

    resolver = ModelBindingResolver(session)
    result: list[EffectiveBindingRead] = []
    for slot, binding in parse_bindings(profile.bindings).items():
        if not binding.enabled:
            continue
        # Preview resolves each slot with the capability the pipeline will
        # actually exercise (video.shot → image_to_video for P0), falling back
        # to the slot's first declared capability.
        from app.providers.model_profiles.node_snapshot import (
            planned_capability_for_slot,
        )

        preview_capability = (
            planned_capability_for_slot(slot) or slot_definition(slot).required_capabilities[0]
        )
        try:
            resolved = await resolver.resolve(
                workspace_id=project.workspace_id,
                project_id=project.id,
                slot=slot,
                capability=preview_capability,
            )
        except Exception:
            # Preview only: a slot whose bound model cannot serve the planned
            # capability (e.g. a t2v-only video model) is skipped, not 500.
            continue
        result.append(
            EffectiveBindingRead(
                slot=str(resolved.slot),
                capability=str(resolved.capability),
                model_id=resolved.model_id,
                source=resolved.source,
                profile_id=resolved.profile_id,
                profile_version=resolved.profile_version,
                native_options=resolved.native_options,
            )
        )
    return result


@router.get(
    "/projects/{project_id}/execution-models/preflight",
    response_model=ExecutionModelPreflightRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_execution_model_preflight(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    video_mode: Literal[
        "first_frame", "last_frame", "first_last_frame", "text_to_video", "omni_reference"
    ] = "first_frame",
) -> ExecutionModelPreflightRead:
    """Resolve the exact provider bindings production will freeze.

    The profile preview above answers which logical model a profile names.  A
    production run additionally needs an enabled, credentialed workspace
    ``ProviderModelBinding`` for the relevant purpose.  Returning that second
    answer explicitly prevents a UI from saying "use default" while the first
    paid action will fail with ``MODEL_BINDING_MISSING``.
    """

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await resolve_execution_model_preflight(session, project=project, video_mode=video_mode)


class MediaConfigRead(BaseModel):
    media_config_version: int
    image_model_binding_id: UUID | None
    video_model_binding_id: UUID | None
    voice_model_binding_id: UUID | None
    voice_options: dict[str, object]


class MediaConfigWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    image_model_binding_id: UUID | None = None
    video_model_binding_id: UUID | None = None
    voice_model_binding_id: UUID | None = None
    voice_options: dict[str, object] = Field(default_factory=dict)


def _media_config_read(config: MediaConfig) -> MediaConfigRead:
    return MediaConfigRead(
        media_config_version=config.media_config_version,
        image_model_binding_id=config.image_model_binding_id,
        video_model_binding_id=config.video_model_binding_id,
        voice_model_binding_id=config.voice_model_binding_id,
        voice_options=dict(config.voice_options),
    )


@router.get(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}/media-config",
    response_model=MediaConfigRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_media_config(
    workspace_id: UUID,
    profile_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> MediaConfigRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    return _media_config_read(await service.media_config(profile_id=profile_id))


@router.put(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}/media-config",
    response_model=MediaConfigRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def update_media_config(
    workspace_id: UUID,
    profile_id: UUID,
    body: MediaConfigWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> MediaConfigRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    updated = await service.update_media_config(
        profile_id=profile_id,
        actor_id=user.id,
        expected_version=body.expected_version,
        image_model_binding_id=body.image_model_binding_id,
        video_model_binding_id=body.video_model_binding_id,
        voice_model_binding_id=body.voice_model_binding_id,
        voice_options=dict(body.voice_options),
    )
    await session.commit()
    return _media_config_read(service._media_config(updated))


class MediaConfigReviewRead(BaseModel):
    media_config_version: int
    review_fingerprint: str
    conflicts: list[dict[str, object]]


class MediaConfigReconcileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    review_fingerprint: str = Field(min_length=64, max_length=64)
    image_model_binding_id: UUID | None = None
    video_model_binding_id: UUID | None = None
    voice_model_binding_id: UUID | None = None
    voice_options: dict[str, object] = Field(default_factory=dict)


@router.get(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}/media-config/review",
    response_model=MediaConfigReviewRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def review_media_config(
    workspace_id: UUID,
    profile_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> MediaConfigReviewRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    review = await service.media_config_review(profile_id=profile_id)
    return MediaConfigReviewRead(
        media_config_version=review.media_config_version,
        review_fingerprint=review.review_fingerprint,
        conflicts=review.conflicts,
    )


@router.post(
    "/workspaces/{workspace_id}/model-profiles/{profile_id}/media-config/reconcile",
    response_model=MediaConfigRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def reconcile_media_config(
    workspace_id: UUID,
    profile_id: UUID,
    body: MediaConfigReconcileWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> MediaConfigRead:
    _assert_selected_workspace(workspace_id, workspace)
    service = ProductionModelProfileService(session)
    profile = await service.get(profile_id=profile_id)
    _assert_workspace_profile(profile, workspace_id)
    updated = await service.reconcile_media_config(
        profile_id=profile_id,
        actor_id=user.id,
        expected_version=body.expected_version,
        review_fingerprint=body.review_fingerprint,
        image_model_binding_id=body.image_model_binding_id,
        video_model_binding_id=body.video_model_binding_id,
        voice_model_binding_id=body.voice_model_binding_id,
        voice_options=dict(body.voice_options),
    )
    await session.commit()
    return _media_config_read(service._media_config(updated))


class ModelBindingOptionRead(BaseModel):
    id: UUID
    media_type: str
    purpose: str
    model_id: str
    enabled: bool
    connection_name: str
    voice_ids: list[str] = Field(default_factory=list)


@router.get(
    "/workspaces/{workspace_id}/model-bindings",
    response_model=list[ModelBindingOptionRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_workspace_model_bindings(
    workspace_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
    media_type: str | None = None,
    purpose: str | None = None,
) -> list[ModelBindingOptionRead]:
    _assert_selected_workspace(workspace_id, workspace)
    from app.providers.catalog_models import ModelCatalogEntry
    from app.providers.models import ProviderConnection, ProviderModelBinding
    from app.providers.voice_binding import voice_ids_from_schema

    query = (
        select(ProviderModelBinding, ProviderConnection, ModelCatalogEntry)
        .join(ProviderConnection, ProviderConnection.id == ProviderModelBinding.connection_id)
        .outerjoin(ModelCatalogEntry, ModelCatalogEntry.id == ProviderModelBinding.catalog_entry_id)
        .where(
            ProviderModelBinding.workspace_id == workspace_id,
            ProviderConnection.workspace_id == workspace_id,
        )
    )
    if media_type:
        query = query.where(ProviderModelBinding.media_type == media_type)
    if purpose:
        query = query.where(ProviderModelBinding.purpose == purpose)
    rows = (
        await session.execute(
            query.order_by(ProviderModelBinding.media_type, ProviderModelBinding.purpose)
        )
    ).all()
    return [
        ModelBindingOptionRead(
            id=row.id,
            media_type=row.media_type,
            purpose=row.purpose,
            model_id=row.model_id,
            enabled=row.enabled and connection.enabled,
            connection_name=connection.display_name,
            voice_ids=voice_ids_from_schema(entry.option_schema_json)
            if entry and row.media_type == "voice"
            else [],
        )
        for row, connection, entry in rows
    ]
