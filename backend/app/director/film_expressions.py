"""Freeze the creative expression segment before any complete-film decision."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.script_import import parse_script_markdown
from app.contracts.production_film import CompleteFilmNarrationGeneration
from app.director.agent_source_basis import AgentSourceBasis
from app.director.library_citations import validate_library_references
from app.director.story_expression import (
    current_direction_expressions,
    direction_hash,
    expression_sources,
    map_expression_points,
    text_hash,
)
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.story_expression import (
    FILM_EXPRESSION_PLAN,
    DirectionExpressionSnapshot,
    FilmExpressionPlan,
    StoryNarrationLocation,
)

if TYPE_CHECKING:
    from app.director.complete_film_plan import CompleteFilmPlanInput


def freeze_film_expressions(
    film: CompleteFilmPlanInput, direction: DirectionExpressionSnapshot,
) -> FilmExpressionPlan:
    episodes = [parse_script_markdown(episode.story_markdown) for episode in film.episodes]
    points = map_expression_points(film.combined_story, episodes, direction, include_narration=True)
    narrations = {
        (episode.episode_number, generation.key): text_hash(generation.execution.prompt)
        for episode in film.episodes for generation in episode.generations
        if isinstance(generation, CompleteFilmNarrationGeneration)
    }
    if any(
        narrations.get((point.episode_number, point.segment_key)) != point.field_hash
        for point in points if isinstance(point, StoryNarrationLocation)
    ):
        raise ValidationAppError(
            "带出处或标记的旁白必须有同集同段、文本完全一致的已声明旁白生成。",
            details={"code": "FILM_EXPRESSION_NARRATION_UNBOUND"},
        )
    return FilmExpressionPlan(
        profile_id=direction.profile_id, profile_version=direction.profile_version,
        selected_index=direction.selected_index, direction_hash=direction_hash(direction),
        document_hash=text_hash(film.combined_story), points=points,
    )


def read_film_expression_plan(
    data: dict[str, object], film: CompleteFilmPlanInput,
) -> FilmExpressionPlan | None:
    if FILM_EXPRESSION_PLAN not in data:
        return None
    try:
        frozen = FilmExpressionPlan.model_validate(data[FILM_EXPRESSION_PLAN])
    except ValidationError as exc:
        raise ValidationAppError("无法核对成片方案的逐点表达。") from exc
    if frozen != freeze_film_expressions(film, frozen.direction):
        raise ValidationAppError("成片方案的逐点表达与已冻结正文不一致。")
    return frozen


async def require_film_expression_sources(
    session: AsyncSession, *, project: Project, actor: User, frozen: FilmExpressionPlan,
    sources: AgentSourceBasis,
) -> None:
    if (await current_direction_expressions(session, project.id)) != frozen.direction:
        raise ConflictError(
            "已选方向或表达点已变化，请重新预览成片方案。",
            details={"code": "COMPLETE_FILM_INPUT_CHANGED"},
        )
    refs = expression_sources(frozen.direction.points).library_refs
    if any(
        not any(stored.origin_turn_id is not None and stored.same_source(ref)
                for stored in sources.library_refs)
        for ref in refs
    ):
        raise ValidationAppError(
            "请先让导演按现有资料权限读取这些固定出处，再生成成片方案。",
            details={"code": "FILM_EXPRESSION_SOURCE_UNPROVEN"},
        )
    await validate_library_references(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        refs=refs, required_uses=frozenset({"research", "creation"}),
    )
