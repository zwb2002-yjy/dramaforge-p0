"""Same-transaction source proof for a frozen workbench shot submission."""

from collections.abc import Mapping
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.production_source_evidence import MediaContextSourceGrant

type StoryMediaSourceProof = tuple[str, tuple[MediaContextSourceGrant, ...]]


class WorkbenchStorySourceCheck[ProjectT](Protocol):
    """Recheck exactly the original shot and scene before marking submission."""

    async def __call__(
        self, session: AsyncSession, *, project: ProjectT, actor_id: UUID, shot_id: UUID,
        semantic: Mapping[str, object],
    ) -> StoryMediaSourceProof | None: ...
