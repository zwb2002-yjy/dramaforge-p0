"""Bind complete-film expression locations to the canonical write and Apply receipt."""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.models import ScriptDocument, Shot
from app.assets.script_import import script_narration_for_episode
from app.contracts.planned_execution import PlannedExecution
from app.director.story_expression import text_hash
from app.shared.errors import ConflictError
from app.shared.story_expression import (
    FILM_EXPRESSION_PROOF,
    FilmAppliedExpression,
    FilmAppliedNarrationExpression,
    FilmAppliedShotExpression,
    FilmExpressionPlan,
    FilmExpressionReceipt,
    StoryNarrationLocation,
)


def _stale() -> ConflictError:
    return ConflictError(
        "采用后的剧本、画面或旁白与冻结的表达点不一致。",
        details={"code": "FILM_EXPRESSION_WRITE_MISMATCH"},
    )


def require_film_expression_receipt(
    story: dict[str, object], frozen: FilmExpressionPlan, *,
    plan_id: UUID, plan_revision: int, plan_hash: str,
) -> FilmExpressionReceipt | None:
    expected = tuple(
        point for point in frozen.points if point.episode_number == story.get("episode_number")
    )
    if not expected:
        if FILM_EXPRESSION_PROOF in story:
            raise _stale()
        return None
    try:
        applied = FilmExpressionReceipt.model_validate(story.get(FILM_EXPRESSION_PROOF))
    except ValidationError as exc:
        raise _stale() from exc
    if (
        (applied.plan_id, applied.plan_revision, applied.plan_hash)
        != (plan_id, plan_revision, plan_hash)
        or str(applied.script_document_id) != story.get("script_document_id")
        or applied.script_version != story.get("script_version")
        or applied.document_hash != story.get("story_hash")
        or applied.document_hash != frozen.document_hash
        or str(applied.episode_id) != story.get("episode_id")
        or applied.episode_number != story.get("episode_number")
        or tuple(item.location for item in applied.points) != expected
    ):
        raise _stale()
    return applied


async def record_film_expressions(
    session: AsyncSession, *, scope: PlannedExecution, document: ScriptDocument,
    frozen: FilmExpressionPlan, story: dict[str, object],
) -> FilmExpressionReceipt | None:
    number = story.get("episode_number")
    locations = [point for point in frozen.points if point.episode_number == number]
    if not locations:
        return None
    if (
        document.project_id != scope.project_id
        or document.content_hash != frozen.document_hash
        or text_hash(document.raw_text) != frozen.document_hash
        or story.get("script_document_id") != str(document.id)
        or story.get("script_version") != document.version
        or story.get("story_hash") != document.content_hash
        or type(number) is not int
    ):
        raise _stale()
    episode_id, scene_ids, slots, versions, narration_hashes = (
        story.get("episode_id"), story.get("scene_ids"), story.get("shot_slots"),
        story.get("shot_versions"), story.get("narration_segments", {}),
    )
    if (
        not isinstance(episode_id, str) or not isinstance(scene_ids, list)
        or not isinstance(slots, dict) or not isinstance(versions, dict)
        or not isinstance(narration_hashes, dict)
    ):
        raise _stale()
    narration = script_narration_for_episode(document.raw_text, number)
    points: list[FilmAppliedExpression] = []
    for location in locations:
        if isinstance(location, StoryNarrationLocation):
            value = narration.get(location.segment_key)
            if (
                value is None or text_hash(value) != location.field_hash
                or narration_hashes.get(location.segment_key) != location.field_hash
                or value[location.char_start:location.char_end] != location.point.phrase
            ):
                raise _stale()
            points.append(FilmAppliedNarrationExpression(location=location))
            continue
        identity = slots.get(f"{location.scene_number}:{location.shot_number}")
        if not isinstance(identity, str):
            raise _stale()
        shot = await session.scalar(select(Shot).where(
            Shot.project_id == scope.project_id, Shot.id == UUID(identity),
        ).execution_options(populate_existing=True))
        if shot is None or versions.get(identity) != shot.version:
            raise _stale()
        text = shot.dialogue if location.field == "dialogue" else shot.visual_description
        if (
            text_hash(text) != location.field_hash
            or text[location.char_start:location.char_end] != location.point.manuscript_phrase
        ):
            raise _stale()
        if str(shot.scene_id) not in scene_ids:
            raise _stale()
        points.append(FilmAppliedShotExpression(
            location=location, scene_id=shot.scene_id, shot_id=shot.id, shot_version=shot.version,
        ))
    return FilmExpressionReceipt(
        plan_id=scope.plan_id, plan_revision=scope.plan_revision, plan_hash=scope.plan_hash,
        script_document_id=document.id, script_version=document.version,
        document_hash=document.content_hash, episode_id=UUID(episode_id),
        episode_number=number, points=tuple(points),
    )
