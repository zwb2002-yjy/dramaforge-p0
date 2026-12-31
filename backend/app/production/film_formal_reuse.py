"""Current formal shot, human review and project-local source-use proof for plan reuse."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import MediaSource
from app.assets.private_edit_media import private_source_revisions
from app.contracts.production_film import FilmFormalMedia, FilmFormalSelection
from app.editing.timeline_schema import ClipSource, read_current_formal_clip
from app.production.review_gate import evaluate_artifact_admission
from app.shared.errors import ValidationAppError


async def observe_formal_film_source(
    session: AsyncSession, *, project_id: UUID, episode_id: UUID, source: ClipSource,
    lock: bool = False,
) -> tuple[FilmFormalMedia, MediaSource]:
    shot, media = await read_current_formal_clip(
        session, project_id=project_id, episode_id=episode_id, source=source, lock=lock,
    )
    if media.artifact_type == "video" and (
        media.duration_seconds is None or media.duration_seconds <= 0
    ):
        raise ValidationAppError("正式视频缺少可核对的时长。")
    admission = await evaluate_artifact_admission(
        session, project_id=project_id, shot_id=shot.id, artifact_id=media.id,
        stage="formal_keyframe" if source.kind == "shot_formal_keyframe" else "formal_video",
    )
    decision = admission.requirements[0].decision_id if admission.requirements else None
    if not admission.allowed or decision is None:
        raise ValidationAppError(
            "所选正式画面缺少有效的人工审看确认。",
            details={"code": "DELIVERY_REVIEW_REQUIRED", "reason": admission.blocker},
        )
    revisions = await private_source_revisions(
        session, project_id, media.id, purpose="export",
        require_creation=True, require_native_source_basis=True,
    )
    return FilmFormalMedia(
        selection=FilmFormalSelection(
            episode_id=episode_id, shot_version=shot.version, review_decision_id=decision,
        ),
        artifact_hash=media.content_hash, duration_seconds=media.duration_seconds,
        source_revisions=revisions,
    ), media
