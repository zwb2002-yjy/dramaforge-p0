"""Validated scene and shot design for the creation workbench."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel, Field, model_validator

from app.assets.voice import ShotVoiceSettings

_RETIRED_SHOT_MODEL_FIELDS = frozenset({"model_overrides", "image_model_id", "video_model_id"})

_PLANNING_FIELDS = {
    "workflow_template_key": "production_template_key",
    "workflow_participations": "production_participations",
}


def reject_retired_shot_model_fields(state: object) -> None:
    if isinstance(state, Mapping) and _RETIRED_SHOT_MODEL_FIELDS.intersection(state):
        raise ValueError("Select a model by binding ID in the current execution preview")


def editable_shot_director_state(stored: Mapping[str, object]) -> dict[str, object]:
    result = {key: value for key, value in stored.items() if key not in _RETIRED_SHOT_MODEL_FIELDS}
    for legacy, current in _PLANNING_FIELDS.items():
        if legacy in result:
            old = result.pop(legacy)
            if stored.get("production_planning_version") != 2:
                result.setdefault(current, old)
    if any(field in result for field in _PLANNING_FIELDS.values()):
        result["production_planning_version"] = 2
    return result


def save_shot_director_state(
    stored: Mapping[str, object], edited: dict[str, object]
) -> dict[str, object]:
    reject_retired_shot_model_fields(edited)
    if _PLANNING_FIELDS.keys() & edited.keys():
        raise ValueError("Use the current production planning fields")
    # Formal production planning is not cleared by an edit to framing or dialogue.
    previous = editable_shot_director_state(stored)
    edited = dict(edited)
    for field in _PLANNING_FIELDS.values():
        if field in previous:
            edited.setdefault(field, previous[field])
    if any(field in edited for field in _PLANNING_FIELDS.values()):
        edited["production_planning_version"] = 2
    historical = {key: stored[key] for key in _RETIRED_SHOT_MODEL_FIELDS if key in stored}
    return {**edited, **historical}


class SceneDesignState(BaseModel):
    """Serialized professional scene design state.

    This is the single source for scene-level visual overrides, continuity
    rules, role states, key props, layout, and 2D/3D blocking.  It must not
    store Three.js runtime objects or other non-serializable values.
    """

    visual_override: dict[str, object] = Field(default_factory=dict)
    continuity_rules: list[dict[str, object]] = Field(default_factory=list)
    role_states: list[dict[str, object]] = Field(default_factory=list)
    key_props: list[dict[str, object]] = Field(default_factory=list)
    layout_spec: dict[str, object] = Field(default_factory=dict)
    blocking_2d: dict[str, object] = Field(default_factory=dict)
    blocking_3d: dict[str, object] = Field(default_factory=dict)


class ShotFramingState(BaseModel):
    shot_size: str = Field(default="", max_length=40)
    angle: str = Field(default="", max_length=40)


class ShotCameraState(BaseModel):
    movement: str = Field(default="", max_length=80)
    focal_length_mm: int | None = Field(default=None, ge=1, le=2000)


class ShotActionState(BaseModel):
    description: str = Field(default="", max_length=2000)


class ShotGazeState(BaseModel):
    target_type: str = Field(default="", max_length=40)
    target: str = Field(default="", max_length=200)


class ShotCompositionState(BaseModel):
    description: str = Field(default="", max_length=2000)


class StageGenerationSettings(BaseModel):
    """Scoped parameter overrides and mode selection for a generation stage."""

    mode_id: str | None = Field(default=None, max_length=120)
    source_contract_hash: str | None = Field(default=None, max_length=120)
    common_options: dict[str, object] = Field(default_factory=dict)
    native_options: dict[str, object] = Field(default_factory=dict)
    prompt_override: str | None = Field(default=None, max_length=4000)
    request_duration_seconds: float | None = Field(default=None, ge=0.1, le=120.0)


class ShotGenerationSettings(BaseModel):
    """Typed generation parameter draft and override container for a shot."""

    schema_version: int = Field(default=1, ge=1)
    image_keyframe: StageGenerationSettings | None = Field(default=None)
    video: StageGenerationSettings | None = Field(default=None)


class ShotDirectorState(BaseModel):
    """Serialized professional shot director intent.

    Kept separate from the free-text prompts (`image_prompt`, `video_prompt`)
    so that structured camera, framing, action, and continuity semantics can
    be validated, diffed, and translated to model controls independently.
    """

    framing: ShotFramingState = Field(default_factory=ShotFramingState)
    camera: ShotCameraState = Field(default_factory=ShotCameraState)
    action: ShotActionState = Field(default_factory=ShotActionState)
    expression: dict[str, object] = Field(default_factory=dict)
    gaze: ShotGazeState = Field(default_factory=ShotGazeState)
    composition: ShotCompositionState = Field(default_factory=ShotCompositionState)
    continuity_constraints: list[dict[str, object]] = Field(default_factory=list)
    voice: ShotVoiceSettings = Field(default_factory=ShotVoiceSettings)
    video_reference_risk: dict[str, object] | None = Field(default=None)
    generation_settings: ShotGenerationSettings | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def reject_retired_model_fields(cls, value: object) -> object:
        reject_retired_shot_model_fields(value)
        return value
