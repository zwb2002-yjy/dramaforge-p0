"""Workspace Provider Connection, capability Probe, and binding API."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select

from app.access.egress_models import ProviderDestinationRevision
from app.access.projects import ProjectService
from app.api.deps import (
    CsrfDep,
    CurrentUser,
    SelectedWorkspace,
    SessionDep,
    require_selected_workspace,
)
from app.providers.capability_summary import ModelCapabilitySummary, summarize_model_capability
from app.providers.catalog_loader import ModelCatalogLoader
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.catalog_publication import (
    catalog_new_create_blocker,
    effective_publication_lifecycle,
)
from app.providers.catalog_service import ModelCatalogService
from app.providers.connection_service import ProviderConnectionService
from app.providers.destinations import DestinationService
from app.providers.knowledge_projection import (
    ModelKnowledgeRead,
    knowledge_for_model,
    project_model_knowledge,
)
from app.providers.litellm_gateway.management import (
    GatewayConfigurationRead,
    GatewayKeyWrite,
    GatewayModelWrite,
    GatewayReference,
)
from app.providers.litellm_gateway.management_service import GatewayModelService
from app.providers.manifest import ModelCapabilityManifest, read_catalog_manifest
from app.providers.models import (
    ProjectProviderBinding,
    ProviderCapabilityEvidence,
    ProviderConnection,
    ProviderModelBinding,
    ProviderQualityEvidence,
)
from app.providers.registry import list_plugins
from app.shared.errors import NotFoundError, ValidationAppError

router = APIRouter(tags=["provider-connections"])


class ProviderPluginModelRead(BaseModel):
    catalog_entry_id: UUID
    capability_manifest_hash: str
    model_id: str
    display_name: str
    media_type: str
    model_revision: str
    lifecycle: str
    implementation_status: str
    catalog_source: str
    capabilities: list[str]
    option_schema: dict[str, object]
    capability_summary: ModelCapabilitySummary
    knowledge: ModelKnowledgeRead | None = None
    new_create_blocker: str | None = None


class ProviderPluginRead(BaseModel):
    provider_type: str
    protocol_profile: str
    display_name: str
    default_base_url: str
    # ``text`` plugins expose discovered chat models directly; ``media`` plugins
    # need a catalog contract match and a model binding before execution.
    kind: Literal["media", "text"]
    implemented: bool
    auth_modes: list[str] = Field(default_factory=lambda: ["bearer"])
    manual_model_ids: bool = False
    paid_capabilities: list[str]
    capabilities: list[str]
    model_list_path: str
    models: list[ProviderPluginModelRead]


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
    knowledge_catalog = ModelCatalogLoader().load()
    knowledge_cache: dict[tuple[str, str, str], ModelKnowledgeRead | None] = {}
    for entry in entries:
        manifest = read_catalog_manifest(entry.capability_manifest_json)
        key = (entry.provider_type, entry.protocol_profile, entry.model_id)
        if key not in knowledge_cache:
            knowledge_cache[key] = knowledge_for_model(*key, catalog=knowledge_catalog)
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
                implementation_status=manifest.implementation_status
                if isinstance(manifest, ModelCapabilityManifest)
                else "not_implemented",
                catalog_source=entry.catalog_source,
                capabilities=capabilities,
                option_schema=dict(entry.option_schema_json or {}),
                capability_summary=summarize_model_capability(manifest, new_create_blocker=blocker),
                new_create_blocker=blocker,
                knowledge=knowledge_cache[key]
                if isinstance(manifest, ModelCapabilityManifest)
                else project_model_knowledge(entry.capability_manifest_json),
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


class ConnectionCreate(BaseModel):
    provider_type: str = Field(default="agnes", min_length=1, max_length=40)
    display_name: str = Field(default="", max_length=120)
    protocol_profile: str = Field(default="agnes_cn_v1", min_length=1, max_length=80)
    base_url: str | None = Field(default=None, max_length=240)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    auth_mode: Literal["bearer", "none"] = "bearer"
    enabled: bool = True


class ConnectionPatch(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=240)
    enabled: bool | None = None


class CredentialWrite(BaseModel):
    api_key: SecretStr = Field(min_length=1, max_length=4096)


class ConnectionRead(BaseModel):
    id: UUID
    workspace_id: UUID
    provider_type: str
    display_name: str
    base_url: str
    protocol_profile: str
    auth_mode: Literal["bearer", "none"] = "bearer"
    enabled: bool
    credential_configured: bool
    credential_key_version: str | None
    verification_status: str
    verified_at: datetime | None
    connection_revision_id: UUID
    gateway_ref: GatewayReference | None = None


class ProbeRequest(BaseModel):
    capability: Literal[
        "auth_models",
        "image_t2i",
        "image_i2i",
        "video_i2v",
        "video_poll_download",
    ]
    model_binding_id: UUID | None = None
    reference_artifact_id: UUID | None = None
    remote_task_id: str | None = None
    remote_query_kind: Literal["video_id", "task_id"] | None = None


class ProbeRead(BaseModel):
    probe_id: UUID
    capability: str
    status: str
    evidence_level: str
    http_status: int | None
    provider_request_id: str | None
    reference_artifact_id: UUID | None
    model_binding_id: UUID | None
    remote_query_kind: str | None
    request_fingerprint: str
    tested_at: datetime
    error_code: str | None
    discovered_model_ids: list[str]
    connection_revision_id: UUID | None


class ModelBindingCreate(BaseModel):
    media_type: Literal["image", "video", "voice"]
    model_id: str = Field(min_length=1, max_length=160)
    purpose: Literal["keyframe", "video", "voice"]
    capability_contract_id: UUID | None = None
    enabled: bool = True


class GenerationEvidenceRead(BaseModel):
    connection_revision_id: UUID
    verified: bool


class ModelBindingRead(BaseModel):
    id: UUID
    connection_id: UUID
    media_type: str
    model_id: str
    purpose: str
    enabled: bool
    documented: bool
    contract_tested: bool
    account_verified: bool
    quality_gated: bool
    catalog_entry_id: UUID | None
    capability_manifest_hash: str | None
    remote_resource_kind: str | None
    remote_resource_id: str | None
    invoke_model_value: str | None
    generation_evidence: GenerationEvidenceRead | None = None


class ProjectBindingWrite(BaseModel):
    model_binding_id: UUID
    selection_strategy: Literal["explicit_binding"] = "explicit_binding"


class ProjectBindingRead(BaseModel):
    id: UUID
    project_id: UUID
    purpose: str
    model_binding_id: UUID
    selection_strategy: str


class ProjectBindingDetailRead(ProjectBindingRead):
    """Project binding plus the model identity it currently points at.

    The settings surface has to answer "which model serves this purpose?"; without
    the read model the page could only print a raw binding id, and a refresh lost
    the answer entirely (decision 2026-09-19: add a read-only project binding API).
    """

    model_id: str | None = None
    display_name: str | None = None
    provider_type: str | None = None
    model_binding_enabled: bool | None = None


class QualityEvidenceWrite(BaseModel):
    node_run_id: UUID
    artifact_id: UUID


class QualityEvidenceRead(BaseModel):
    id: UUID
    model_binding_id: UUID
    node_run_id: UUID
    artifact_id: UUID
    evidence_kind: str
    policy_id: str
    score: Decimal | None
    approved_by: UUID
    created_at: datetime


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
        workspace_id=workspace_id, connection_id=connection_id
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
    """Read-only view of the project's Provider bindings (one row per purpose)."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        (
            await session.execute(
                select(ProjectProviderBinding)
                .where(ProjectProviderBinding.project_id == project.id)
                .order_by(ProjectProviderBinding.purpose)
            )
        )
        .scalars()
        .all()
    )
    details: list[ProjectBindingDetailRead] = []
    for row in rows:
        model = await session.get(ProviderModelBinding, row.model_binding_id)
        entry = (
            await session.get(ModelCatalogEntry, model.catalog_entry_id)
            if model is not None and model.catalog_entry_id is not None
            else None
        )
        connection = (
            await session.get(ProviderConnection, model.connection_id)
            if model is not None
            else None
        )
        details.append(
            ProjectBindingDetailRead(
                id=row.id,
                project_id=row.project_id,
                purpose=row.purpose,
                model_binding_id=row.model_binding_id,
                selection_strategy=row.selection_strategy,
                model_id=model.model_id if model is not None else None,
                display_name=(
                    entry.display_name
                    if entry is not None
                    else (model.model_id if model is not None else None)
                ),
                provider_type=connection.provider_type if connection is not None else None,
                model_binding_enabled=model.enabled if model is not None else None,
            )
        )
    return details


