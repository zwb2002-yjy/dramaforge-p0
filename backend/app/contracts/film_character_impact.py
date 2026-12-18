"""Read-only, receipt-backed character version impact for film and asset previews."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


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


class FilmClothingReferenceChange(_Read):
    """A selected picture changed, not an independently versioned wardrobe."""

    previous_member_id: UUID | None = None
    previous_member_label: str | None = None
    next_member_id: UUID
    next_member_label: str


class FilmCharacterVersionImpact(_Read):
    asset_id: UUID
    display_name: str
    previous_version_id: UUID | None = None
    previous_version_number: int | None = None
    next_version_id: UUID
    next_version_number: int | None = None
    works: tuple[FilmCharacterWorkImpact, ...]
    clothing_change: FilmClothingReferenceChange | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
