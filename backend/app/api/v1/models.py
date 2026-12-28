"""Models API."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select

from app.access.egress_models import ProviderDestinationRevision
from app.access.projects import ProjectService
from app.api.deps import (
    CsrfDep,
    CurrentUser,
    SelectedWorkspace,
    SessionDep,
    SettingsDep,
    require_selected_workspace,
)
from app.api.schemas.models import (
    CandidateIssueRead,
    CapabilityRead,
    ConnectionCreate,
    ConnectionPatch,
    ConnectionRead,
    CredentialWrite,
    DestinationRead,
    DestinationWrite,
    GenerationEvidenceRead,
    ManifestRead,
    ModelBindingCreate,
    ModelBindingOptionRead,
    ModelBindingRead,
    ModelCandidateRead,
    ModelRead,
    ProbeRead,
    ProbeRequest,
    ProjectBindingDetailRead,
    ProviderPluginModelRead,
    ProviderPluginRead,
    QualityEvidenceRead,
    QualityEvidenceWrite,
)
from app.contracts.production_commands import ExecutionPlanBody
from app.production.application.provider_generation_facts import ProviderGenerationFacts
from app.production.model_inspection import (
    GenerationCompileRead,
    GenerationSnapshotRead,
    ModelInspectionService,
    ModelQueryRead,
    Stage,
)
from app.production.workbench_execution import WorkbenchExecutionInput
from app.providers.bootstrap import default_v3_registry
from app.providers.capabilities import Capability
from app.providers.capability_summary import summarize_model_capability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.catalog_publication import (
    catalog_new_create_blocker,
    effective_publication_lifecycle,
)
from app.providers.catalog_service import ModelCatalogService
from app.providers.connection_service import ProviderConnectionService
from app.providers.destinations import DestinationService
from app.providers.eligibility import (
    IMAGE_GENERATE,
    VIDEO_GENERATE,
    CandidateEvaluation,
    evaluate_candidate,
)
from app.providers.execution_preflight import (
    ExecutionModelPreflightRead,
    resolve_execution_model_preflight,
)
from app.providers.litellm_gateway.management import (
    GatewayConfigurationRead,
    GatewayKeyWrite,
    GatewayModelWrite,
    GatewayReference,
)
from app.providers.litellm_gateway.management_service import GatewayModelService
from app.providers.manifest import ModelCapabilityManifest, ModelManifest
from app.providers.model_profiles.models import ModelSlotBinding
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
    ProjectProfileRead,
    ProjectProfileUpdate,
)
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.model_profiles.slots import (
    MODEL_SLOT_DEFINITIONS,
    P0_SLOTS,
    ModelSlot,
    slot_definition,
)
from app.providers.models import (
    ProjectProviderBinding,
    ProviderCapabilityEvidence,
    ProviderConnection,
    ProviderModelBinding,
    ProviderQualityEvidence,
)
from app.providers.reference_delivery import (
    read_public_reference_bytes,
    resolve_public_reference,
)
from app.providers.registry import ModelRegistry, list_plugins
from app.shared.errors import NotFoundError, ValidationAppError

router = APIRouter(tags=["models"])


_MODEL_REGISTRY, _TRANSPORT_REGISTRY = default_v3_registry()


_CAPABILITY_DISPLAY_NAMES: dict[Capability, str] = {
    Capability.TEXT_GENERATE: "文本生成",
    Capability.IMAGE_GENERATE: "文生图 / 图生图",
    Capability.IMAGE_EDIT: "图片编辑",
    Capability.VIDEO_TEXT_TO_VIDEO: "文生视频",
    Capability.VIDEO_IMAGE_TO_VIDEO: "图生视频",
    Capability.VIDEO_LAST_FRAME_TO_VIDEO: "尾帧视频",
    Capability.VIDEO_FIRST_LAST_FRAME: "首尾帧视频",
    Capability.VIDEO_REFERENCE_TO_VIDEO: "多参考视频",
}


def _registry() -> ModelRegistry:
    return _MODEL_REGISTRY


@router.get(
    "/capabilities",
    response_model=list[CapabilityRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_capabilities() -> list[CapabilityRead]:
    return [
        CapabilityRead(
            id=str(capability),
            display_name=_CAPABILITY_DISPLAY_NAMES.get(capability, str(capability)),
        )
        for capability in Capability
    ]


@router.get(
    "/models",
    response_model=list[ModelRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_models(
    workspace: SelectedWorkspace,
    session: SessionDep,
    settings: SettingsDep,
    capability: str | None = None,
) -> list[ModelRead]:
    registry = _registry()
    from app.providers.litellm_gateway.workspace_registry import workspace_model_registry

    registry = await workspace_model_registry(
        session,
        workspace_id=workspace.id,
        base_registry=registry,
    )
    if capability is not None:
        try:
            selected = registry.find_by_capability(Capability(capability))
        except ValueError as exc:
            raise ValidationAppError(
                f"unknown capability: {capability}",
                details={"code": "UNKNOWN_CAPABILITY"},
            ) from exc
    else:
        selected = registry.list_models()
    # The LiteLLM gateway is process-level configuration, not a workspace
    # ProviderConnection. Keep this read surface aligned with ModelProfile reads.
    litellm_configured = bool(
        settings.litellm_gateway_url.strip() and settings.litellm_api_key.strip()
    )
    return [
        ModelRead(
            id=model.manifest.id,
            provider_id=model.manifest.provider_id,
            display_name=model.manifest.display_name,
            enabled=True,
            configured=(
                (bool(model.manifest.metadata.get("connection_id")) or litellm_configured)
                if model.manifest.provider_id == "litellm"
                else bool(model.manifest.metadata.get("binding_id"))
            ),
            available=(
                (
                    (bool(model.manifest.metadata.get("connection_id")) or litellm_configured)
                    and not model.manifest.metadata.get("new_create_blocker")
                )
                if model.manifest.provider_id == "litellm"
                else bool(model.manifest.metadata.get("binding_id"))
                and bool(model.manifest.metadata.get("account_verified"))
                and not model.manifest.metadata.get("new_create_blocker")
            ),
            availability_reason=model.manifest.metadata.get("new_create_blocker"),
            capabilities=sorted(str(cap) for cap in model.manifest.capability_specs),
            source=(
                "workspace"
                if model.manifest.metadata.get("connection_id")
                or model.manifest.metadata.get("binding_id")
                else "installed"
            ),
        )
        for model in selected
    ]


@router.get(
    "/models/{model_id:path}",
    response_model=ManifestRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_model_manifest(
    model_id: str,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> ManifestRead:
    from app.providers.litellm_gateway.workspace_registry import workspace_model_registry

    registry = await workspace_model_registry(
        session,
        workspace_id=workspace.id,
        base_registry=_registry(),
    )
    model = registry.get_or_none(model_id)
    if model is None:
        raise NotFoundError("model not found")
    manifest: ModelManifest = model.manifest
    return ManifestRead(
        id=manifest.id,
        provider_id=manifest.provider_id,
        model_name=manifest.model_name,
        display_name=manifest.display_name,
        execution_mode=str(manifest.execution_mode),
        supports_cancel=manifest.supports_cancel,
        capability_specs={
            str(capability): spec for capability, spec in manifest.capability_specs.items()
        },
    )


_OPERATION_PURPOSE: dict[str, str] = {
    IMAGE_GENERATE: "keyframe",
    VIDEO_GENERATE: "video",
}


def _candidate_read(
    binding: ProviderModelBinding,
    connection: ProviderConnection,
    entry: ModelCatalogEntry | None,
    evaluation: CandidateEvaluation,
) -> ModelCandidateRead:
    return ModelCandidateRead(
        model_binding_id=binding.id,
        provider=connection.provider_type,
        profile=connection.protocol_profile,
        model_id=binding.model_id,
        display_name=entry.display_name if entry is not None else binding.model_id,
        purpose=binding.purpose,
        eligible=evaluation.eligible,
        certified=evaluation.certified,
        supported_capabilities=evaluation.supported_capabilities,
        unmet_preferences=evaluation.unmet_preferences,
        evidence=evaluation.evidence,
        issues=[
            CandidateIssueRead(code=issue.code, detail=issue.detail)
            for issue in evaluation.issues
        ],
        estimated_cost=evaluation.estimated_cost,
    )


@router.get(
    "/projects/{project_id}/model-candidates",
    response_model=list[ModelCandidateRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_model_candidates(
    project_id: UUID,
    operation: Literal["image.generate", "video.generate"],
    user: CurrentUser,
    session: SessionDep,
) -> list[ModelCandidateRead]:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    purpose = _OPERATION_PURPOSE[operation]

    bindings = list(
        (
            await session.execute(
                select(ProviderModelBinding)
                .where(
                    ProviderModelBinding.workspace_id == project.workspace_id,
                    ProviderModelBinding.purpose == purpose,
                )
                .order_by(ProviderModelBinding.model_id)
            )
        )
        .scalars()
        .all()
    )
    candidates: list[ModelCandidateRead] = []
    for binding in bindings:
        connection = await session.scalar(
            select(ProviderConnection).where(ProviderConnection.id == binding.connection_id)
        )
        if connection is None:
            continue
        entry = (
            await session.get(ModelCatalogEntry, binding.catalog_entry_id)
            if binding.catalog_entry_id is not None
            else None
        )
        evaluation = await evaluate_candidate(
            session,
            binding=binding,
            connection=connection,
            catalog_entry=entry,
            operation=operation,
        )
        candidates.append(_candidate_read(binding, connection, entry, evaluation))
    return candidates


@router.get(
    "/projects/{project_id}/model-capabilities",
    dependencies=[Depends(require_selected_workspace)],
    response_model=ModelQueryRead,
)
async def get_model_capabilities(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    model_id: str | None = None,
    stage: Stage | None = None,
    slot: ModelSlot | None = None,
    mode_id: str | None = None,
) -> ModelQueryRead:
    return await ModelInspectionService(session, actor=user).get_model_capabilities(
        project_id=project_id,
        model_id=model_id,
        stage=stage,
        slot=slot,
        mode_id=mode_id,
    )


@router.post(
    "/projects/{project_id}/shots/{shot_id}/compile-preview",
    dependencies=[Depends(require_selected_workspace)],
    response_model=GenerationCompileRead,
)
async def preview_generation_compile(
    project_id: UUID,
    shot_id: UUID,
    body: ExecutionPlanBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> GenerationCompileRead:
    return await ModelInspectionService(session, actor=user).preview_generation_compile(
        project_id=project_id,
        request=WorkbenchExecutionInput(
            project_id=project_id,
            shot_id=shot_id,
            **body.model_dump(),
        ),
    )


@router.get(
    "/projects/{project_id}/shots/{shot_id}/generations/{run_id}/snapshot",
    dependencies=[Depends(require_selected_workspace)],
    response_model=GenerationSnapshotRead,
)
async def get_generation_snapshot(
    project_id: UUID,
    shot_id: UUID,
    run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> GenerationSnapshotRead:
    return await ModelInspectionService(session, actor=user).get_generation_snapshot(
        project_id=project_id,
        shot_id=shot_id,
        run_id=run_id,
    )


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
        if definition.slot.startswith("planning.")
    ]


def _slot_display_name(slot: ModelSlot) -> str:
    return {
        ModelSlot.PLANNING_BRIEF: "策划 / Brief",
        ModelSlot.PLANNING_SCRIPT: "剧本",
        ModelSlot.PLANNING_STORYBOARD: "分镜规划",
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
    if profile.workspace_id != workspace_id or profile.project_id is not None:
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
            binding_slots=sorted(slot for slot in profile.bindings if slot.startswith("planning.")),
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
    response_model=ProjectProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def get_project_profile(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProjectProfileRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProductionModelProfileService(session)
    return await service.read_project_configuration(project)


@router.put(
    "/projects/{project_id}/model-profile",
    response_model=ProjectProfileRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def put_project_profile(
    project_id: UUID,
    body: ProjectProfileUpdate,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProjectProfileRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    service = ProductionModelProfileService(session)
    bindings = _to_domain_bindings(body.bindings) if body.bindings is not None else None
    profile = await service.save_project_configuration(
        project=project,
        actor_id=user.id,
        body=body,
        bindings=bindings,
    )
    result = await service.read_project_configuration(project, profile)
    await session.commit()
    return result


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
    from app.providers.model_profiles.service import parse_planning_bindings

    resolver = ModelBindingResolver(session)
    result: list[EffectiveBindingRead] = []
    for slot, binding in parse_planning_bindings(profile.bindings).items():
        if not binding.enabled:
            continue
        preview_capability = slot_definition(slot).required_capabilities[0]
        try:
            resolved = await resolver.resolve(
                workspace_id=project.workspace_id,
                project_id=project.id,
                slot=slot,
                capability=preview_capability,
            )
        except Exception:
            # An unavailable planning binding is omitted from this preview.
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
    production run additionally needs an enabled workspace ``ProviderModelBinding``
    with a valid connection revision for the relevant purpose. Returning that second
    answer explicitly prevents a UI from saying "use default" while the first
    paid action will fail with ``MODEL_BINDING_MISSING``.
    """

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await resolve_execution_model_preflight(session, project=project, video_mode=video_mode)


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


