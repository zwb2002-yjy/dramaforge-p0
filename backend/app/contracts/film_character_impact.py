"""Read-only, receipt-backed character version impact for film and asset previews."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict


class _Read(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilmCharacterEpisodeUse(_Read):
    episode_number: int
    clip_ordinals: tuple[int, ...]


class FilmCharacterWorkImpact(_Read):
    title: str
    changed_episode_numbers: tuple[int, ...]
    proven_uses: tuple[FilmCharacterEpisodeUse, ...]
    review_episode_numbers: tuple[int, ...]


class FilmCharacterVersionImpact(_Read):
    asset_id: UUID
    display_name: str
    previous_version_id: UUID | None = None
    previous_version_number: int | None = None
    next_version_id: UUID
    next_version_number: int | None = None
    works: tuple[FilmCharacterWorkImpact, ...]
