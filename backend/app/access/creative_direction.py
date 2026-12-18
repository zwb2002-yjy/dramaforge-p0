"""Alternatives explicitly compared when the owner saves a project direction."""

import unicodedata
from collections.abc import Iterable, Mapping
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.shared.errors import ValidationAppError
from app.shared.story_expression import StoryExpressionPoint


class StoryDirectionOption(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    direction: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=1000)
    cultural_basis: str = Field(min_length=1, max_length=1000)
    expression_points: list[StoryExpressionPoint] | None = Field(
        default=None, max_length=8, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def unique_expressions(self) -> Self:
        phrases = [point.phrase for point in self.expression_points or ()]
        if len(phrases) != len(set(phrases)):
            raise ValueError("每条表达短句只登记一次")
        return self


class StoryDirectionRejection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    index: int = Field(strict=True, ge=0, le=3)
    forbidden_phrases: list[str] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def valid_phrases(self) -> Self:
        keys = [_phrase_key(phrase) for phrase in self.forbidden_phrases]
        if any(not key or len(key) > 120 for key in keys) or len(keys) != len(set(keys)):
            raise ValueError("禁用词句必须非空、不同且每条不超过 120 字")
        return self


class StoryDirectionComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    options: list[StoryDirectionOption] = Field(min_length=2, max_length=4)
    selected_index: int = Field(strict=True, ge=0, le=3)
    source_message_id: UUID | None = None
    rejections: list[StoryDirectionRejection] | None = Field(
        default=None, max_length=3, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def check_options(self) -> Self:
        if self.selected_index >= len(self.options):
            raise ValueError("所选方向不在本次比较中")
        if len({item.direction for item in self.options}) != len(self.options):
            raise ValueError("请比较不同的故事方向")
        rejected = [choice.index for choice in self.rejections or ()]
        if len(rejected) != len(set(rejected)) or any(
            index >= len(self.options) or index == self.selected_index for index in rejected
        ):
            raise ValueError("只能明确否决本次比较中未被选中的方向")
        return self


def _phrase_key(phrase: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", phrase).casefold().split())


def direction_forbidden_phrases(strategy: Mapping[str, object]) -> list[str]:
    raw = strategy.get("creative_direction_comparison")
    if not isinstance(raw, dict) or not raw.get("rejections"):
        return []
    comparison = StoryDirectionComparison.model_validate(raw)
    return list(dict.fromkeys(
        phrase.strip() for item in comparison.rejections or () for phrase in item.forbidden_phrases
    ))


def require_story_avoids(text: str, phrases: Iterable[str]) -> None:
    candidate = _phrase_key(text)
    if any(_phrase_key(phrase) in candidate for phrase in phrases):
        raise ValidationAppError(
            "剧本包含创作方向中明确禁用的词句，请调整后重新预览。",
            details={"code": "STORY_DIRECTION_FORBIDDEN_PHRASE"},
        )
