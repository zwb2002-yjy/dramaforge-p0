"""Additive storyboard commands and their committed member identities."""

from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.contracts.film_story_updates import (
    FilmStoryMember,
    SceneStoryText,
    ShotStoryText,
    film_story_text_hash,
)

type StorySlotNumber = Annotated[int, Field(strict=True, ge=1, le=2147483647)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class FilmNewShot(_Frozen):
    shot_number: StorySlotNumber
    shot_type: str = Field(min_length=1, max_length=40)
    camera_move: str = Field(min_length=1, max_length=80)
    duration_seconds: Decimal = Field(
        ge=Decimal("0.001"), le=Decimal("120"), decimal_places=3, allow_inf_nan=False,
    )
    text: ShotStoryText


class FilmSceneAddition(_Frozen):
    kind: Literal["scene"]
    parent: FilmStoryMember
    episode_number: StorySlotNumber
    scene_number: StorySlotNumber
    location_name: str = Field(min_length=1, max_length=160)
    time_of_day: str = Field(min_length=1, max_length=40)
    text: SceneStoryText
    shots: list[FilmNewShot] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_parent_and_slots(self) -> Self:
        if self.parent.kind != "episode":
            raise ValueError("A scene addition must name its existing episode.")
        if len({shot.shot_number for shot in self.shots}) != len(self.shots):
            raise ValueError("A new scene cannot contain duplicate shot numbers.")
        return self


class FilmShotAddition(_Frozen):
    kind: Literal["shot"]
    parent: FilmStoryMember
    episode_number: StorySlotNumber
    scene_number: StorySlotNumber
    shot: FilmNewShot

    @model_validator(mode="after")
    def validate_parent(self) -> Self:
        if self.parent.kind != "scene":
            raise ValueError("A shot addition must name its existing scene.")
        return self


FilmStoryAddition = Annotated[FilmSceneAddition | FilmShotAddition, Field(discriminator="kind")]


def added_shot_slots(addition: FilmStoryAddition) -> tuple[tuple[int, int], ...]:
    shots = addition.shots if isinstance(addition, FilmSceneAddition) else [addition.shot]
    return tuple((addition.scene_number, shot.shot_number) for shot in shots)


class FilmStoryAdditionReceipt(_Frozen):
    addition: FilmStoryAddition
    members: tuple[FilmStoryMember, ...]
    proposal_item_ids: tuple[UUID, ...]

    @model_validator(mode="after")
    def validate_created_members(self) -> Self:
        addition = self.addition
        hashes: tuple[str, ...]
        kinds: tuple[str, ...]
        if isinstance(addition, FilmSceneAddition):
            hashes = (film_story_text_hash(addition.text), *(
                film_story_text_hash(shot.text) for shot in addition.shots
            ))
            kinds = ("scene", *("shot" for _ in addition.shots))
            scene_id = self.members[0].scene_id if self.members else None
        else:
            hashes = (film_story_text_hash(addition.shot.text),)
            kinds = ("shot",)
            scene_id = addition.parent.scene_id
        if (
            scene_id is None
            or tuple(member.kind for member in self.members) != kinds
            or tuple(member.text_hash for member in self.members) != hashes
            or len({member.entity_id for member in self.members}) != len(kinds)
            or len(set(self.proposal_item_ids)) != len(kinds)
            or len(self.proposal_item_ids) != len(kinds)
            or any(member.episode_id != addition.parent.episode_id or member.scene_id != scene_id
                   for member in self.members)
        ):
            raise ValueError("The receipt must bind each approved member to its actual parent.")
        return self