@router.get("/provider-plugins", response_model=list[ProviderPluginRead])
async def list_provider_plugins(session: SessionDep) -> list[ProviderPluginRead]:
    """Return the installed plugin contracts and catalog models.

    This is deliberately metadata-only: credentials and workspace connections
    remain private. The frontend uses this response to render provider setup,
    capability probes, and model binding choices without hard-coded supplier
    names or model ids.
    """
    entries = await ModelCatalogService(session).list_entries()
    by_plugin: dict[tuple[str, str], list[ProviderPluginModelRead]] = {}
    for entry in entries:
        manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
        blocker = catalog_new_create_blocker(
            entry.provider_type,
            entry.protocol_profile,
            entry.model_id,
            entry.model_revision,
            entry.contract_manifest_hash,
            schema_version=entry.capability_manifest_json.get("schema_version", "1"),
            lifecycle=entry.lifecycle,
            catalog_source=entry.catalog_source,
        )
        operations = entry.capability_manifest_json.get("operations") or {}
        capabilities = sorted(
            {
                str(capability)
                for operation in operations.values()
                if isinstance(operation, dict)
                for capability in (operation.get("capabilities") or [])
            }
        )
        by_plugin.setdefault((entry.provider_type, entry.protocol_profile), []).append(
            ProviderPluginModelRead(
                catalog_entry_id=entry.id,
                capability_manifest_hash=entry.contract_manifest_hash,
                model_id=entry.model_id,
                display_name=entry.display_name,
                media_type=entry.media_kind,
                model_revision=entry.model_revision,
                lifecycle=effective_publication_lifecycle(
                    entry.provider_type, entry.protocol_profile, entry.model_id, entry.lifecycle
                ),
                implementation_status=manifest.implementation_status,
                catalog_source=entry.catalog_source,
                capabilities=capabilities,
                option_schema=dict(entry.option_schema_json or {}),
                capability_summary=summarize_model_capability(manifest, new_create_blocker=blocker),
                new_create_blocker=blocker,
            )
        )
    result: list[ProviderPluginRead] = []
    for plugin in list_plugins():
        models = by_plugin.get((plugin.provider_type, plugin.protocol_profile), [])
        result.append(
            ProviderPluginRead(
                provider_type=plugin.provider_type,
                protocol_profile=plugin.protocol_profile,
                display_name=plugin.display_name,
                default_base_url=plugin.default_base_url,
                kind="text" if plugin.provider_type == "litellm" else "media",
                implemented=plugin.implemented,
                auth_modes=sorted(plugin.auth_modes),
                manual_model_ids=plugin.manual_model_ids,
                paid_capabilities=sorted(plugin.paid_capabilities),
                capabilities=sorted(
                    set(plugin.capability_purposes)
                    | set(plugin.paid_capabilities)
                    | {"auth_models"}
                ),
                model_list_path=plugin.model_list_path,
                models=models,
            )
        )
    return result


