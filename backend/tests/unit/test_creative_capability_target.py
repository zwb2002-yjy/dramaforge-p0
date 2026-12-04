"""Creative capability freeze target contract."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.api.schemas.production import (
    FreezeCreativeBody,
)
from pydantic import ValidationError


def test_freeze_target_accepts_one_scene_or_shot() -> None:
    scene_id = uuid4()
    shot_id = uuid4()

    assert FreezeCreativeBody(scene_id=scene_id).scene_id == scene_id
    assert FreezeCreativeBody(shot_id=shot_id).shot_id == shot_id


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"scene_id": uuid4(), "shot_id": uuid4()},
    ],
)
def test_freeze_target_rejects_missing_or_ambiguous_target(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        FreezeCreativeBody(**payload)


@pytest.mark.parametrize("source", ["user_intent", "accepted_proposal"])
def test_shot_creative_freeze_rejects_retired_model_fields(source: str) -> None:
    with pytest.raises(ValidationError, match="binding ID"):
        FreezeCreativeBody.model_validate(
            {"shot_id": uuid4(), source: {"model_overrides": {"video_model_id": "old-video"}}}
        )
