"""API schemas for model profiles (spec §34–§37)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ModelSlotRead(BaseModel):
    id: str
    display_name: str
    capabilities: list[str]
    description: str
    p0_scope: bool


class BindingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(min_length=1)
    native_options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class BindingRead(BaseModel):
    slot: str
    model_id: str
    native_options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    provider_id: str
    display_name: str
    configured: bool


class ProfileCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    bindings: dict[str, BindingInput] = Field(default_factory=dict)
    is_default: bool = False
    # Snapshot another profile's bindings into this one (spec §54 Snapshot).
    copy_from: UUID | None = None


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    bindings: dict[str, BindingInput] | None = None
    is_default: bool | None = None
    expected_version: int | None = None


class MediaDefaultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_binding_id: UUID


class VoiceOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voice_id: str | None = Field(default=None, min_length=1, max_length=200)


class VoiceDefaultInput(MediaDefaultInput):
    options: VoiceOptions = Field(default_factory=VoiceOptions)


class ProjectMediaUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image: MediaDefaultInput | None = None
    video: MediaDefaultInput | None = None
    voice: VoiceDefaultInput | None = None


class ResolveConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProjectProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0)
    media: ProjectMediaUpdate | None = None
    bindings: dict[str, BindingInput] | None = None
    resolve_configuration: ResolveConfiguration | None = None


class MediaDefaultRead(BaseModel):
    model_binding_id: UUID
    display_name: str
    connection_display_name: str
    status: Literal["configured", "unavailable"]
    blockers: list[str] = Field(default_factory=list)


class VoiceDefaultRead(MediaDefaultRead):
    options: dict[str, object] = Field(default_factory=dict)


class ProjectMediaDefaults(BaseModel):
    image: MediaDefaultRead | None = None
    video: MediaDefaultRead | None = None
    voice: VoiceDefaultRead | None = None


class MediaConfigurationConflict(BaseModel):
    purpose: str
    reason: str
    model_id: str | None = None
    model_binding_id: UUID | None = None
    parameters: dict[str, str | int | float | bool] = Field(default_factory=dict)
    has_saved_parameters: bool = False


class ProjectProfileRead(BaseModel):
    id: UUID | None
    project_id: UUID
    workspace_id: UUID
    version: int
    initialized: bool
    migration_state: Literal["ready", "needs_review"]
    media: ProjectMediaDefaults
    bindings: dict[str, BindingRead]
    review_fingerprint: str | None = None
    configuration_conflicts: list[MediaConfigurationConflict] = Field(default_factory=list)


class ProfileRead(BaseModel):
    id: UUID
    workspace_id: UUID
    project_id: UUID | None
    name: str
    version: int
    is_default: bool
    bindings: dict[str, BindingRead] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class ProfileSummaryRead(BaseModel):
    id: UUID
    workspace_id: UUID
    project_id: UUID | None
    name: str
    version: int
    is_default: bool
    binding_slots: list[str] = Field(default_factory=list)
    updated_at: datetime


class EffectiveBindingRead(BaseModel):
    slot: str
    capability: str
    model_id: str
    source: str
    profile_id: UUID | None = None
    profile_version: int | None = None
    native_options: dict[str, Any] = Field(default_factory=dict)


class ProfileValidationIssue(BaseModel):
    code: str
    slot: str
    model_id: str
    message: str
