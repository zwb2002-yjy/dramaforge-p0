"""ModelBindingResolver (spec §15–§16, §62–§65, §134 rules 5–7).

Resolution priority is fixed: request override → project profile → workspace
default → system default → error. The resolver only *reads configuration and
validates against the registry* — it never calls a Provider, never generates,
never polls (spec §63). A profile binding that exists for the slot but whose
model cannot serve the requested capability fails fast with
``PROFILE_MODEL_CAPABILITY_MISMATCH`` instead of silently falling to the next
source (spec §44, §122 — no silent model switch).
"""

from __future__ import annotations

from copy import deepcopy
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_models import ProviderDestinationRevision
from app.providers.capabilities import Capability
from app.providers.litellm_gateway.management import GatewayReference
from app.providers.model_profiles.errors import (
    profile_capability_mismatch,
    profile_no_available_model,
)
from app.providers.model_profiles.models import (
    ModelSlotBinding,
    ResolvedModelBinding,
)
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.service import parse_planning_bindings
from app.providers.model_profiles.slots import ModelSlot
from app.providers.models import ProviderConnection
from app.providers.registry import ModelRegistry, RegisteredModel
from app.providers.selector import DefaultModelSelector
from app.providers.text_model import CapabilityTextModel
from app.shared.errors import ValidationAppError
from app.shared.text_binding import TextBindingFacts

_TEXT_BINDING_METADATA = (
    "backend",
    "connection_revision_id",
    "credential_revision_id",
    "gateway_reference",
    "text_capabilities",
    "text_context_budget",
)


class ModelBindingResolver:
    """Resolves a (slot, capability) to the effective model for a project."""

    def __init__(
        self,
        session: AsyncSession,
        registry: ModelRegistry | None = None,
    ) -> None:
        self._session = session
        self._workspace_dynamic = registry is None
        self._loaded_workspace_id: UUID | None = None
        if registry is None:
            from app.providers.model_profiles.service import default_model_registry

            self._registry = default_model_registry()
        else:
            self._registry = registry
        self._selector = DefaultModelSelector()

    async def _ensure_workspace_registry(self, workspace_id: UUID) -> None:
        if not self._workspace_dynamic or self._loaded_workspace_id == workspace_id:
            return
        from app.providers.litellm_gateway.workspace_registry import workspace_model_registry
        from app.providers.model_profiles.service import default_model_registry

        self._registry = await workspace_model_registry(
            self._session,
            workspace_id=workspace_id,
            base_registry=default_model_registry(),
        )
        self._loaded_workspace_id = workspace_id

    async def resolve(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        slot: ModelSlot,
        capability: Capability,
        requested_model_id: str | None = None,
    ) -> ResolvedModelBinding:
        """Return the effective binding. Raises a stable model-profile error when
        the requested model is unknown, a bound model cannot serve the
        capability, or no model is available anywhere."""
        await self._ensure_workspace_registry(workspace_id)
        # 1. Request explicit override (spec §15 top priority).
        if requested_model_id is not None:
            model = self._require_model(requested_model_id)
            if capability not in model.manifest.capability_specs:
                # Same error the CapabilityRouter would raise at dispatch time.
                from app.providers.errors import UnsupportedCapabilityError

                raise UnsupportedCapabilityError(capability)
            return ResolvedModelBinding(
                slot=slot,
                capability=capability,
                model_id=model.manifest.id,
                source="request_override",
                native_options={},
            )

        # 2. Project profile → 3. workspace default (same validation path).
        profile = await self._project_or_workspace_profile(
            workspace_id=workspace_id, project_id=project_id
        )
        if profile is not None:
            binding = self._profile_binding_for(profile, slot)
            if binding is not None:
                return self._resolve_profile_binding(
                    binding,
                    slot=slot,
                    capability=capability,
                    profile=profile,
                )

        # 4. System default: first registered model satisfying the capability.
        return self._resolve_system_default(slot=slot, capability=capability)

    async def resolve_with_registry(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        slot: ModelSlot,
        capability: Capability,
        requested_model_id: str | None = None,
    ) -> tuple[ResolvedModelBinding, ModelRegistry]:
        """Resolve a binding and return the registry that supplied it.

        Workspace-backed registries are loaded inside this module so callers do
        not need to cross the provider-gateway architecture boundary directly.
        """
        resolved = await self.resolve(
            workspace_id=workspace_id,
            project_id=project_id,
            slot=slot,
            capability=capability,
            requested_model_id=requested_model_id,
        )
        return resolved, self._registry

    async def resolve_text(
        self, *, workspace_id: UUID, project_id: UUID, slot: str,
    ) -> tuple[TextBindingFacts, CapabilityTextModel]:
        """Resolve once and return the exact selected text port plus its evidence."""
        resolved = await self.resolve(
            workspace_id=workspace_id, project_id=project_id,
            slot=ModelSlot(slot), capability=Capability.TEXT_GENERATE,
        )
        selected = self._registry.get(resolved.model_id)
        metadata = selected.manifest.metadata
        facts = TextBindingFacts(
            model_id=resolved.model_id,
            source=resolved.source,
            profile_id=resolved.profile_id,
            profile_version=resolved.profile_version,
            native_options=deepcopy(resolved.native_options),
            manifest_version=selected.manifest.manifest_version,
            provider_id=selected.adapter.provider_id if selected.adapter is not None else None,
            metadata={key: deepcopy(metadata[key]) for key in _TEXT_BINDING_METADATA
                      if key in metadata},
        )
        return facts, CapabilityTextModel(self._registry, model_id=facts.model_id)

    async def _project_or_workspace_profile(
        self, *, workspace_id: UUID, project_id: UUID | None
    ) -> ProductionModelProfile | None:
        """Project profile, else workspace default. None when neither exists."""
        from typing import cast

        from sqlalchemy import select

        if project_id is not None:
            profile = cast(
                "ProductionModelProfile | None",
                await self._session.scalar(
                    select(ProductionModelProfile).where(
                        ProductionModelProfile.project_id == project_id
                    )
                ),
            )
            if profile is not None:
                return profile
        return cast(
            "ProductionModelProfile | None",
            await self._session.scalar(
                select(ProductionModelProfile).where(
                    ProductionModelProfile.workspace_id == workspace_id,
                    ProductionModelProfile.project_id.is_(None),
                    ProductionModelProfile.is_default.is_(True),
                )
            ),
        )

    @staticmethod
    def _profile_binding_for(
        profile: ProductionModelProfile, slot: ModelSlot
    ) -> ModelSlotBinding | None:
        binding = parse_planning_bindings(profile.bindings).get(slot)
        if binding is None:
            return None
        return binding

    def _resolve_profile_binding(
        self,
        binding: ModelSlotBinding,
        *,
        slot: ModelSlot,
        capability: Capability,
        profile: ProductionModelProfile,
    ) -> ResolvedModelBinding:
        if not binding.enabled:
            raise ValidationAppError(
                "Model profile slot is disabled",
                details={"code": "MODEL_PROFILE_BINDING_DISABLED", "slot": str(slot)},
            )
        model = self._require_model(binding.model_id)
        self._require_capability(
            model,
            binding.model_id,
            slot,
            capability,
            fail_on_mismatch=True,
        )
        return ResolvedModelBinding(
            slot=slot,
            capability=capability,
            model_id=model.manifest.id,
            source="project_profile" if profile.project_id is not None else "workspace_profile",
            profile_id=profile.id,
            profile_version=profile.version,
            native_options=binding.native_options,
        )

    def _resolve_system_default(
        self, *, slot: ModelSlot, capability: Capability
    ) -> ResolvedModelBinding:
        try:
            model = self._selector.select(
                capability=capability,
                requested_model=None,
                registry=self._registry,
            )
        except Exception as exc:  # noqa: BLE001 - no model -> stable error
            raise profile_no_available_model(str(capability)) from exc
        return ResolvedModelBinding(
            slot=slot,
            capability=capability,
            model_id=model.manifest.id,
            source="system_default",
            native_options={},
        )

    def _require_model(self, model_id: str) -> RegisteredModel:
        from app.providers.model_profiles.errors import profile_model_not_found

        model = self._registry.get_or_none(model_id)
        if model is None:
            raise profile_model_not_found(model_id)
        return model

    def _require_capability(
        self,
        model: RegisteredModel,
        model_id: str,
        slot: ModelSlot,
        capability: Capability,
        *,
        fail_on_mismatch: bool = False,
    ) -> None:
        if capability in model.manifest.capability_specs:
            return
        if fail_on_mismatch:
            raise profile_capability_mismatch(str(slot), model_id, capability=str(capability))


