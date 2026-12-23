"""Exact story entities and durable relations used by source checks."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.shared.story_expression import StoryExpressionReceipt

STORY_CONTENT_DERIVED_EVENT = "story_content_derived"
STORY_CONTENT_AUTHORED_EVENT = "story_content_authored"
STORY_CONTENT_GENERATED_EVENT = "story_content_generated"
SHOT_SUGGESTION_SELECTED_EVENT = "shot_suggestion_draft_selected"
SHOT_SUGGESTION_SAVED_EVENT = "shot_suggestion_design_saved"
SHOT_SUGGESTION_DISCARDED_EVENT = "shot_suggestion_draft_discarded"
MAX_STORY_DERIVATION_DEPTH = 16


class StoryEntityVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["episode", "scene", "shot"]
    id: UUID
    version: int = Field(strict=True, ge=1)


class StoryDerivationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["scene_copy", "scene_split", "scene_merge"]
    source: StoryEntityVersion
    target: StoryEntityVersion

    @model_validator(mode="after")
    def distinct_entity(self) -> Self:
        if (
            self.source.id == self.target.id or self.source.kind != self.target.kind
            or self.target.kind == "episode"
            or (self.operation in {"scene_split", "scene_merge"} and self.target.kind != "scene")
        ):
            raise ValueError("Story derivation must join distinct entities of the same kind")
        return self


class StoryAuthoredReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["script_import", "manual_story_apply"]
    target: StoryEntityVersion
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    script_document_id: UUID | None = None
    script_version: int | None = Field(default=None, strict=True, ge=1)
    proposal_id: UUID | None = None
    proposal_item_id: UUID | None = None

    @model_validator(mode="after")
    def exact_write(self) -> Self:
        if self.operation == "script_import":
            valid = (
                self.script_document_id is not None and self.script_version is not None
                and self.proposal_id is None and self.proposal_item_id is None
            )
        else:
            valid = (
                self.proposal_id is not None and self.proposal_item_id is not None
                and self.script_document_id is None and self.script_version is None
            )
        if not valid:
            raise ValueError("An authored entity must identify its original Owner write")
        return self


class StoryGeneratedReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    target: StoryEntityVersion
    proposal_id: UUID
    proposal_item_id: UUID
    source_turn_id: UUID | None = None
    expressions: StoryExpressionReceipt | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class FormalStoryReadRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    observed: StoryEntityVersion
    applied: StoryEntityVersion
    derivation_event_ids: tuple[UUID, ...] = Field(max_length=MAX_STORY_DERIVATION_DEPTH)
    attempt_id: UUID
    command_key: str = Field(min_length=1, max_length=200)
    receipt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    plan_id: UUID
    plan_revision: int = Field(strict=True, ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class GeneratedStoryReadRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    observed: StoryEntityVersion
    changed: StoryEntityVersion
    derivation_event_ids: tuple[UUID, ...] = Field(max_length=MAX_STORY_DERIVATION_DEPTH)
    event_id: UUID
    proposal_id: UUID
    proposal_item_id: UUID
    source_turn_id: UUID
    source_basis_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class FormalEditReadRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    edit_session_id: UUID
    timeline_version: int = Field(strict=True, ge=1)
    timeline_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    save_attempt_id: UUID
    save_command_key: str = Field(min_length=1, max_length=200)
    save_receipt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    saved_version: int = Field(strict=True, ge=1)
    saved_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    plan_id: UUID
    plan_revision: int = Field(strict=True, ge=1)
    plan_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ShotSuggestionDraftRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    turn_id: UUID
    output_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class ShotSuggestionDraftSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: ShotSuggestionDraftRef
    base_shot_version: int = Field(strict=True, ge=1)


class ShotSuggestionDesignSaved(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection_event_id: UUID
    ref: ShotSuggestionDraftRef
    target: StoryEntityVersion
    prompt_hashes: dict[Literal["image_prompt", "video_prompt"], str]

    @model_validator(mode="after")
    def valid_saved_prompts(self) -> Self:
        if self.target.kind != "shot" or any(
            len(value) != 64 or set(value) - set("0123456789abcdef")
            for value in self.prompt_hashes.values()
        ):
            raise ValueError("A saved draft must identify the shot and exact prompt hashes")
        return self


class DetachedShotReadRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    observed: StoryEntityVersion
    changed: StoryEntityVersion
    derivation_event_ids: tuple[UUID, ...] = Field(max_length=MAX_STORY_DERIVATION_DEPTH)
    save_event_id: UUID
    selection_event_id: UUID
    draft: ShotSuggestionDraftRef
    source_basis_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


type StorySourceReadRef = FormalStoryReadRef | GeneratedStoryReadRef | DetachedShotReadRef
type FormalSourceReadRef = StorySourceReadRef | FormalEditReadRef
