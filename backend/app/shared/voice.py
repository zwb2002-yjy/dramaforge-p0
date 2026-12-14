"""Speech command and execution identities shared by production domains."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class VoiceCommandSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    binding_id: UUID
    voice_id: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)


class VoiceExecutionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    engine: Literal["edge-tts", "espeak-ng", "pcm-silence", "voice_model"]
    voice: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)
    engine_version: str
    output_format: Literal["audio/wav"] = "audio/wav"
    binding_id: UUID | None = None
    provider_type: str | None = None
    model_id: str | None = None
    protocol_profile: str | None = None
    manifest_hash: str | None = None
    connection_revision_id: UUID | None = None
    destination_revision_id: UUID | None = None
    policy_revision_id: UUID | None = None
