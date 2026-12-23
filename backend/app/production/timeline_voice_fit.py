"""Read-only timing advice for one already selected clip and its own audio."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import MediaSource, read_media_source
from app.assets.private_edit_media import private_source_revisions
from app.shared.errors import ValidationAppError

if TYPE_CHECKING:
    from app.production.final_film import TimelinePreviewRead


class TimelineVoiceFitRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clip_id: str
    status: Literal["unavailable", "manual", "fits", "extend", "picture_too_short"]
    current_duration_ms: int
    voice_duration_ms: int | None = None
    picture_duration_ms: int | None = None
    visual_media_kind: Literal["image", "video"]
    later_clips: int


def _milliseconds(seconds: float | None, *, audio: bool) -> int | None:
    if seconds is None:
        return None
    number = Decimal(str(seconds))
    if not number.is_finite() or number <= 0:
        return None
    # Never recommend an out point that understates the voice or overruns the video.
    rounding = ROUND_CEILING if audio else ROUND_FLOOR
    result = int((number * 1000).to_integral_value(rounding=rounding))
    return result if result > 0 else None


async def _eligible_source(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, kind: str,
) -> MediaSource | None:
    source = await read_media_source(session, artifact_id=artifact_id)
    if (
        source is None or source.project_id != project_id or source.artifact_type != kind
        or source.storage_state not in {"available", "stored"} or source.byte_size <= 0
        or not source.content_hash
    ):
        return None
    try:
        await private_source_revisions(session, project_id, source.id, purpose="creation")
    except ValidationAppError:
        return None
    return source


async def preview_timeline_voice_fit(
    session: AsyncSession,
    *,
    project_id: UUID,
    plan: TimelinePreviewRead,
    clip_id: str,
) -> TimelineVoiceFitRead | None:
    """Use the preview's resolved identities, never an arbitrary client artifact or latest take."""
    index = next((i for i, clip in enumerate(plan.clips) if clip.clip_id == clip_id), None)
    if index is None:
        return None
    clip = plan.clips[index]
    result = TimelineVoiceFitRead(
        clip_id=clip_id,
        status="unavailable",
        current_duration_ms=clip.duration_ms,
        visual_media_kind=clip.visual_media_kind,
        later_clips=len(plan.clips) - index - 1,
    )
    if (
        clip.audio_state != "available" or clip.audio_volume <= 0
        or clip.audio_artifact_id is None or clip.video_artifact_id is None
        or clip.audio_public_ref is not None or clip.video_public_ref is not None
    ):
        return result
    voice = await _eligible_source(session, project_id, clip.audio_artifact_id, "audio")
    picture = await _eligible_source(
        session, project_id, clip.video_artifact_id, clip.visual_media_kind,
    )
    if voice is None or picture is None:
        return result
    voice_ms = _milliseconds(voice.duration_seconds, audio=True)
    picture_ms = (
        _milliseconds(picture.duration_seconds, audio=False)
        if clip.visual_media_kind == "video"
        else None
    )
    if voice_ms is None or (clip.visual_media_kind == "video" and picture_ms is None):
        return result
    result.voice_duration_ms = voice_ms
    result.picture_duration_ms = picture_ms
    if (
        clip.source_in_ms != 0 or clip.source_out_ms != clip.duration_ms
        or (index > 0 and plan.clips[index - 1].end_ms > clip.start_ms)
        or (index + 1 < len(plan.clips) and plan.clips[index + 1].start_ms < clip.end_ms)
    ):
        result.status = "manual"
    elif picture_ms is not None and picture_ms < max(voice_ms, clip.duration_ms):
        result.status = "picture_too_short"
    elif voice_ms > clip.duration_ms:
        result.status = "extend"
    else:
        result.status = "fits"
    return result
