"""Shared input semantics for local timeline renders.

Both the formal Final Film path and the edit-session delivery path resolve the
same background music, volume, and per-file/total input limits before staging
bytes for FFmpeg. Keeping the rules here prevents one delivery entry from
silently dropping audio or skipping resource protection.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import MediaSource
from app.execution.models import Artifact
from app.shared.errors import ValidationAppError

MAX_RENDER_INPUT_BYTES = 8 * 1024 * 1024 * 1024
MAX_RENDER_SINGLE_INPUT_BYTES = 512 * 1024 * 1024
DEFAULT_MUSIC_VOLUME = 0.12


@dataclass(frozen=True)
class RenderMusic:
    artifact_id: UUID | None
    volume: float


def music_volume_from_metadata(metadata: object) -> float:
    raw = metadata.get("music_volume", DEFAULT_MUSIC_VOLUME) if isinstance(metadata, dict) else (
        DEFAULT_MUSIC_VOLUME
    )
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationAppError(
            "背景音乐音量无效",
            details={"code": "RENDER_MUSIC_VOLUME_INVALID"},
        ) from exc
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValidationAppError(
            "背景音乐音量必须在 0 到 1 之间",
            details={"code": "RENDER_MUSIC_VOLUME_INVALID"},
        )
    return value


def render_music(document: dict[str, Any]) -> RenderMusic:
    metadata = document.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise ValidationAppError(
            "剪辑元数据无效", details={"code": "RENDER_METADATA_INVALID"}
        )
    raw_id = metadata.get("music_artifact_id")
    artifact_id: UUID | None = None
    if raw_id is not None and raw_id != "":
        try:
            artifact_id = UUID(str(raw_id))
        except ValueError as exc:
            raise ValidationAppError(
                "背景音乐标识无效", details={"code": "RENDER_MUSIC_INVALID"}
            ) from exc
    return RenderMusic(artifact_id=artifact_id, volume=music_volume_from_metadata(metadata))


async def resolve_render_music_artifact(
    session: AsyncSession, project_id: UUID, artifact_id: UUID
) -> Artifact:
    row = await session.scalar(
        select(Artifact).where(
            Artifact.id == artifact_id,
            Artifact.project_id == project_id,
            Artifact.artifact_type == "audio",
            Artifact.storage_state == "available",
            Artifact.deleted_at.is_(None),
        )
    )
    if row is None:
        raise ValidationAppError(
            "当前项目的背景音乐不可用",
            details={"code": "RENDER_MUSIC_UNAVAILABLE", "artifact_id": str(artifact_id)},
        )
    return row


async def include_render_music(
    session: AsyncSession,
    project_id: UUID,
    document: dict[str, Any],
    sources: dict[UUID, Artifact | MediaSource],
) -> RenderMusic:
    music = render_music(document)
    if music.artifact_id is None:
        return music
    existing = sources.get(music.artifact_id)
    if existing is not None and not isinstance(existing, Artifact):
        raise ValidationAppError(
            "当前项目的背景音乐不可用",
            details={"code": "RENDER_MUSIC_UNAVAILABLE", "artifact_id": str(music.artifact_id)},
        )
    if existing is None:
        sources[music.artifact_id] = await resolve_render_music_artifact(
            session, project_id, music.artifact_id
        )
    elif (
        existing.project_id != project_id
        or existing.artifact_type != "audio"
        or existing.storage_state != "available"
        or existing.deleted_at is not None
    ):
        raise ValidationAppError(
            "当前项目的背景音乐不可用",
            details={"code": "RENDER_MUSIC_UNAVAILABLE", "artifact_id": str(music.artifact_id)},
        )
    return music


def enforce_render_input_limits(
    sources: dict[UUID, Artifact | MediaSource],
    *,
    max_input_bytes: int = MAX_RENDER_INPUT_BYTES,
    max_single_bytes: int = MAX_RENDER_SINGLE_INPUT_BYTES,
) -> None:
    if sum(row.byte_size for row in sources.values()) > max_input_bytes or any(
        row.byte_size <= 0 or row.byte_size > max_single_bytes for row in sources.values()
    ):
        raise ValidationAppError(
            "成片输入超出本机处理范围",
            details={
                "code": "RENDER_INPUT_TOO_LARGE",
                "max_input_bytes": max_input_bytes,
                "max_single_bytes": max_single_bytes,
            },
        )


__all__ = [
    "DEFAULT_MUSIC_VOLUME",
    "MAX_RENDER_INPUT_BYTES",
    "MAX_RENDER_SINGLE_INPUT_BYTES",
    "RenderMusic",
    "enforce_render_input_limits",
    "include_render_music",
    "music_volume_from_metadata",
    "render_music",
    "resolve_render_music_artifact",
]
