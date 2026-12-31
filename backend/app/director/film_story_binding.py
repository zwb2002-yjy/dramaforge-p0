"""Bind the current story receipt without replacing the adopted story."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    film_story_receipt_matches,
    read_story_receipt,
)
from app.director.master_run_state import state_conflict


async def current_film_story_inputs(
    session: AsyncSession, *, project_id: UUID, film: CompleteFilmPlanInput,
    adopted: dict[str, object] | None,
) -> dict[str, dict[str, object]]:
    if adopted is None:
        return {}
    frozen = cast(dict[str, dict[str, object]], adopted["episodes"])
    current = {}
    for episode in film.episodes:
        number = str(episode.episode_number)
        original = frozen.get(number)
        if original is None:
            continue
        observed = await read_story_receipt(
            session, project_id=project_id,
            episode_id=UUID(str(original["episode_id"])),
            script_id=UUID(str(original["script_document_id"])),
        )
        expected = original
        if observed["shot_versions"] != original["shot_versions"]:
            # A fresh candidate may bind Shots the Owner already changed via the normal
            # versioned Save. It still captures today's exact digest for confirmation.
            expected = {key: value for key, value in original.items()
                        if key != "episode_semantic_hash"}
        if not film_story_receipt_matches(expected, observed, ignore_shot_versions=True):
            raise state_conflict(
                "COMPLETE_FILM_PLAN_STALE", "原剧本、分集或镜头结构已变化，请重新核对",
            )
        current[number] = {**original, **observed}
    return current
