"""Workspace-scoped text model capability plugins from persisted discovery."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.providers.capabilities import Capability
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.catalog_publication import catalog_new_create_blocker
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.management import GatewayReference
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.manifest import ModelCapabilityManifest, to_v3_model_manifest
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.providers.registry import ModelRegistry
from app.providers.workspace_credentials import (
    WorkspaceCredentialConfigurationError,
    runtime_text_gateway_settings,
)


async def workspace_model_registry(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    base_registry: ModelRegistry,
) -> ModelRegistry:
    """Clone the installed registry and add current discovered text models.

    Each dynamic adapter is bound to this workspace's encrypted connection
    revision. Nothing is added to the process-global registry.
    """
    registry = ModelRegistry()
    for installed in base_registry.list_models():
        if Capability.TEXT_GENERATE in installed.manifest.capability_specs:
            continue  # Legacy/static text identities remain historical, never new production.
        registry.register(installed.manifest, installed.adapter)
    connections = list(
        (
            await session.scalars(
                select(ProviderConnection).where(
                    ProviderConnection.workspace_id == workspace_id,
                    ProviderConnection.provider_type == "litellm",
                    ProviderConnection.protocol_profile == "openai_chat_v1",
                    ProviderConnection.enabled.is_(True),
                    ProviderConnection.verification_status == "gateway_registered",
                    ProviderConnection.gateway_ref.is_not(None),
                )
            )
        ).all()
    )
    for connection in connections:
        revision = await session.scalar(
            select(ProviderConnectionRevision)
            .where(ProviderConnectionRevision.connection_id == connection.id)
            .order_by(ProviderConnectionRevision.revision_no.desc())
            .limit(1)
        )
        reference = GatewayReference.model_validate(connection.gateway_ref)
        if (
            revision is None
            or reference.state != "ready"
            or revision.gateway_ref != connection.gateway_ref
        ):
            continue
        try:
            settings = await runtime_text_gateway_settings(session, connection=connection)
        except WorkspaceCredentialConfigurationError:
            settings = None  # Surface this model as unavailable without blocking media/browsing.
        for alias in (reference.alias,):
            logical = litellm_logical_manifest(alias)
            manifest = logical.model_copy(
                update={
                    "id": f"litellm/{connection.id}/{alias}",
                    # Several text connections may expose the same alias; the
                    # connection name keeps their choices distinguishable.
                    "display_name": f"{reference.remote_model_id} · {connection.display_name}",
                    "model_name": reference.remote_model_id,
                }
            )
            manifest.metadata.update(
                {
                    "connection_id": str(connection.id),
                    "connection_revision_id": str(revision.id),
                    "credential_revision_id": str(revision.credential_revision_id),
                    "gateway_reference": reference.execution_reference(),
                    "contract_profile": reference.contract_profile,
                    **({"text_context_budget": reference.context_budget.model_dump(mode="json")}
                       if "context_budget" in (connection.gateway_ref or {}) else {}),
                    "new_create_blocker": None if settings else "GATEWAY_DATA_PLANE_CHANGED",
                }
            )
            if reference.contract_profile in {"chat_tools_v1", "chat_tools_vision_v1"}:
                manifest.metadata["text_capabilities"] = {
                    "structured_json": True,
                    "tool_calling": True,
                    "tool_results": True,
                    "parallel_calls": reference.parallel_calls,
                }
            if reference.contract_profile == "chat_tools_vision_v1":
                manifest.metadata["text_capabilities"]["image_input"] = True
            if registry.get_or_none(manifest.id) is None:
                registry.register(
                    manifest,
                    LiteLLMModelAdapter(
                        manifest,
                        settings=settings,
                    )
                    if settings
                    else None,
                )
    bound_media = (
        await session.execute(
            select(ProviderModelBinding, ProviderConnection, ModelCatalogEntry)
            .join(ProviderConnection, ProviderConnection.id == ProviderModelBinding.connection_id)
            .join(ModelCatalogEntry, ModelCatalogEntry.id == ProviderModelBinding.catalog_entry_id)
            .where(
                ProviderModelBinding.workspace_id == workspace_id,
                ProviderConnection.workspace_id == workspace_id,
                ProviderModelBinding.enabled.is_(True),
                ProviderConnection.enabled.is_(True),
                ModelCatalogEntry.lifecycle == "active",
            )
        )
    ).all()
    for binding, connection, catalog in bound_media:
        if catalog.capability_manifest_json.get("schema_version", "1") != "1":
            continue  # Typed knowledge has no registered executable media adapter.
        if binding.capability_manifest_hash != catalog.contract_manifest_hash:
            continue
        if hash_manifest(catalog.capability_manifest_json) != catalog.contract_manifest_hash:
            continue
        manifest = to_v3_model_manifest(
            ModelCapabilityManifest.model_validate(catalog.capability_manifest_json),
            transport_profile_id=connection.protocol_profile,
        ).model_copy(
            update={
                "id": f"binding:{binding.id}",
                "display_name": f"{binding.model_id} · {connection.display_name}",
            }
        )
        manifest.metadata.update(
            {
                "binding_id": str(binding.id),
                "connection_id": str(connection.id),
                "account_verified": binding.account_verified,
                "new_create_blocker": catalog_new_create_blocker(
                    catalog.provider_type,
                    catalog.protocol_profile,
                    catalog.model_id,
                    catalog.model_revision,
                    catalog.contract_manifest_hash,
                    schema_version=catalog.capability_manifest_json.get("schema_version", "1"),
                    lifecycle=catalog.lifecycle,
                    catalog_source=catalog.catalog_source,
                ),
            }
        )
        registry.register(manifest)
    return registry
