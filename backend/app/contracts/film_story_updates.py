"""Frozen before-values and actual write evidence for a complete-film revision."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.shared.production_source_evidence import media_execution_hash

type FilmStoryKind = Literal["episode", "scene", "shot"]
type TextDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Prompt = Annotated[str, Field(max_length=20000)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilmStoryMember(_Frozen):
    kind: FilmStoryKind
    episode_id: UUID
    scene_id: UUID | None = None
    shot_id: UUID | None = None
    version: int = Field(strict=True, ge=1)
    text_hash: TextDigest

    @model_validator(mode="after")
    def exact_parent_chain(self) -> Self:
        if (self.scene_id is not None) != (self.kind != "episode") or (
            (self.shot_id is not None) != (self.kind == "shot")
        ):
            raise ValueError("The target must include its exact episode and parent identities.")
        return self

    @property
    def entity_id(self) -> UUID:
        return self.shot_id or self.scene_id or self.episode_id


class EpisodeStoryText(_Frozen):
    kind: Literal["episode"]
    title: str | None = Field(max_length=160)
    synopsis: str


class SceneStoryText(_Frozen):
    kind: Literal["scene"]
    synopsis: str


class ShotStoryText(_Frozen):
    kind: Literal["shot"]
    visual_description: str
    dialogue: str
    image_prompt: Prompt
    video_prompt: Prompt


FilmStoryText = Annotated[
    EpisodeStoryText | SceneStoryText | ShotStoryText, Field(discriminator="kind"),
]


def film_story_text_hash(value: FilmStoryText) -> str:
    return media_execution_hash(value.model_dump(mode="json"))


class FilmStoryUpdate(_Frozen):
    before: FilmStoryMember
    after: FilmStoryText

    @model_validator(mode="after")
    def changed_text(self) -> Self:
        if self.before.kind != self.after.kind:
            raise ValueError("A revision must preserve the original target kind.")
        if self.before.text_hash == film_story_text_hash(self.after):
            raise ValueError("A formal story revision must change the selected target's text.")
        return self


class FilmStoryUpdateReceipt(_Frozen):
    before: FilmStoryMember
    after: FilmStoryMember
    proposal_item_id: UUID | None = None

    @model_validator(mode="after")
    def actual_changed_target(self) -> Self:
        if (
            self.before.model_dump(exclude={"text_hash", "version"})
            != self.after.model_dump(exclude={"text_hash", "version"})
            or self.after.version <= self.before.version
            or self.after.text_hash == self.before.text_hash
        ):
            raise ValueError("A write receipt must advance the original target's real version.")
        return self