async def _connection_read(
    service: ProviderConnectionService, connection: ProviderConnection
) -> ConnectionRead:
    # Report the stored credential, not an assumption: a connection can exist
    # without one (created before a key was saved, or after its credential row was
    # removed), and claiming "已保存" then is a state lie the Owner cannot detect.
    credential_version = await service.credential_version(connection)
    revision = await service.current_connection_revision(connection=connection)
    return ConnectionRead(
        id=connection.id,
        workspace_id=connection.workspace_id,
        provider_type=connection.provider_type,
        display_name=connection.display_name,
        base_url=connection.base_url,
        protocol_profile=connection.protocol_profile,
        auth_mode=connection.auth_mode,
        enabled=connection.enabled,
        credential_configured=credential_version is not None,
        credential_key_version=credential_version,
        verification_status=connection.verification_status,
        verified_at=connection.verified_at,
        connection_revision_id=revision.id,
        gateway_ref=GatewayReference.model_validate(connection.gateway_ref)
        if connection.gateway_ref
        else None,
    )


def _probe_read(evidence: ProviderCapabilityEvidence) -> ProbeRead:
    return ProbeRead(
        probe_id=evidence.id,
        capability=evidence.capability,
        status=evidence.status,
        evidence_level=evidence.evidence_level,
        http_status=evidence.http_status,
        provider_request_id=evidence.provider_request_id,
        reference_artifact_id=evidence.reference_artifact_id,
        model_binding_id=evidence.model_binding_id,
        remote_query_kind=evidence.remote_query_kind,
        request_fingerprint=evidence.request_fingerprint,
        tested_at=evidence.tested_at,
        error_code=evidence.error_code,
        discovered_model_ids=list(evidence.discovered_model_ids or []),
        connection_revision_id=evidence.connection_revision_id,
    )


