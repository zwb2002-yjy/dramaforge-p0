"""Versioned exact direction expressions carried by the existing Story decisions."""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.shared.production_source_evidence import LibraryContextAccess

STORY_EXPRESSIONS_ITEM = "_story_expressions"
FILM_EXPRESSION_PLAN = "film_expression_plan"
FILM_EXPRESSION_PROOF = "film_expression_proof"
StoryExpressionKind = Literal["cited", "artistic", "uncertain"]
StoryExpressionField = Literal["visual_description", "dialogue"]


class StoryExpressionPoint(BaseModel):
    """An explicit owner-chosen phrase, never a claim inferred from model prose."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    phrase: str = Field(min_length=2, max_length=240, pattern=r"^[^\r\n]+$")
    kind: StoryExpressionKind
    citation: LibraryContextAccess | None = None

    @model_validator(mode="after")
    def certain_basis(self) -> Self:
        if " ".join(self.phrase.split()) != self.phrase:
            raise ValueError("逐点短句只允许单个分隔空格")
        if any(marker in self.phrase for marker in ("【艺术创作】", "【待核实】")):
            raise ValueError("请在标注选项中区分创作或待核实，不要手动将标记加到短句")
        if self.kind == "cited":
            if (
                self.citation is None
                or self.citation.chunk_id is None
                or self.citation.source_kind not in {"knowledge", "research", "project_file"}
            ):
                raise ValueError("有据表达必须选择已定位的原文片段和固定版本")
        elif self.citation is not None:
            raise ValueError("艺术创作或待核表达不能冒充有据事实")
        return self

    @property
    def manuscript_phrase(self) -> str:
        marker = {"cited": "", "artistic": "【艺术创作】", "uncertain": "【待核实】"}[self.kind]
        return marker + self.phrase


class DirectionExpressionSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: UUID
    profile_version: int = Field(ge=1)
    selected_index: int = Field(ge=0, le=3)
    points: tuple[StoryExpressionPoint, ...] = Field(min_length=1, max_length=8)


class StoryPointLocation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    point: StoryExpressionPoint
    episode_number: int = Field(ge=1)
    scene_number: int = Field(ge=1)
    shot_number: int = Field(ge=1)
    field: StoryExpressionField
    field_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=1)

    @model_validator(mode="after")
    def exact_range(self) -> Self:
        if self.char_end - self.char_start != len(self.point.manuscript_phrase):
            raise ValueError("The exact story expression range does not match its text")
        return self


class StoryNarrationLocation(BaseModel):
    """A real document segment, not a Shot or a media generation identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    point: StoryExpressionPoint
    episode_number: int = Field(ge=1)
    segment_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    field: Literal["narration"] = "narration"
    field_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=1)

    @model_validator(mode="after")
    def exact_range(self) -> Self:
        if self.char_end - self.char_start != len(self.point.phrase):
            raise ValueError("The exact narration range does not match its text")
        return self


FilmExpressionLocation = Annotated[
    StoryPointLocation | StoryNarrationLocation, Field(discriminator="field"),
]


class FilmExpressionPlan(BaseModel):
    """Server-frozen plan segment; never accepted from a model's proposed commands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["film_expressions_v1"] = "film_expressions_v1"
    profile_id: UUID
    profile_version: int = Field(ge=1)
    selected_index: int = Field(ge=0, le=3)
    direction_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    document_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    points: tuple[FilmExpressionLocation, ...] = Field(min_length=1, max_length=8)

    @property
    def direction(self) -> DirectionExpressionSnapshot:
        return DirectionExpressionSnapshot(
            profile_id=self.profile_id, profile_version=self.profile_version,
            selected_index=self.selected_index, points=tuple(item.point for item in self.points),
        )


class FilmAppliedShotExpression(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["shot"] = "shot"
    location: StoryPointLocation
    scene_id: UUID
    shot_id: UUID
    shot_version: int = Field(ge=1)


class FilmAppliedNarrationExpression(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["narration"] = "narration"
    location: StoryNarrationLocation


FilmAppliedExpression = Annotated[
    FilmAppliedShotExpression | FilmAppliedNarrationExpression, Field(discriminator="kind"),
]


class FilmExpressionReceipt(BaseModel):
    """A segment of the original Apply Story step success receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["film_expressions_v1"] = "film_expressions_v1"
    plan_id: UUID
    plan_revision: int = Field(ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    script_document_id: UUID
    script_version: int = Field(ge=1)
    document_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    episode_id: UUID
    episode_number: int = Field(ge=1)
    points: tuple[FilmAppliedExpression, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def one_episode(self) -> Self:
        if any(item.location.episode_number != self.episode_number for item in self.points):
            raise ValueError("Expression receipts must belong to one real episode")
        return self


class StoryExpressionItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["story_expressions_v1"] = "story_expressions_v1"
    profile_id: UUID
    profile_version: int = Field(ge=1)
    selected_index: int = Field(ge=0, le=3)
    document_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    direction_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    points: tuple[StoryPointLocation, ...] = Field(min_length=1, max_length=8)


class StoryExpressionReceipt(BaseModel):
    """The expression segment of the pre-existing generated Story receipt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    script_document_id: UUID
    script_version: int = Field(ge=1)
    evidence: StoryExpressionItem
