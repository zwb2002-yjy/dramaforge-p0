"""Turn a frozen edit-session document into render instructions (I9-02).

The renderer itself is FFmpeg and lives in ``app.production.timeline_renderer``;
this module owns the *seam*: it reads one frozen session version and produces the
exact ordered clip instructions plus subtitle bytes that the render job will
consume. It never queries production truth (the clip's frozen artifact identity is
already in the document) and never writes anything.

That keeps the later render honest: an export can only be produced from a plan
built out of one immutable version, and the same plan recomputes the same SRT.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from app.editing.timeline_rules import clip_audio_volume
from app.production.timeline_subtitles import (
    TimelineClipInstructions,
    TimelineTimingError,
    build_timeline_subtitles,
)
from app.shared.errors import ValidationAppError


@dataclass(frozen=True)
class EditRenderPlan:
    edit_session_id: UUID
    timeline_version: int
    timeline_hash: str
    episode_id: UUID | None
    instructions: tuple[TimelineClipInstructions, ...]
    duration_ms: int
    srt_bytes: bytes

    def frozen_instructions(self) -> list[dict[str, Any]]:
        """Keep the exact historical instruction shape unless the editor opted in."""
        result = []
        for clip in self.instructions:
            item = asdict(clip)
            if not clip.retain_source_audio:
                item.pop("retain_source_audio")
            result.append(item)
        return result

    def summary(self) -> dict[str, Any]:
        return {
            "edit_session_id": str(self.edit_session_id),
            "timeline_version": self.timeline_version,
            "timeline_hash": self.timeline_hash,
            "episode_id": str(self.episode_id) if self.episode_id else None,
            "clip_count": len(self.instructions),
            "duration_ms": self.duration_ms,
            "subtitle_bytes": len(self.srt_bytes),
        }


def _invalid(code: str, **details: object) -> ValidationAppError:
    return ValidationAppError(
        "the frozen timeline cannot be rendered", details={"code": code, **details}
    )


def _frozen_artifact(clip: dict[str, Any], *, typed: bool) -> str:
    snapshot = clip.get("selection_snapshot")
    if typed:
        return (
            str(snapshot["artifact_id"])
            if isinstance(snapshot, dict) and snapshot.get("artifact_id")
            else ""
        )
    raw = clip.get("artifact_id")
    if isinstance(raw, str):
        return raw
    return ""


def _transition(clip: dict[str, Any]) -> tuple[str | None, float]:
    raw = clip.get("transition")
    if not isinstance(raw, dict):
        return None, 0.0
    kind = raw.get("kind")
    duration = raw.get("duration_seconds", 0.0)
    if not isinstance(kind, str) or not kind:
        return None, 0.0
    try:
        value = float(duration)
    except (TypeError, ValueError):
        return kind, 0.0
    return kind, max(0.0, value)


def build_render_plan(
    *,
    edit_session_id: UUID,
    timeline_version: int,
    timeline_hash: str,
    episode_id: UUID | None,
    document: dict[str, Any],
    public_visual_kinds: dict[str, str] | None = None,
) -> EditRenderPlan:
    """Build the ordered instructions for one frozen session version."""
    raw_clips = document.get("clips")
    if not isinstance(raw_clips, list) or not raw_clips:
        raise _invalid("RENDER_PLAN_EMPTY")
    ordered = sorted(
        (clip for clip in raw_clips if isinstance(clip, dict)),
        key=lambda clip: int(clip.get("order") or 0),
    )
    if len(ordered) != len(raw_clips):
        raise _invalid("RENDER_PLAN_INVALID")
    orders = [int(clip.get("order") or 0) for clip in ordered]
    if orders != list(range(1, len(ordered) + 1)):
        raise _invalid("RENDER_PLAN_INVALID")

    instructions: list[TimelineClipInstructions] = []
    for clip in ordered:
        artifact_id = _frozen_artifact(clip, typed=document.get("schema_version") == 2)
        if not artifact_id:
            raise _invalid("RENDER_CLIP_UNBOUND", clip_id=str(clip.get("id") or ""))
        clip_id = str(clip.get("id") or "")
        if not clip_id:
            raise _invalid("RENDER_PLAN_INVALID")
        try:
            artifact_id = str(UUID(artifact_id))
            duration = float(clip.get("duration_seconds", 0.0))
            source_in = float(clip.get("source_in_seconds", clip.get("trim_start_seconds")) or 0)
            raw_end = clip.get("source_out_seconds", clip.get("trim_end_seconds"))
            source_out = float(raw_end) if raw_end not in (None, "") else None
            audio_id = clip.get("audio_id")
            if clip.get("audio_source") and not clip.get("muted"):
                observed_audio = clip.get("audio_selection_snapshot")
                if not isinstance(observed_audio, dict) or not observed_audio.get("artifact_id"):
                    raise _invalid("RENDER_AUDIO_UNBOUND", clip_id=clip_id)
                audio_id = observed_audio["artifact_id"]
            audio_id = str(UUID(str(audio_id))) if audio_id and not clip.get("muted") else None
        except (TypeError, ValueError) as exc:
            raise _invalid("RENDER_PLAN_INVALID", clip_id=clip_id) from exc
        if duration <= 0:
            # A zero-length clip cannot be cut or subtitled; refuse rather than
            # silently dropping it from the film.
            raise _invalid("RENDER_CLIP_EMPTY", clip_id=clip_id)
        kind, transition_seconds = _transition(clip)
        observed = clip.get("selection_snapshot")
        visual_kind = observed.get("media_kind") if isinstance(observed, dict) else None
        source = clip.get("source")
        if isinstance(source, dict) and source.get("kind") == "public_material":
            if visual_kind is None:
                visual_kind = (public_visual_kinds or {}).get(artifact_id)
            if visual_kind not in ("image", "video"):
                raise _invalid("RENDER_PUBLIC_MEDIA_UNVERIFIED", clip_id=clip_id)
        raw_source_audio = (
            clip.get("retain_source_audio", False) if document.get("schema_version") == 2 else False
        )
        retain_source_audio = raw_source_audio is True
        if raw_source_audio is not False and (
            not retain_source_audio or document.get("schema_version") != 2
            or not isinstance(source, dict) or source.get("kind") != "asset_version"
            or not source.get("asset_version_reference_id") or visual_kind != "video"
            or clip.get("muted") or audio_id is not None or clip.get("audio_source")
        ):
            raise _invalid("EDIT_SOURCE_AUDIO_CONFLICT", clip_id=clip_id)
        instructions.append(
            TimelineClipInstructions(
                clip_id=clip_id,
                video_artifact_id=artifact_id,
                subtitle_text=""
                if clip.get("subtitle_enabled") is False
                else str(clip.get("subtitle") or ""),
                source_in_seconds=source_in,
                source_out_seconds=source_out,
                audio_artifact_id=audio_id,
                audio_volume=clip_audio_volume(clip),
                duration_seconds=duration,
                transition_kind=kind,
                transition_duration_seconds=transition_seconds,
                visual_media_kind="image" if visual_kind == "image" else "video",
                retain_source_audio=retain_source_audio,
            )
        )
    try:
        subtitles = build_timeline_subtitles(instructions)
    except TimelineTimingError as exc:
        raise _invalid("RENDER_PLAN_INVALID") from exc
    return EditRenderPlan(
        edit_session_id=edit_session_id,
        timeline_version=timeline_version,
        timeline_hash=timeline_hash,
        episode_id=episode_id,
        instructions=tuple(instructions),
        duration_ms=subtitles.duration_ms,
        srt_bytes=subtitles.srt_bytes,
    )


__all__ = ["EditRenderPlan", "build_render_plan"]