def _model_read(
    binding: ProviderModelBinding, *, generation_evidence: GenerationEvidenceRead | None = None
) -> ModelBindingRead:
    return ModelBindingRead(
        id=binding.id,
        connection_id=binding.connection_id,
        media_type=binding.media_type,
        model_id=binding.model_id,
        purpose=binding.purpose,
        enabled=binding.enabled,
        documented=binding.documented,
        contract_tested=binding.contract_tested,
        account_verified=binding.account_verified,
        quality_gated=binding.quality_gated,
        catalog_entry_id=binding.catalog_entry_id,
        capability_manifest_hash=binding.capability_manifest_hash,
        remote_resource_kind=binding.remote_resource_kind,
        remote_resource_id=binding.remote_resource_id,
        invoke_model_value=binding.invoke_model_value,
        generation_evidence=generation_evidence,
    )


def _quality_read(evidence: ProviderQualityEvidence) -> QualityEvidenceRead:
    return QualityEvidenceRead(
        id=evidence.id,
        model_binding_id=evidence.model_binding_id,
        node_run_id=evidence.node_run_id,
        artifact_id=evidence.artifact_id,
        evidence_kind=evidence.evidence_kind,
        policy_id=evidence.policy_id,
        score=evidence.score,
        approved_by=evidence.approved_by,
        created_at=evidence.created_at,
    )


