"""P1-02 ShotDirectorState schema contract."""

from __future__ import annotations

import pytest
from app.assets.schemas import ShotDirectorState
from pydantic import ValidationError


def test_shot_director_state_defaults_are_serializable() -> None:
    state = ShotDirectorState()
    assert state.model_dump() == {
        "framing": {"shot_size": "", "angle": ""},
        "camera": {"movement": "", "focal_length_mm": None},
        "action": {"description": ""},
        "expression": {},
        "gaze": {"target_type": "", "target": ""},
        "composition": {"description": ""},
        "continuity_constraints": [],
        "video_reference_risk": None,
        "voice": {"voice_id": None, "rate_percent": 0},
        "generation_settings": None,
    }


def test_shot_director_state_round_trips_design_example() -> None:
    payload = {
        "framing": {"shot_size": "close_up", "angle": "eye_level"},
        "camera": {"movement": "locked", "focal_length_mm": 50},
        "action": {"description": "缓慢回头看向门口"},
        "expression": {"emotion": "surprised"},
        "gaze": {"target_type": "point", "target": "door"},
        "composition": {"description": "rule of thirds"},
        "continuity_constraints": [{"kind": "screen_direction", "value": "right"}],
        "video_reference_risk": {"level": "low"},
        "voice": {"voice_id": "zh-CN-XiaoxiaoNeural", "rate_percent": 10},
        "generation_settings": {
            "schema_version": 1,
            "image_keyframe": {
                "mode_id": "text_to_image",
                "source_contract_hash": "hash-image-contract",
                "common_options": {"seed": 42},
                "native_options": {"guidance": 7.5},
                "prompt_override": None,
                "request_duration_seconds": None,
            },
            "video": {
                "mode_id": "image_to_video",
                "source_contract_hash": "hash-video-contract",
                "common_options": {"motion": 5},
                "native_options": {},
                "prompt_override": "smooth camera pan",
                "request_duration_seconds": 4.0,
            },
        },
    }
    state = ShotDirectorState.model_validate(payload)
    assert state.model_dump() == payload


@pytest.mark.parametrize(
    "retired",
    [
        {"model_overrides": None},
        {"model_overrides": {"video_model_id": "old-video"}},
        {"image_model_id": "old-image"},
        {"video_model_id": "old-video"},
    ],
)
def test_retired_model_fields_are_rejected_even_when_empty(retired: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="binding ID"):
        ShotDirectorState.model_validate(retired)