async def lock_text_profile(session: AsyncSession, *, workspace_id: UUID, profile_id: UUID) -> None:
    """Keep the accepted profile stable through admission and the submission marker."""
    profile = await session.scalar(
        select(ProductionModelProfile)
        .where(
            ProductionModelProfile.id == profile_id,
            ProductionModelProfile.workspace_id == workspace_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if profile is None:
        raise ValidationAppError(
            "所选文本模型配置已改变", details={"code": "DIRECTOR_AGENT_MODEL_STALE"}
        )


async def resolve_text_destination(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    resolution: dict[str, object],
) -> ProviderDestinationRevision | None:
    """Resolve the declared upstream of this frozen managed deployment."""
    target = None
    frozen = resolution.get("gateway_reference")
    model_id = resolution.get("model_id")
    if isinstance(frozen, dict) and frozen and isinstance(model_id, str):
        try:
            connection_id = UUID(str(frozen.get("connection_id")))
        except ValueError as exc:
            raise ValidationAppError("Invalid frozen text connection") from exc
        connection = await session.scalar(
            select(ProviderConnection).where(
                ProviderConnection.id == connection_id,
                ProviderConnection.workspace_id == workspace_id,
                ProviderConnection.provider_type == "litellm",
                ProviderConnection.protocol_profile == "openai_chat_v1",
                ProviderConnection.verification_status == "gateway_registered",
            ).with_for_update(read=True).execution_options(populate_existing=True)
        )
        if not connection or not connection.gateway_ref or not connection.enabled:
            raise ValidationAppError(
                "Text connection unavailable", details={"code": "DIRECTOR_AGENT_MODEL_STALE"}
            )
        reference = GatewayReference.model_validate(connection.gateway_ref)
        if (reference.state != "ready" or reference.execution_reference() != frozen
                or reference.workspace_id != workspace_id
                or model_id != f"litellm/{connection_id}/{reference.alias}"):
            raise ValidationAppError(
                "Text destination changed", details={"code": "DIRECTOR_AGENT_MODEL_STALE"}
            )
        target = await session.scalar(
            select(ProviderDestinationRevision).where(
                ProviderDestinationRevision.workspace_id == workspace_id,
                ProviderDestinationRevision.binding_ref == model_id,
            ).order_by(ProviderDestinationRevision.revision.desc()).limit(1)
        )
        if target and (target.route_manifest.get("gateway_reference") != frozen):
            raise ValidationAppError(
                "Text destination changed", details={"code": "DESTINATION_CONFIGURATION_CHANGED"}
            )
    return target