@router.post(
    "/workspaces/{workspace_id}/provider-connections/gateway",
    response_model=ConnectionRead,
    status_code=status.HTTP_201_CREATED,
)
async def register_gateway_model(
    workspace_id: UUID,
    body: GatewayModelWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    connection = await GatewayModelService(session).register(
        workspace_id=workspace_id, actor=user, body=body
    )
    if GatewayReference.model_validate(connection.gateway_ref).state != "ready":
        response.status_code = status.HTTP_202_ACCEPTED
    return await _connection_read(ProviderConnectionService(session), connection)


@router.put(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/gateway",
    response_model=ConnectionRead,
)
async def replace_gateway_model_version(
    workspace_id: UUID,
    connection_id: UUID,
    body: GatewayModelWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    connection = await GatewayModelService(session).register(
        workspace_id=workspace_id,
        actor=user,
        body=body,
        connection_id=connection_id,
    )
    if GatewayReference.model_validate(connection.gateway_ref).state != "ready":
        response.status_code = status.HTTP_202_ACCEPTED
    return await _connection_read(ProviderConnectionService(session), connection)


@router.put(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/gateway/credential",
    response_model=ConnectionRead,
)
async def rotate_gateway_model_key(
    workspace_id: UUID,
    connection_id: UUID,
    body: GatewayKeyWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    connection = await GatewayModelService(session).rotate_key(
        workspace_id=workspace_id,
        actor=user,
        connection_id=connection_id,
        body=body,
    )
    if GatewayReference.model_validate(connection.gateway_ref).state != "ready":
        response.status_code = status.HTTP_202_ACCEPTED
    return await _connection_read(ProviderConnectionService(session), connection)


@router.post(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/gateway/reconcile",
    response_model=ConnectionRead,
)
async def reconcile_gateway_model(
    workspace_id: UUID,
    connection_id: UUID,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    connection = await GatewayModelService(session).reconcile(
        workspace_id=workspace_id,
        actor=user,
        connection_id=connection_id,
    )
    return await _connection_read(ProviderConnectionService(session), connection)


@router.get(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/gateway/configuration",
    response_model=GatewayConfigurationRead,
)
async def read_gateway_model_configuration(
    workspace_id: UUID,
    connection_id: UUID,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
) -> GatewayConfigurationRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    return await GatewayModelService(session).configuration(
        workspace_id=workspace_id,
        actor=user,
        connection_id=connection_id,
    )


@router.post(
    "/workspaces/{workspace_id}/provider-connections",
    response_model=ConnectionRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_connection(
    workspace_id: UUID,
    body: ConnectionCreate,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    if body.provider_type == "litellm":
        raise ValidationAppError(
            "new LLM configurations require Proxy model management",
            details={"code": "LLM_PROXY_MANAGEMENT_REQUIRED"},
        )
    service = ProviderConnectionService(session)
    connection = await service.create_connection(
        workspace_id=workspace_id,
        actor=user,
        display_name=body.display_name,
        api_key=body.api_key.get_secret_value() if body.api_key else None,
        auth_mode=body.auth_mode,
        enabled=body.enabled,
        provider_type=body.provider_type,
        protocol_profile=body.protocol_profile,
        base_url=body.base_url,
    )
    # Workspace RLS settings are transaction-local; serialize all scoped reads
    # before commit so a successful write cannot turn into a false 422 response.
    response = await _connection_read(service, connection)
    await session.commit()
    return response


@router.get(
    "/workspaces/{workspace_id}/provider-connections",
    response_model=list[ConnectionRead],
)
async def list_connections(
    workspace_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> list[ConnectionRead]:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    service = ProviderConnectionService(session)
    return [
        await _connection_read(service, connection)
        for connection in await service.list_connections(workspace_id=workspace_id)
    ]


@router.get(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}",
    response_model=ConnectionRead,
)
async def get_connection(
    workspace_id: UUID,
    connection_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    service = ProviderConnectionService(session)
    return await _connection_read(
        service,
        await service.get_connection(workspace_id=workspace_id, connection_id=connection_id),
    )


@router.patch(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}",
    response_model=ConnectionRead,
)
async def patch_connection(
    workspace_id: UUID,
    connection_id: UUID,
    body: ConnectionPatch,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    service = ProviderConnectionService(session)
    connection = await service.update_connection(
        workspace_id=workspace_id,
        connection_id=connection_id,
        actor=user,
        display_name=body.display_name,
        enabled=body.enabled,
        base_url=body.base_url,
    )
    response = await _connection_read(service, connection)
    await session.commit()
    return response


@router.put(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/credential",
    response_model=ConnectionRead,
)
async def put_connection_credential(
    workspace_id: UUID,
    connection_id: UUID,
    body: CredentialWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ConnectionRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    service = ProviderConnectionService(session)
    connection = await service.update_credential(
        workspace_id=workspace_id,
        connection_id=connection_id,
        actor=user,
        api_key=body.api_key.get_secret_value(),
    )
    response = await _connection_read(service, connection)
    await session.commit()
    return response


@router.post(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/probes",
    response_model=ProbeRead,
)
async def run_probe(
    workspace_id: UUID,
    connection_id: UUID,
    body: ProbeRequest,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProbeRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    evidence = await ProviderConnectionService(session).probe(
        workspace_id=workspace_id,
        connection_id=connection_id,
        actor=user,
        capability=body.capability,
        model_binding_id=body.model_binding_id,
        reference_artifact_id=body.reference_artifact_id,
        remote_task_id=body.remote_task_id,
        remote_query_kind=body.remote_query_kind,
    )
    await session.commit()
    return _probe_read(evidence)


@router.get(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/probes",
    response_model=list[ProbeRead],
)
async def list_probes(
    workspace_id: UUID,
    connection_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> list[ProbeRead]:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    evidence = await ProviderConnectionService(session).list_capability_evidence(
        workspace_id=workspace_id,
        connection_id=connection_id,
    )
    return [_probe_read(item) for item in evidence]


@router.post(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/model-bindings",
    response_model=ModelBindingRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_model_binding(
    workspace_id: UUID,
    connection_id: UUID,
    body: ModelBindingCreate,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ModelBindingRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    binding = await ProviderConnectionService(session).create_model_binding(
        workspace_id=workspace_id,
        connection_id=connection_id,
        actor=user,
        media_type=body.media_type,
        model_id=body.model_id,
        purpose=body.purpose,
        capability_contract_id=body.capability_contract_id,
        enabled=body.enabled,
    )
    await session.commit()
    return _model_read(binding)


@router.get(
    "/workspaces/{workspace_id}/provider-connections/{connection_id}/model-bindings",
    response_model=list[ModelBindingRead],
)
async def list_model_bindings(
    workspace_id: UUID,
    connection_id: UUID,
    workspace: SelectedWorkspace,
    session: SessionDep,
) -> list[ModelBindingRead]:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    service = ProviderConnectionService(session)
    bindings = await service.list_model_bindings(
        workspace_id=workspace_id, connection_id=connection_id
    )
    revision_id, verified_ids = await service.generation_verified_bindings(
        workspace_id=workspace_id,
        connection_id=connection_id,
        evidence_reader=ProviderGenerationFacts(session),
    )
    return [
        _model_read(
            binding,
            generation_evidence=GenerationEvidenceRead(
                connection_revision_id=revision_id, verified=binding.id in verified_ids
            )
            if revision_id is not None
            else None,
        )
        for binding in bindings
    ]


@router.post(
    (
        "/workspaces/{workspace_id}/provider-connections/{connection_id}"
        "/model-bindings/{model_binding_id}/quality-evidence"
    ),
    response_model=QualityEvidenceRead,
    status_code=status.HTTP_201_CREATED,
)
async def record_quality_evidence(
    workspace_id: UUID,
    connection_id: UUID,
    model_binding_id: UUID,
    body: QualityEvidenceWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> QualityEvidenceRead:
    if workspace.id != workspace_id:
        raise NotFoundError("workspace not found")
    evidence = await ProviderConnectionService(session).record_quality_evidence(
        workspace_id=workspace_id,
        connection_id=connection_id,
        model_binding_id=model_binding_id,
        node_run_id=body.node_run_id,
        artifact_id=body.artifact_id,
        actor=user,
    )
    await session.commit()
    return _quality_read(evidence)


@router.get(
    "/projects/{project_id}/provider-bindings",
    response_model=list[ProjectBindingDetailRead],
    dependencies=[Depends(require_selected_workspace)],
)
async def list_project_bindings(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[ProjectBindingDetailRead]:
    """Historical project bindings retained for configuration review."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        (
            await session.execute(
                select(ProjectProviderBinding)
                .where(
                    ProjectProviderBinding.project_id == project.id,
                    ProjectProviderBinding.workspace_id == project.workspace_id,
                )
                .order_by(ProjectProviderBinding.purpose)
            )
        )
        .scalars()
        .all()
    )
    details: list[ProjectBindingDetailRead] = []
    for row in rows:
        model = await session.get(ProviderModelBinding, row.model_binding_id)
        if model is None or model.workspace_id != project.workspace_id:
            continue
        entry = (
            await session.get(ModelCatalogEntry, model.catalog_entry_id)
            if model.catalog_entry_id is not None
            else None
        )
        connection = await session.get(ProviderConnection, model.connection_id)
        if connection is not None and connection.workspace_id != project.workspace_id:
            continue
        details.append(
            ProjectBindingDetailRead(
                id=row.id,
                project_id=row.project_id,
                purpose=row.purpose,
                model_binding_id=row.model_binding_id,
                selection_strategy=row.selection_strategy,
                model_id=model.model_id,
                display_name=entry.display_name if entry is not None else model.model_id,
                provider_type=connection.provider_type if connection is not None else None,
                model_binding_enabled=model.enabled,
            )
        )
    return details


# ----- trusted egress destinations (workspace management) -------------------


def _destination_read(row: ProviderDestinationRevision) -> DestinationRead:
    return DestinationRead(
        id=row.id,
        binding_ref=row.binding_ref,
        revision=row.revision,
        configuration_hash=row.configuration_hash,
        processing_location=row.processing_location,
        route_manifest=dict(row.route_manifest or {}),
        purposes=[str(value) for value in row.purposes],
        declaration_hash=row.declaration_hash,
        location_evidence=dict(row.location_evidence or {}),
        created_at=row.created_at,
    )


@router.get(
    "/workspaces/{workspace_id}/provider-destinations",
    response_model=list[DestinationRead],
)
async def list_provider_destinations(
    workspace_id: UUID,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    binding_ref: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[DestinationRead]:
    service = DestinationService(session, actor=user, workspace=workspace)
    rows = await service.list_destinations(
        binding_ref=binding_ref, limit=limit, offset=offset,
    )
    return [_destination_read(row) for row in rows]


@router.post(
    "/workspaces/{workspace_id}/provider-destinations",
    response_model=DestinationRead,
    status_code=status.HTTP_201_CREATED,
)
async def declare_provider_destination(
    workspace_id: UUID,
    body: DestinationWrite,
    workspace: SelectedWorkspace,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DestinationRead:
    service = DestinationService(session, actor=user, workspace=workspace)
    row = await service.declare(
        binding_ref=body.binding_ref,
        expected_revision=body.expected_revision,
        expected_configuration_hash=body.expected_configuration_hash,
        processing_location=body.processing_location,
        purposes=body.purposes,
        additional_result_origins=body.additional_result_origins,
    )
    await session.commit()
    return _destination_read(row)


async def _provider_reference_response(
    token: str, request: Request, session: SessionDep
) -> Response:
    reference = await resolve_public_reference(session, token=token)
    data = await read_public_reference_bytes(reference)
    return Response(
        content=b"" if request.method == "HEAD" else data,
        media_type=reference.mime_type,
        headers={
            "Content-Length": str(len(data)),
            "Cache-Control": "private, no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "X-Content-SHA256": reference.content_hash,
        },
    )


@router.get(
    "/provider-references/{token}",
    operation_id="provider_reference_get",
)
async def provider_reference_get(
    token: str, request: Request, session: SessionDep
) -> Response:
    return await _provider_reference_response(token, request, session)


@router.head(
    "/provider-references/{token}",
    operation_id="provider_reference_head",
)
async def provider_reference_head(
    token: str, request: Request, session: SessionDep
) -> Response:
    return await _provider_reference_response(token, request, session)
