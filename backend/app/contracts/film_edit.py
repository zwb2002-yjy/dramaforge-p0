"""Exact existing-cut basis for an explicitly approved new, independent cut."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.contracts.delivered_film import Digest, PositiveVersion


class FilmEditFork(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    edit_session_id: UUID
    timeline_version: PositiveVersion
    timeline_hash: Digest
