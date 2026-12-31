"""Read and compare the creative inputs shared by a complete-film plan."""

from collections.abc import Iterable
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.creative_direction import direction_forbidden_phrases
from app.access.models import ProjectCreativeProfile
from app.contracts.production_facts import ProductionRunPort
from app.director.business_flow_models import (
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import DirectorMasterRunPlan
from app.shared.errors import ConflictError

CompleteFilmInputChange = Literal[
    "project_changed", "creative_profile_changed", "story_changed", "edit_fork_changed",
]


async def require_open_film_generation_slot(
    session: AsyncSession, *, project_id: UUID, run_id: UUID, episode_number: int,
    generation_key: str, shot_id: UUID, stage: str, production: ProductionRunPort | None,
) -> None:
    """Active NodeRuns and unresolved submissions occupy their original generation slot."""
    attempt = DirectorBusinessFlowStepAttempt
    rows = list(await session.scalars(select(attempt).where(
        attempt.project_id == project_id,
        attempt.action_key == "complete_film.generate_media",
        or_(
            and_(attempt.receipt_ref["shot_id"].as_string() == str(shot_id),
                 attempt.receipt_ref["stage"].as_string() == stage),
            attempt.input_snapshot["episode_number"].as_integer() == episode_number,
        ),
    ).execution_options(populate_existing=True)))
    candidates = []
    for row in rows:
        facts = row.receipt_ref or {}
        recorded = (facts.get("shot_id"), facts.get("stage"))
        if recorded == (str(shot_id), stage) or (
            None in recorded and (row.unresolved_external or (
                row.supervisor_run_id == run_id
                and row.input_snapshot.get("generation_key") == generation_key
            ))
        ):
            candidates.append(row)
    node_ids = tuple(row.node_run_id for row in candidates if row.node_run_id is not None)
    activity = await production.activity(project_id, node_ids) if production and node_ids else ()
    if any(row.unresolved_external for row in candidates) or any(
        node.occupies_generation_slot for node in activity
    ):
        raise ConflictError(
            "此镜头阶段仍有未结束的原任务，请等待或核对原任务结果。",
            details={"code": "COMPLETE_FILM_GENERATION_SLOT_OCCUPIED", "shot_id": str(shot_id)},
        )
    if set(node_ids) != {node.node_run_id for node in activity}:
        raise ConflictError(
            "无法核对该镜头阶段的原生产任务。",
            details={"code": "COMPLETE_FILM_PRODUCTION_UNAVAILABLE", "shot_id": str(shot_id)},
        )


def complete_film_input_changes(
    current: dict[str, object], expected: object,
) -> list[CompleteFilmInputChange]:
    before = expected if isinstance(expected, dict) else {}
    changes: list[CompleteFilmInputChange] = []
    if current["project"] != before.get("project"):
        changes.append("project_changed")
    if (
        "creative_profile" not in before
        or current["creative_profile"] != before["creative_profile"]
    ):
        changes.append("creative_profile_changed")
    return changes


async def read_complete_film_inputs(
    session: AsyncSession, *, project_id: UUID, project_version: int, lock: bool = False,
) -> dict[str, object]:
    """Lock the profile after the project and run at a write boundary."""
    statement = select(
        ProjectCreativeProfile.id,
        ProjectCreativeProfile.version,
        ProjectCreativeProfile.strategy_snapshot,
    ).where(ProjectCreativeProfile.project_id == project_id)
    if lock:
        statement = statement.with_for_update()
    row = (await session.execute(statement)).one_or_none()
    profile = None
    if row is not None:
        strategy = row.strategy_snapshot or {}
        direction = strategy.get("creative_direction")
        forbidden = direction_forbidden_phrases(strategy)
        profile = {
            "id": str(row.id),
            "version": row.version,
            "direction_hash": sha256(str(direction).encode()).hexdigest()
            if direction is not None else None,
            **({"forbidden_phrases": forbidden} if forbidden else {}),
        }
    return {"project": project_version, "creative_profile": profile}


async def require_complete_film_inputs(
    session: AsyncSession, *, project_id: UUID, project_version: int, expected: object,
) -> None:
    current = await read_complete_film_inputs(
        session, project_id=project_id, project_version=project_version, lock=True,
    )
    if complete_film_input_changes(current, expected):
        raise ConflictError(
            "作品或创作方向已变化，请核对并重新确认方案",
            details={"code": "COMPLETE_FILM_INPUT_CHANGED"},
        )


def story_with_adopted_versions(
    story: dict[str, object], adoptions: Iterable[dict[str, object]],
) -> dict[str, object]:
    versions = dict(cast(dict[str, int], story["shot_versions"]))
    for adoption in adoptions:
        shot_id = str(adoption.get("shot_id"))
        version = adoption.get("shot_version")
        if shot_id in versions and type(version) is int:
            versions[shot_id] = max(versions[shot_id], version)
    return {**story, "shot_versions": versions}


async def require_complete_film_episode_input(
    session: AsyncSession, *, plan: DirectorMasterRunPlan, story: dict[str, object],
) -> None:
    from app.director.complete_film_plan import complete_film_story_matches

    episode_number = story.get("episode_number")
    if type(episode_number) is int:
        attempt = DirectorBusinessFlowStepAttempt
        adoptions = await session.scalars(
            select(attempt.receipt_ref)
            .join(DirectorBusinessFlowStep, DirectorBusinessFlowStep.id == attempt.step_id)
            .where(
                attempt.project_id == plan.project_id,
                attempt.supervisor_run_id == plan.master_run_id,
                attempt.plan_id == plan.id,
                attempt.input_snapshot["episode_number"].as_integer() == episode_number,
                attempt.action_key == "complete_film.adopt_media",
                attempt.status == "succeeded",
                DirectorBusinessFlowStep.status == "succeeded",
            ),
        )
        expected = story_with_adopted_versions(story, (row for row in adoptions if row))
        if await complete_film_story_matches(
            session, project_id=plan.project_id, expected=expected, lock=True,
        ):
            return
    raise ConflictError(
        "本集的剧本或镜头已变化，请核对并重新确认方案",
        details={"code": "COMPLETE_FILM_INPUT_CHANGED"},
    )
