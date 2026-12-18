"""Bound a read-only Director opinion to the stills actually sent in one turn."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.shared.vision import MAX_VISION_PARTS, ArtifactVisionInput

_LABELS = {"visible": "观察", "issue": "可能的问题", "unclear": "无法判断"}


class _Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    frame: int = Field(strict=True, ge=1, le=MAX_VISION_PARTS)
    assessment: Literal["visible", "issue", "unclear"]
    detail: str = Field(min_length=1, max_length=280)


class _FrameReviewReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    observations: list[_Observation] = Field(max_length=MAX_VISION_PARTS)


def frame_review_instruction(parts: list[ArtifactVisionInput]) -> str:
    return json.dumps({
        "task": "Read-only visual review of the images actually attached to this message.",
        "evidence": [
            {
                "frame": index,
                "artifact_id": str(part.artifact_id),
                "frame_time_ms": part.transform.frame_time_ms,
            }
            for index, part in enumerate(parts, 1)
        ],
        "instruction": (
            'Return only JSON {"observations":[{"frame":1,"assessment":"visible",'
            '"detail":"short observation in the user language"}]}. Assessment is visible, issue '
            "or unclear. Relate each observation to the numbered images only. Leave out "
            "missing or unreadable images, or use unclear. Mention a proposed local change "
            "only as a suggestion. These images are not proof of the rest of a clip. "
            "No audio or subtitle track was supplied; do not claim to have checked either, "
            "and do not claim approval. Do not use metadata or history as visual evidence."
        ),
    }, ensure_ascii=False)


def frame_review_answer(raw: str, parts: list[ArtifactVisionInput]) -> str:
    """No unbound/free-form finding, unsupported frame number or verdict survives."""
    notes: dict[int, _Observation] = {}
    try:
        reply = _FrameReviewReply.model_validate_json(raw)
    except (ValidationError, ValueError):
        pass
    else:
        for item in reply.observations:
            if item.frame > len(parts) or item.frame in notes:
                notes.clear()
                break
            notes[item.frame] = item

    rows = ["视觉审看建议（不代表人工审片通过）"]
    for index, part in enumerate(parts, 1):
        time = part.transform.frame_time_ms
        position = "静帧" if time is None else f"{time // 1000}.{time % 1000:03d} 秒"
        note = notes.get(index)
        detail = " ".join(note.detail.split()) if note else ""
        rows.append(
            f"证据 {index} · {position}：{_LABELS[note.assessment]}，{detail}"
            if note and detail else f"证据 {index} · {position}：没有可核对的结论。"
        )
    rows.append("本次依据仅限以上画面。其余画面、音频和字幕未检查；请人工核对后决定是否采用。")
    return "\n".join(rows)
