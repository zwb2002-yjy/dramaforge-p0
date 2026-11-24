"""Production Model Profile service (spec §11, §30, §54–§57, §62).

Owns workspace text profiles, project text and media configuration, and
save-time validation. Execution consumes a separately frozen model selection.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from functools import lru_cache
from itertools import chain
from typing import Any, cast
from uuid import UUID

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.providers.capabilities import Capability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.catalog_publication import effective_publication_lifecycle
from app.providers.errors import ProviderError
from app.providers.manifest import CapabilitySpec, InputModeSpec, ParameterSpec
from app.providers.model_profiles.errors import (
    profile_not_found,
    profile_slot_unknown,
    profile_version_conflict,
)
from app.providers.model_profiles.models import (
    ModelProfileSnapshot,
    ModelSlotBinding,
    ResolvedModelBinding,
)
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.schemas import (
    BindingRead,
    MediaConfigurationConflict,
    MediaDefaultRead,
    ProfileRead,
    ProfileValidationIssue,
    ProjectMediaDefaults,
    ProjectProfileRead,
    ProjectProfileUpdate,
    VoiceDefaultRead,
)
from app.providers.model_profiles.slots import (
    MODEL_SLOT_DEFINITIONS,
    ModelSlot,
    slot_definition,
)
from app.providers.models import ProjectProviderBinding, ProviderConnection, ProviderModelBinding
from app.providers.registry import ModelRegistry, RegisteredModel
from app.providers.validator import validate_parameter
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

_MEDIA_PURPOSES = {"image": "keyframe", "video": "video", "voice": "voice"}
_HISTORICAL_MEDIA_SLOTS = "historical_media_slots"


@lru_cache(maxsize=1)
def default_model_registry() -> ModelRegistry:
    """Module-cached default V3 model registry (includes M7 text models)."""
    from app.providers.bootstrap import default_v3_registry

    return default_v3_registry()[0]


def parse_binding_json(raw: object) -> ModelSlotBinding:
    """Parse one stored binding dict (``{"model_id", "native_options", "enabled"}``)
    into the domain model. Unknown fields are rejected (strict)."""
    if not isinstance(raw, dict):
        raise ValidationAppError(
            "profile binding must be an object",
            details={"code": "MODEL_PROFILE_BINDING_INVALID"},
        )
    slot_value = raw.get("slot")
    if not isinstance(slot_value, str):
        raise ValidationAppError(
            "profile binding is missing slot",
            details={"code": "MODEL_PROFILE_BINDING_INVALID"},
        )
    try:
        slot = ModelSlot(slot_value)
    except ValueError as exc:
        raise profile_slot_unknown(slot_value) from exc
    try:
        return ModelSlotBinding(
            slot=slot,
            model_id=str(raw.get("model_id") or ""),
            native_options=dict(raw.get("native_options") or {}),
            enabled=bool(raw.get("enabled", True)),
        )
    except PydanticValidationError as exc:
        raise ValidationAppError(
            "profile binding is invalid",
            details={"code": "MODEL_PROFILE_BINDING_INVALID", "error": str(exc)[:300]},
        ) from exc


def parse_bindings(raw: object) -> dict[ModelSlot, ModelSlotBinding]:
    """Parse the stored ``bindings`` JSON map into domain bindings."""
    if not isinstance(raw, dict):
        return {}
    bindings: dict[ModelSlot, ModelSlotBinding] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            value = {**value, "slot": value.get("slot", key)}
        binding = parse_binding_json(value)
        bindings[binding.slot] = binding
    return bindings


def bindings_to_json(bindings: dict[ModelSlot, ModelSlotBinding]) -> dict[str, object]:
    """Serialize domain bindings for the DB JSON column (keys are slot ids)."""
    return {
        str(binding.slot): {
            "model_id": binding.model_id,
            "native_options": binding.native_options,
            "enabled": binding.enabled,
        }
        for binding in bindings.values()
    }


def parse_planning_bindings(raw: dict[str, object]) -> dict[ModelSlot, ModelSlotBinding]:
    return parse_bindings(
        {slot: value for slot, value in raw.items() if slot.startswith("planning.")}
    )


def _legacy_media_slots(profile: ProductionModelProfile) -> dict[str, object]:
    return {
        key: value
        for key, value in profile.bindings.items()
        if key.startswith(("visual.", "video."))
    }


class ProfileValidationReport:
    def __init__(self, issues: list[ProfileValidationIssue]) -> None:
        self.issues = issues

    @property
    def valid(self) -> bool:
        return not self.issues

    def raise_if_invalid(self) -> None:
        if not self.valid:
            first = self.issues[0]
            raise ValidationAppError(
                first.message,
                details={"code": first.code, "slot": first.slot, "model_id": first.model_id},
            )


class ProductionModelProfileService:
    """CRUD + validation + snapshot helpers for production model profiles."""

    def __init__(
        self,
        session: AsyncSession,
        registry: ModelRegistry | None = None,
    ) -> None:
        self._session = session
        self._workspace_dynamic = registry is None
        self._loaded_workspace_id: UUID | None = None
        if registry is None:
            self._registry = default_model_registry()
        else:
            self._registry = registry

    async def _ensure_workspace_registry(self, workspace_id: UUID) -> None:
        if not self._workspace_dynamic or self._loaded_workspace_id == workspace_id:
            return
        from app.providers.litellm_gateway.workspace_registry import workspace_model_registry

        self._registry = await workspace_model_registry(
            self._session,
            workspace_id=workspace_id,
            base_registry=default_model_registry(),
        )
        self._loaded_workspace_id = workspace_id

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    async def get(self, *, profile_id: UUID) -> ProductionModelProfile:
        profile = await self._session.get(ProductionModelProfile, profile_id)
        if profile is None:
            raise profile_not_found()
        return profile

    async def _get_for_update(self, *, profile_id: UUID) -> ProductionModelProfile:
        """Row-locked read for version-check-then-write (optimistic lock, spec
        §72–§73). Serializes concurrent updates so two writers with the same
        ``expected_version`` cannot both pass the check (PG FOR UPDATE; SQLite
        ignores the lock but the partial default index still fails closed)."""
        from typing import cast

        profile = cast(
            "ProductionModelProfile | None",
            await self._session.scalar(
                select(ProductionModelProfile)
                .where(ProductionModelProfile.id == profile_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ),
        )
        if profile is None:
            raise profile_not_found()
        return profile

    async def list_workspace_profiles(self, *, workspace_id: UUID) -> list[ProductionModelProfile]:
        rows = list(
            (
                await self._session.execute(
                    select(ProductionModelProfile)
                    .where(
                        ProductionModelProfile.workspace_id == workspace_id,
                        ProductionModelProfile.project_id.is_(None),
                    )
                    .order_by(ProductionModelProfile.is_default.desc())
                )
            )
            .scalars()
            .all()
        )
        return rows

    async def get_workspace_default(self, *, workspace_id: UUID) -> ProductionModelProfile | None:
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

    async def get_project_profile(self, *, project_id: UUID) -> ProductionModelProfile | None:
        return cast(
            "ProductionModelProfile | None",
            await self._session.scalar(
                select(ProductionModelProfile).where(
                    ProductionModelProfile.project_id == project_id,
                )
            ),
        )

    async def get_effective_for_project(self, *, project: Project) -> ProductionModelProfile | None:
        """Project profile, else the workspace default (spec §14/§54)."""
        profile = await self.get_project_profile(project_id=project.id)
        if profile is None:
            profile = await self.get_workspace_default(workspace_id=project.workspace_id)
        return profile

    async def project_configuration_needs_review(
        self, project: Project, profile: ProductionModelProfile | None
    ) -> bool:
        if profile is not None:
            return profile.media_config_version == 1 or bool(_legacy_media_slots(profile))
        return bool(await self._legacy_project_bindings(project))

    async def _legacy_project_bindings(self, project: Project) -> list[ProjectProviderBinding]:
        return list(
            await self._session.scalars(
                select(ProjectProviderBinding)
                .where(
                    ProjectProviderBinding.project_id == project.id,
                    ProjectProviderBinding.workspace_id == project.workspace_id,
                )
                .order_by(ProjectProviderBinding.purpose)
            )
        )

    async def _project_configuration_review(
        self, project: Project, profile: ProductionModelProfile | None
    ) -> tuple[str, list[MediaConfigurationConflict]] | None:
        slots = _legacy_media_slots(profile) if profile is not None else {}
        if profile is not None and profile.media_config_version != 1 and not slots:
            return None
        legacy_bindings = await self._legacy_project_bindings(project)
        if profile is None and not legacy_bindings:
            return None
        visible_ids = set(
            await self._session.scalars(
                select(ProviderModelBinding.id).where(
                    ProviderModelBinding.workspace_id == project.workspace_id,
                    ProviderModelBinding.id.in_([row.model_binding_id for row in legacy_bindings]),
                )
            )
        ) if legacy_bindings else set()
        conflicts = []
        if slots:
            await self._ensure_workspace_registry(project.workspace_id)
        for slot, raw in sorted(slots.items()):
            data = raw if isinstance(raw, dict) else {}
            model_id = data.get("model_id")
            options = data.get("native_options")
            conflicts.append(
                MediaConfigurationConflict(
                    purpose="image" if slot.startswith("visual.") else "video",
                    reason=slot,
                    model_id=model_id if isinstance(model_id, str) else None,
                    parameters=self._review_parameters(model_id, options),
                    has_saved_parameters=isinstance(options, dict) and bool(options),
                )
            )
        conflicts.extend(
            MediaConfigurationConflict(
                purpose="image" if row.purpose == "keyframe" else row.purpose,
                reason="legacy_project_binding",
                model_binding_id=(
                    row.model_binding_id if row.model_binding_id in visible_ids else None
                ),
            )
            for row in legacy_bindings
        )
        if profile is not None and profile.media_config_version == 2:
            for purpose in _MEDIA_PURPOSES:
                binding_id = getattr(profile, f"{purpose}_model_binding_id")
                if binding_id is not None:
                    conflicts.append(
                        MediaConfigurationConflict(
                            purpose=purpose,
                            reason="saved_project_default",
                            model_binding_id=binding_id,
                        )
                    )
        canonical = json.dumps(
            {
                "project_id": str(project.id),
                "version": profile.version if profile else 0,
                "conflicts": [conflict.model_dump(mode="json") for conflict in conflicts],
                "legacy_media_slots": slots,
                "legacy_bindings": [str(row.id) for row in legacy_bindings],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest(), conflicts

    def _review_parameters(
        self, model_id: object, raw: object
    ) -> dict[str, str | int | float | bool]:
        model = self._registry.get_or_none(model_id) if isinstance(model_id, str) else None
        if model is None or not isinstance(raw, dict):
            return {}
        parameters: dict[str, list[ParameterSpec]] = {}
        for spec in model.manifest.capability_specs.values():
            contracts: tuple[CapabilitySpec | InputModeSpec, ...] = (spec, *spec.modes.values())
            for contract in contracts:
                options = chain(contract.common_options.items(), contract.native_options.items())
                for name, parameter in options:
                    parameters.setdefault(name, []).append(parameter)
        values = {}
        for name, value in raw.items():
            definitions = parameters.get(name, [])
            if not definitions or any(parameter.sensitive for parameter in definitions):
                continue
            if not isinstance(value, (str, int, float, bool)):
                continue
            for parameter in definitions:
                # Only catalog enums can expose a prior string value to the review UI.
                if isinstance(value, str) and parameter.enum is None:
                    continue
                try:
                    validate_parameter(name, value, parameter)
                except ProviderError:
                    continue
                values[name] = value
                break
        return values

    async def _media_binding_projection(
        self, workspace_id: UUID, binding_id: UUID, *, media_type: str, purpose: str
    ) -> tuple[ProviderModelBinding | None, MediaDefaultRead]:
        binding = await self._session.get(ProviderModelBinding, binding_id, populate_existing=True)
        if binding is None or binding.workspace_id != workspace_id:
            return None, MediaDefaultRead(
                model_binding_id=binding_id,
                display_name="",
                connection_display_name="",
                status="unavailable",
                blockers=["MODEL_MEDIA_BINDING_SCOPE"],
            )
        connection = await self._session.get(
            ProviderConnection, binding.connection_id, populate_existing=True
        )
        if connection is not None and connection.workspace_id != workspace_id:
            connection = None
        catalog = (
            await self._session.get(ModelCatalogEntry, binding.catalog_entry_id)
            if binding.catalog_entry_id is not None
            else None
        )
        blockers = []
        if binding.media_type != media_type or binding.purpose != purpose:
            blockers.append("MODEL_MEDIA_BINDING_KIND")
        if not binding.enabled or connection is None or not connection.enabled:
            blockers.append("MODEL_MEDIA_BINDING_DISABLED")
        if connection is not None and (
            catalog is None
            or catalog.media_kind != media_type
            or catalog.provider_type != connection.provider_type
            or catalog.protocol_profile != connection.protocol_profile
            or catalog.contract_manifest_hash != binding.capability_manifest_hash
            or binding.invoke_model_value != binding.model_id
            or effective_publication_lifecycle(
                catalog.provider_type, catalog.protocol_profile, catalog.model_id, catalog.lifecycle
            ) != "active"
        ):
            blockers.append("MODEL_BINDING_CONTRACT_INACTIVE")
        return binding, MediaDefaultRead(
            model_binding_id=binding_id,
            display_name=catalog.display_name if catalog is not None else binding.model_id,
            connection_display_name=connection.display_name if connection is not None else "",
            status="unavailable" if blockers else "configured",
            blockers=blockers,
        )

    async def read_project_configuration(
        self, project: Project, profile: ProductionModelProfile | None = None
    ) -> ProjectProfileRead:
        if profile is None:
            profile = await self.get_project_profile(project_id=project.id)
        result = ProjectProfileRead(
            id=profile.id if profile is not None else None,
            project_id=project.id,
            workspace_id=project.workspace_id,
            version=profile.version if profile is not None else 0,
            initialized=profile is not None,
            migration_state="ready",
            media=ProjectMediaDefaults(),
            bindings={},
        )
        if profile is not None:
            result.bindings = await self.binding_reads(
                workspace_id=project.workspace_id,
                bindings=parse_planning_bindings(profile.bindings),
            )
        review = await self._project_configuration_review(project, profile)
        if review is not None:
            result.migration_state = "needs_review"
            result.review_fingerprint, result.configuration_conflicts = review
        elif profile is not None:
            media = ProjectMediaDefaults()
            for media_type, purpose in _MEDIA_PURPOSES.items():
                binding_id = getattr(profile, f"{media_type}_model_binding_id")
                if binding_id is None:
                    continue
                _, item = await self._media_binding_projection(
                    project.workspace_id, binding_id, media_type=media_type, purpose=purpose
                )
                if media_type == "voice":
                    voice_id = profile.voice_options.get("voice_id")
                    media.voice = VoiceDefaultRead(
                        **item.model_dump(),
                        options={"voice_id": voice_id} if isinstance(voice_id, str) else {},
                    )
                else:
                    setattr(media, media_type, item)
            result.media = media
        return result

    async def save_project_configuration(
        self,
        *,
        project: Project,
        actor_id: UUID,
        body: ProjectProfileUpdate,
        bindings: dict[ModelSlot, ModelSlotBinding] | None = None,
    ) -> ProductionModelProfile:
        # The project row exists even before the first configuration write.
        # Serialize first writes on it so the second caller sees version 1.
        await self._session.execute(
            select(Project.id).where(Project.id == project.id).with_for_update()
        )
        existing = await self.get_project_profile(project_id=project.id)
        profile = await self._get_for_update(profile_id=existing.id) if existing else None
        version = profile.version if profile is not None else 0
        if body.expected_version != version:
            raise profile_version_conflict(body.expected_version, version)

        review = await self._project_configuration_review(project, profile)
        resolution = body.resolve_configuration
        changes = body.media.model_fields_set if body.media is not None else set()
        if review is not None and (changes or resolution):
            if resolution is None:
                raise ConflictError(
                    "review legacy media configuration before saving",
                    details={"code": "MODEL_MEDIA_REVIEW_REQUIRED"},
                )
            if resolution.review_fingerprint != review[0]:
                raise ConflictError(
                    "legacy media configuration changed; review it again",
                    details={"code": "MODEL_MEDIA_REVIEW_CHANGED"},
                )
            if changes != _MEDIA_PURPOSES.keys():
                raise ValidationAppError(
                    "select or clear each media default to complete review",
                    details={"code": "MODEL_MEDIA_REVIEW_INCOMPLETE"},
                )
        elif resolution is not None:
            raise ConflictError(
                "there is no legacy media configuration to review",
                details={"code": "MODEL_MEDIA_ALREADY_RECONCILED"},
            )

        if body.media is not None:
            for media_type in changes:
                selected = getattr(body.media, media_type)
                if selected is None:
                    continue
                binding, projection = await self._media_binding_projection(
                    project.workspace_id,
                    selected.model_binding_id,
                    media_type=media_type,
                    purpose=_MEDIA_PURPOSES[media_type],
                )
                if binding is None:
                    raise NotFoundError("media model binding not found")
                if projection.blockers:
                    raise ValidationAppError(
                        "media model binding is unavailable",
                        details={
                            "code": projection.blockers[0],
                            "field_path": f"media.{media_type}",
                        },
                    )
            if body.media.voice is not None and body.media.voice.options.voice_id is not None:
                from app.providers.voice_binding import voice_ids_from_schema

                voice_binding = await self._session.get(
                    ProviderModelBinding, body.media.voice.model_binding_id
                )
                if voice_binding is not None and voice_binding.catalog_entry_id is not None:
                    entry = await self._session.get(
                        ModelCatalogEntry, voice_binding.catalog_entry_id
                    )
                    voices = (
                        voice_ids_from_schema(entry.option_schema_json) if entry is not None else []
                    )
                    if voices and body.media.voice.options.voice_id not in voices:
                        raise ValidationAppError(
                            "voice does not belong to the selected model",
                            details={
                                "code": "VOICE_UNKNOWN_FOR_BINDING",
                                "field_path": "media.voice.options.voice_id",
                            },
                        )

        if profile is None:
            profile = await self.create(
                workspace_id=project.workspace_id,
                actor_id=actor_id,
                name="项目模型方案",
                bindings=bindings or {},
                project_id=project.id,
            )
            if bindings is None:
                workspace_default = await self.get_workspace_default(
                    workspace_id=project.workspace_id
                )
                if workspace_default is not None:
                    profile.bindings = bindings_to_json(
                        parse_planning_bindings(workspace_default.bindings)
                    )
            if review is not None and resolution is None:
                profile.media_config_version = 1
        else:
            if bindings is not None:
                await self._ensure_workspace_registry(project.workspace_id)
                self._set_planning_bindings(profile, bindings)
            profile.version += 1

        if body.media is not None:
            for media_type in changes:
                selected = getattr(body.media, media_type)
                setattr(
                    profile, f"{media_type}_model_binding_id",
                    selected.model_binding_id if selected is not None else None,
                )
            if "voice" in changes:
                profile.voice_options = (
                    body.media.voice.options.model_dump(exclude_none=True)
                    if body.media.voice is not None
                    else {}
                )
        if resolution is not None:
            self._archive_legacy_media_slots(profile)
            profile.media_config_version = 2
        profile.updated_by = actor_id
        profile.updated_at = _now()
        await self._session.flush()
        return profile

    @staticmethod
    def _archive_legacy_media_slots(profile: ProductionModelProfile) -> None:
        legacy_slots = _legacy_media_slots(profile)
        if not legacy_slots:
            return
        profile.bindings = {
            **{key: value for key, value in profile.bindings.items() if key not in legacy_slots},
            _HISTORICAL_MEDIA_SLOTS: legacy_slots,
        }

    @staticmethod
    def _require_planning_bindings(bindings: dict[ModelSlot, ModelSlotBinding]) -> None:
        for slot in bindings:
            if not slot.startswith("planning."):
                raise ValidationAppError(
                    "media defaults require an exact project model binding",
                    details={"code": "MODEL_PROFILE_MEDIA_SLOT_RETIRED", "slot": str(slot)},
                )

    def _set_planning_bindings(
        self, profile: ProductionModelProfile, bindings: dict[ModelSlot, ModelSlotBinding]
    ) -> None:
        self._require_planning_bindings(bindings)
        existing = parse_planning_bindings(profile.bindings)
        changed = {
            slot: binding for slot, binding in bindings.items() if existing.get(slot) != binding
        }
        self.validate_bindings(changed).raise_if_invalid()
        # Legacy slots are preserved as review evidence, separate from text choices.
        historical = {
            slot: raw for slot, raw in profile.bindings.items() if not slot.startswith("planning.")
        }
        profile.bindings = {**historical, **bindings_to_json(bindings)}

    async def create(
        self,
        *,
        workspace_id: UUID,
        actor_id: UUID,
        name: str,
        bindings: dict[ModelSlot, ModelSlotBinding],
        is_default: bool = False,
        project_id: UUID | None = None,
        copy_from: UUID | None = None,
    ) -> ProductionModelProfile:
        """Create a profile; workspace copies include only text bindings."""
        await self._ensure_workspace_registry(workspace_id)
        self._require_planning_bindings(bindings)
        if copy_from is not None:
            source = await self.get(profile_id=copy_from)
            if source.workspace_id != workspace_id or source.project_id is not None:
                raise NotFoundError("workspace text profile not found")
            bindings = parse_planning_bindings(source.bindings)
        report = self.validate_bindings(bindings)
        report.raise_if_invalid()
        if is_default and project_id is None:
            await self._clear_workspace_default(workspace_id=workspace_id, actor_id=actor_id)
        if project_id is not None:
            existing = await self.get_project_profile(project_id=project_id)
            if existing is not None:
                raise ValidationAppError(
                    "project already has a model profile",
                    details={"code": "MODEL_PROFILE_EXISTS"},
                )
        profile = ProductionModelProfile(
            workspace_id=workspace_id,
            project_id=project_id,
            name=name,
            version=1,
            is_default=is_default and project_id is None,
            bindings=bindings_to_json(bindings),
            created_by=actor_id,
            updated_by=actor_id,
        )
        self._session.add(profile)
        await self._session.flush()
        return profile

    async def update(
        self,
        *,
        profile_id: UUID,
        actor_id: UUID,
        name: str | None = None,
        bindings: dict[ModelSlot, ModelSlotBinding] | None = None,
        is_default: bool | None = None,
        expected_version: int | None = None,
    ) -> ProductionModelProfile:
        profile = await self._get_for_update(profile_id=profile_id)
        await self._ensure_workspace_registry(profile.workspace_id)
        if expected_version is not None and profile.version != expected_version:
            raise profile_version_conflict(expected_version, profile.version)
        if name is not None:
            profile.name = name
        if bindings is not None:
            self._set_planning_bindings(profile, bindings)
        if is_default is not None and profile.project_id is None:
            if is_default and not profile.is_default:
                await self._clear_workspace_default(
                    workspace_id=profile.workspace_id,
                    actor_id=actor_id,
                    exclude_id=profile.id,
                )
            profile.is_default = is_default
        profile.updated_by = actor_id
        profile.version += 1
        profile.updated_at = _now()
        await self._session.flush()
        return profile

    async def delete(self, *, profile_id: UUID, actor_id: UUID) -> None:
        profile = await self.get(profile_id=profile_id)
        if profile.project_id is None and profile.is_default:
            raise ValidationAppError(
                "cannot delete the workspace default model profile",
                details={"code": "MODEL_PROFILE_DEFAULT_PROTECTED"},
            )
        await self._session.delete(profile)
        await self._session.flush()

    async def _clear_workspace_default(
        self,
        *,
        workspace_id: UUID,
        actor_id: UUID,
        exclude_id: UUID | None = None,
    ) -> None:
        stmt = (
            select(ProductionModelProfile)
            .where(
                ProductionModelProfile.workspace_id == workspace_id,
                ProductionModelProfile.project_id.is_(None),
                ProductionModelProfile.is_default.is_(True),
            )
            .with_for_update()
        )
        if exclude_id is not None:
            stmt = stmt.where(ProductionModelProfile.id != exclude_id)
        current = (await self._session.execute(stmt)).scalars().all()
        for profile in current:
            profile.is_default = False
            profile.updated_by = actor_id
            profile.updated_at = _now()

    # ------------------------------------------------------------------
    # Validation (spec §64–§66, §36)
    # ------------------------------------------------------------------

    def model_supports(self, model: RegisteredModel, capability: Capability) -> bool:
        return capability in model.manifest.capability_specs

    def validate_bindings(
        self, bindings: dict[ModelSlot, ModelSlotBinding]
    ) -> ProfileValidationReport:
        """Strict save-time validation: model exists, slot accepts capability,
        model supports capability, native options valid. Does NOT require a
        currently-healthy credential (spec §66 — a temporarily disabled key must
        not block editing)."""
        issues: list[ProfileValidationIssue] = []
        for slot, binding in bindings.items():
            if not binding.enabled:
                continue
            definition = MODEL_SLOT_DEFINITIONS.get(slot)
            if definition is None:
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_SLOT_UNKNOWN",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message=f"unknown model slot: {slot}",
                    )
                )
                continue
            model = self._registry.get_or_none(binding.model_id)
            if model is None:
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_MODEL_NOT_FOUND",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message=f"model profile references unknown model: {binding.model_id}",
                    )
                )
                continue
            manifest = model.manifest
            if manifest.metadata.get("lifecycle") == "retired":
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_MODEL_DISABLED",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message=f"model is retired: {binding.model_id}",
                    )
                )
            supported = set(manifest.capability_specs)
            accepted = set(definition.required_capabilities)
            if not (supported & accepted):
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_CAPABILITY_MISMATCH",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message=(
                            f"model {binding.model_id} does not support slot "
                            f"{slot} requirements {sorted(str(c) for c in accepted)}"
                        ),
                    )
                )
            if manifest.metadata.get("inspection_only"):
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_MODEL_NOT_CONFIGURED",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message="Select a configured model binding",
                    )
                )
                continue
            for option, value in binding.native_options.items():
                self._validate_native_option(model, option, value, slot, binding, issues)
        return ProfileValidationReport(issues)

    def _validate_native_option(
        self,
        model: RegisteredModel,
        option: str,
        value: Any,
        slot: ModelSlot,
        binding: ModelSlotBinding,
        issues: list[ProfileValidationIssue],
    ) -> None:
        declared: bool = False
        for spec in model.manifest.capability_specs.values():
            parameter = spec.native_options.get(option)
            if parameter is None:
                continue
            declared = True
            try:
                validate_parameter(option, value, parameter)
            except Exception as exc:  # noqa: BLE001 - surfaced as a validation issue
                issues.append(
                    ProfileValidationIssue(
                        code="MODEL_PROFILE_NATIVE_OPTION_INVALID",
                        slot=str(slot),
                        model_id=binding.model_id,
                        message=f"native option {option} is invalid: {exc}",
                    )
                )
            break
        if not declared:
            issues.append(
                ProfileValidationIssue(
                    code="MODEL_PROFILE_NATIVE_OPTION_INVALID",
                    slot=str(slot),
                    model_id=binding.model_id,
                    message=f"model {binding.model_id} does not declare native option {option}",
                )
            )

    # ------------------------------------------------------------------
    # Reads / mapping
    # ------------------------------------------------------------------

    async def binding_reads(
        self,
        *,
        workspace_id: UUID,
        bindings: dict[ModelSlot, ModelSlotBinding],
    ) -> dict[str, BindingRead]:
        await self._ensure_workspace_registry(workspace_id)
        from app.providers.models import ProviderConnection

        rows = list(
            (
                await self._session.execute(
                    select(ProviderConnection.provider_type).where(
                        ProviderConnection.workspace_id == workspace_id,
                        ProviderConnection.enabled.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        configured: set[str] = set(rows)
        result: dict[str, BindingRead] = {}
        for slot, binding in bindings.items():
            model = self._registry.get_or_none(binding.model_id)
            provider_id = model.manifest.provider_id if model is not None else ""
            display_name = model.manifest.display_name if model is not None else binding.model_id
            is_configured = (
                (
                    model is not None
                    and model.adapter is not None
                    and not model.manifest.metadata.get("new_create_blocker")
                )
                if provider_id == "litellm"
                else provider_id in configured
            )
            result[str(slot)] = BindingRead(
                slot=str(slot),
                model_id=binding.model_id,
                native_options=binding.native_options,
                enabled=binding.enabled,
                provider_id=provider_id,
                display_name=display_name,
                configured=is_configured,
            )
        return result

    async def profile_read(self, profile: ProductionModelProfile) -> ProfileRead:
        bindings = parse_planning_bindings(profile.bindings)
        reads = await self.binding_reads(
            workspace_id=profile.workspace_id,
            bindings=bindings,
        )
        return ProfileRead(
            id=profile.id,
            workspace_id=profile.workspace_id,
            project_id=profile.project_id,
            name=profile.name,
            version=profile.version,
            is_default=profile.is_default,
            bindings=reads,
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )

    async def snapshot_for_project(self, *, project: Project) -> ModelProfileSnapshot:
        """Resolve the effective profile for a project and freeze its bindings
        into an immutable snapshot (spec §21/§92). The snapshot uses the *current*
        bindings at graph start; a running graph keeps them even if the profile
        changes."""
        await self._ensure_workspace_registry(project.workspace_id)
        profile = await self.get_effective_for_project(project=project)
        if profile is None:
            return ModelProfileSnapshot(profile_id=None, profile_version=None, bindings={})
        snapshot: dict[ModelSlot, ResolvedModelBinding] = {}
        for slot, binding in parse_planning_bindings(profile.bindings).items():
            if not binding.enabled:
                continue
            definition = slot_definition(slot)
            model = self._registry.get_or_none(binding.model_id)
            if model is None:
                continue
            # Pick the first slot capability this model supports for the snapshot.
            supported = [
                capability
                for capability in definition.required_capabilities
                if self.model_supports(model, capability)
            ]
            if not supported:
                continue
            snapshot[slot] = ResolvedModelBinding(
                slot=slot,
                capability=supported[0],
                model_id=binding.model_id,
                source=(
                    "project_profile" if profile.project_id is not None else "workspace_profile"
                ),
                profile_id=profile.id,
                profile_version=profile.version,
                native_options=binding.native_options,
            )
        return ModelProfileSnapshot(
            profile_id=profile.id,
            profile_version=profile.version,
            bindings=snapshot,
        )


def _now() -> datetime:
    from datetime import UTC

    return datetime.now(UTC)
