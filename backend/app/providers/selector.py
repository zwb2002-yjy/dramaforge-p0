"""Resolve an explicit model or one unambiguous registered choice.

Project/workspace defaults are resolved by the DB-bound service layer. Multiple
eligible registrations require an explicit choice; registration order never
selects a model. Text lookup uses a single managed reference when available,
otherwise the explicitly configured deployment name. Execution admission still
checks the resolved identity; this selector does not grant fallback or create
permission.
"""

from __future__ import annotations

from app.providers.capabilities import Capability
from app.providers.errors import UnsupportedCapabilityError
from app.providers.registry import ModelRegistry, RegisteredModel, UnknownModelError


class DefaultModelSelector:
    def select(
        self,
        *,
        capability: Capability,
        requested_model: str | None,
        registry: ModelRegistry,
    ) -> RegisteredModel:
        if requested_model is not None:
            model = registry.get_or_none(requested_model)
            if model is None:
                raise UnknownModelError(requested_model)
            if capability not in model.manifest.capability_specs:
                raise UnsupportedCapabilityError(capability)
            return model
        candidates = registry.find_by_capability(capability)
        if not candidates:
            raise UnsupportedCapabilityError(capability)
        if capability == Capability.TEXT_GENERATE:
            managed = [m for m in candidates if m.manifest.metadata.get("gateway_reference")]
            if managed:
                if len(managed) != 1:
                    raise UnknownModelError("explicit text model selection is required")
                return managed[0]
            from app.config import get_settings

            configured = f"litellm/{get_settings().litellm_text_gateway_model}"
            model = registry.get_or_none(configured)
            if model is None:
                raise UnknownModelError(configured)
            return model
        if len(candidates) != 1:
            raise UnknownModelError("explicit model selection is required")
        return candidates[0]