@router.put(
    "/projects/{project_id}/provider-bindings/{purpose}",
    response_model=ProjectBindingRead,
    dependencies=[Depends(require_selected_workspace)],
)
async def put_project_binding(
    project_id: UUID,
    purpose: str,
    body: ProjectBindingWrite,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ProjectBindingRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    binding = await ProviderConnectionService(session).bind_project(
        project=project,
        purpose=purpose,
        model_binding_id=body.model_binding_id,
        actor=user,
        selection_strategy=body.selection_strategy,
    )
    await session.commit()
    return ProjectBindingRead(
        id=binding.id,
        project_id=binding.project_id,
        purpose=binding.purpose,
        model_binding_id=binding.model_binding_id,
        selection_strategy=binding.selection_strategy,
    )


# ----- trusted egress destinations (workspace management) -------------------
class DestinationRead(BaseModel):
    id: UUID
    binding_ref: str
    revision: int
    configuration_hash: str
    processing_location: str
    route_manifest: dict[str, object]
    purposes: list[str]
    declaration_hash: str
    location_evidence: dict[str, object]
    created_at: datetime


class DestinationWrite(BaseModel):
    binding_ref: str = Field(min_length=1, max_length=200)
    expected_revision: int = Field(ge=0)
    expected_configuration_hash: str = Field(min_length=64, max_length=64)
    processing_location: Literal["local", "external", "unknown"]
    purposes: list[str] = Field(min_length=1, max_length=100)
    additional_result_origins: list[str] = Field(default_factory=list, max_length=8)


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
