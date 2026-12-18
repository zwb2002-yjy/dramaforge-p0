"""In-memory binding facts shared by the text model owner and its callers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class TextBindingFacts:
    """Identity evidence from the chosen text route, not a new binding or grant."""

    model_id: str
    source: str
    profile_id: UUID | None
    profile_version: int | None
    native_options: dict[str, Any]
    manifest_version: str
    provider_id: str | None
    metadata: Mapping[str, object]
