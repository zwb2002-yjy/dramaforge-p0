"""Alternatives explicitly compared when the owner saves a project direction."""

from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StoryDirectionOption(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    direction: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=1000)
    cultural_basis: str = Field(min_length=1, max_length=1000)


class StoryDirectionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    options: list[StoryDirectionOption] = Field(min_length=2, max_length=4)
    selected_index: int = Field(strict=True, ge=0, le=3)
    source_message_id: UUID | None = None

    @model_validator(mode="after")
    def check_options(self) -> Self:
        if self.selected_index >= len(self.options):
            raise ValueError("所选方向不在本次比较中")
        if len({item.direction for item in self.options}) != len(self.options):
            raise ValueError("请比较不同的故事方向")
        return self
