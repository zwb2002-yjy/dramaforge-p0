"""Frozen local render inputs derived from a confirmed film plan's source context."""

from typing import Protocol, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.planned_execution import PlannedExecution
from app.shared.production_source_evidence import MAX_MEDIA_CONTEXT_SOURCES, MediaContextSourceGrant


class RenderContextSaveRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: UUID
    plan_revision: int = Field(strict=True, ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    save_attempt_id: UUID
    saved_version: int = Field(strict=True, ge=1)
    saved_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class RenderContextSourceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: UUID
    actor_id: UUID
    execution: PlannedExecution | None = None
    origin_saves: tuple[RenderContextSaveRef, ...] = ()
    episode_number: int = Field(strict=True, ge=1)
    edit_session_id: UUID
    timeline_version: int = Field(strict=True, ge=1)
    timeline_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_basis_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    grants: tuple[MediaContextSourceGrant, ...] = Field(
        min_length=1, max_length=MAX_MEDIA_CONTEXT_SOURCES,
    )

    @model_validator(mode="after")
    def ordered_grants(self) -> Self:
        if (
            (self.execution is None) != bool(self.origin_saves)
            or [grant.input_role for grant in self.grants]
            != [f"context:{index}" for index in range(len(self.grants))]
            or sum(len(grant.source_revisions) for grant in self.grants) > 1024
        ):
            raise ValueError("Render context declarations must be bounded and ordered")
        return self


class ManualRenderContextResolver(Protocol):
    async def __call__(
        self, session: AsyncSession, *, project_id: UUID, actor_id: UUID, edit_session_id: UUID,
        timeline_version: int, timeline_hash: str,
    ) -> RenderContextSourceEvidence | None: ...
