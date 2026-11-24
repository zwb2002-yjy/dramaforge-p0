"""Reviewed concrete model resolution for Professional execution.

The resolver is the only business-level authority that turns a requested/profile
model into one credentialed ProviderModelBinding.  It returns a typed plan-time
result only; compilers and runtimes consume the frozen result and never choose a
replacement model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.providers.capabilities import Capability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.model_profiles.service import ProductionModelProfileService
from app.providers.models import ProviderConnection, ProviderModelBinding

ResolutionSource = Literal[
    "request_override",
    "project_profile",
    "workspace_profile",
    "legacy_project_binding",
    # Read historical frozen resolutions without changing their identity.
    "system_default",
]
ResolutionStatus = Literal["RESOLVED", "UNAVAILABLE"]


class ExecutionModelResolution(BaseModel):
    """Frozen, secret-free concrete model identity for one execution."""

    requested_model_id: str | None = None
    resolved_model_id: str | None = None
    source: ResolutionSource
    status: ResolutionStatus
    reason: str | None = None

    provider_model_binding_id: UUID | None = None
    provider_connection_id: UUID | None = None
    provider_connection_revision_id: UUID | None = None
    credential_revision_id: UUID | None = None
    catalog_entry_id: UUID | None = None
    model_revision: str | None = None
    manifest_hash: str | None = None
    invoke_model_value: str | None = None

    capability: Capability
    mode_id: str | None = None
    native_options: dict[str, object] = Field(default_factory=dict)


@dataclass(frozen=True)
class _ConcreteBinding:
    binding: ProviderModelBinding
    connection: ProviderConnection
    catalog_entry: ModelCatalogEntry | None


class ExecutionModelResolver:
    """Resolve a Professional execution to one concrete ProviderModelBinding.

    New media execution uses the explicit request or the project's concrete
    media default. An unavailable selection is terminal.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def resolve(
        self,
        *,
        project: Project,
        capability: Capability,
        purpose: str,
        mode_id: str | None,
        requested_binding_id: UUID | None = None,
    ) -> ExecutionModelResolution:
        profiles = ProductionModelProfileService(self._session)
        profile = await profiles.get_project_profile(project_id=project.id)
        if await profiles.project_configuration_needs_review(project, profile):
            return ExecutionModelResolution(
                source="project_profile",
                status="UNAVAILABLE",
                reason="MODEL_MEDIA_REVIEW_REQUIRED",
                capability=capability,
                mode_id=mode_id,
            )
        if requested_binding_id is not None:
            concrete = await self._binding_by_id(
                workspace_id=project.workspace_id,
                binding_id=requested_binding_id,
                purpose=purpose,
            )
            return self._resolution_for(
                concrete=concrete,
                requested_model_id=self._model_identity(concrete),
                source="request_override",
                capability=capability,
                mode_id=mode_id,
                native_options={},
            )

        binding_id = None
        if profile is not None:
            if purpose == "keyframe":
                binding_id = profile.image_model_binding_id
            elif purpose == "video":
                binding_id = profile.video_model_binding_id
        concrete = (
            await self._binding_by_id(
                workspace_id=project.workspace_id, binding_id=binding_id, purpose=purpose
            )
            if binding_id
            else None
        )
        return self._resolution_for(
            concrete=concrete,
            requested_model_id=self._model_identity(concrete),
            source="project_profile",
            capability=capability,
            mode_id=mode_id,
            native_options={},
            missing_reason="MODEL_BINDING_MISSING"
            if binding_id is None
            else "MODEL_BINDING_UNAVAILABLE",
        )

    async def _binding_by_id(
        self, *, workspace_id: UUID, binding_id: UUID, purpose: str
    ) -> _ConcreteBinding | None:
        result = await self._session.execute(
            select(ProviderModelBinding, ProviderConnection, ModelCatalogEntry)
            .join(ProviderConnection, ProviderConnection.id == ProviderModelBinding.connection_id)
            .outerjoin(
                ModelCatalogEntry,
                ModelCatalogEntry.id == ProviderModelBinding.catalog_entry_id,
            )
            .where(
                ProviderModelBinding.workspace_id == workspace_id,
                ProviderModelBinding.id == binding_id,
                ProviderModelBinding.purpose == purpose,
                ProviderModelBinding.enabled.is_(True),
                ProviderConnection.workspace_id == workspace_id,
                ProviderConnection.enabled.is_(True),
            )
        )
        row = result.one_or_none()
        if row is None:
            return None
        binding, connection, catalog_entry = row
        return _ConcreteBinding(
            binding=binding,
            connection=connection,
            catalog_entry=catalog_entry,
        )

    def _resolution_for(
        self,
        *,
        concrete: _ConcreteBinding | None,
        requested_model_id: str | None,
        source: ResolutionSource,
        capability: Capability,
        mode_id: str | None,
        native_options: dict[str, object],
        missing_reason: str = "MODEL_BINDING_UNAVAILABLE",
    ) -> ExecutionModelResolution:
        if concrete is None:
            return ExecutionModelResolution(
                requested_model_id=requested_model_id,
                source=source,
                status="UNAVAILABLE",
                reason=missing_reason,
                capability=capability,
                mode_id=mode_id,
                native_options=native_options,
            )
        entry = concrete.catalog_entry
        if entry is None:
            return ExecutionModelResolution(
                requested_model_id=requested_model_id,
                source=source,
                status="UNAVAILABLE",
                reason="MODEL_CATALOG_ENTRY_UNAVAILABLE",
                provider_model_binding_id=concrete.binding.id,
                provider_connection_id=concrete.connection.id,
                capability=capability,
                mode_id=mode_id,
                native_options=native_options,
            )
        from app.providers.catalog_publication import catalog_new_create_blocker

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
        if blocker:
            return ExecutionModelResolution(
                requested_model_id=requested_model_id,
                source=source,
                status="UNAVAILABLE",
                reason=blocker,
                provider_model_binding_id=concrete.binding.id,
                invoke_model_value=concrete.binding.invoke_model_value,
                provider_connection_id=concrete.connection.id,
                catalog_entry_id=entry.id,
                model_revision=entry.model_revision,
                manifest_hash=entry.contract_manifest_hash,
                capability=capability,
                mode_id=mode_id,
                native_options=native_options,
            )
        return ExecutionModelResolution(
            requested_model_id=requested_model_id,
            resolved_model_id=self._model_identity(concrete),
            source=source,
            status="RESOLVED",
            provider_model_binding_id=concrete.binding.id,
            provider_connection_id=concrete.connection.id,
            catalog_entry_id=entry.id,
            model_revision=entry.model_revision,
            manifest_hash=entry.contract_manifest_hash,
            invoke_model_value=concrete.binding.invoke_model_value,
            capability=capability,
            mode_id=mode_id,
            native_options=native_options,
        )

    @staticmethod
    def _model_identity(concrete: _ConcreteBinding | None) -> str | None:
        if concrete is None:
            return None
        return f"{concrete.connection.provider_type}/{concrete.binding.model_id}"
