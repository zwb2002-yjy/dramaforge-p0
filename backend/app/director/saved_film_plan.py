"""Compile a compact saved-story plan into the one complete-film contract.

The model chooses the shots, reuse/generation, timing and subtitles. The server
reads the actual adopted story, binds current shots, and prepares exact saved
Workbench commands through the existing batch preview. No generation, asset
adoption or formal story mutation happens during this compilation.
"""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.assets.script_import import parse_script_markdown, serial_draft_parts
from app.contracts.director_shot_batch import (
    MAX_BATCH_SHOTS,
    FrozenShotBatch,
    ShotBatchChoice,
    ShotBatchProposalInput,
)
from app.contracts.film_edit import FilmEditFork
from app.contracts.production_film import CompleteFilmGeneration, CompleteFilmGenerationInput
from app.director.complete_film_plan import (
    CompleteFilmClip,
    CompleteFilmEpisodeInput,
    CompleteFilmPlanInput,
    GeneratedFilmSource,
    latest_film_story_document,
    saved_story_matches,
)
from app.director.master_run_models import DirectorMasterRun
from app.director.turn_models import DirectorTurn
from app.editing.timeline_schema import ClipSource
from app.shared.errors import ConflictError, ValidationAppError

SavedVisualChoice = Literal[
    "reuse_video", "reuse_keyframe", "generate_video", "generate_keyframe",
]


class SavedFilmShotChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    scene_number: int = Field(strict=True, ge=1)
    shot_number: int = Field(strict=True, ge=1)
    expected_version: int = Field(strict=True, ge=1)
    visual: SavedVisualChoice
    subtitle: str
    duration_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    source_in_seconds: float = Field(default=0, ge=0, allow_inf_nan=False)
    source_out_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_static_range(self) -> Self:
        if self.visual in {"reuse_keyframe", "generate_keyframe"} and (
            self.source_in_seconds != 0 or self.source_out_seconds is not None
        ):
            raise ValueError("A static keyframe has a display duration, not a source range.")
        return self


class SavedFilmEpisodeChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    episode_number: int = Field(strict=True, ge=1)
    clips: list[SavedFilmShotChoice] = Field(min_length=1, max_length=120)
    fork_edit_from: FilmEditFork | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def require_unique_clips(self) -> Self:
        if len({(clip.scene_number, clip.shot_number) for clip in self.clips}) != len(self.clips):
            raise ValueError("Choose each saved shot once.")
        return self


class SavedFilmPlanInput(BaseModel):
    """An explicitly subtitle-only initial plan over an already adopted complete story."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    audio_mode: Literal["subtitle_only"]
    episodes: list[SavedFilmEpisodeChoice] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_episodes(self) -> Self:
        if len({item.episode_number for item in self.episodes}) != len(self.episodes):
            raise ValueError("Choose each saved episode once.")
        return self


def _stale() -> ConflictError:
    return ConflictError(
        "已保存的故事、分集或镜头版本不匹配，请核对当前作品后再制定方案。",
        details={"code": "SAVED_FILM_SCOPE_STALE"},
    )


async def compile_saved_film(
    session: AsyncSession,
    *,
    project: Project,
    actor: User,
    run: DirectorMasterRun,
    turn: DirectorTurn,
    selection: SavedFilmPlanInput,
    max_provider_calls: int,
) -> CompleteFilmPlanInput:
    """Resolve saved defaults and exact facts; the normal proposal freezes and admits them."""
    from app.director.shot_batch_plan import prepare_shot_batch_plan

    if (
        run.project_id != project.id
        or run.actor_id != actor.id
        or run.status != "planning"
        or run.current_plan_id is not None
        or run.desired_state != "run"
        or turn.master_run_id != run.id
        or turn.actor_id != actor.id
        or turn.thread_id != run.source_thread_id
    ):
        raise _stale()

    document = await latest_film_story_document(session, project_id=project.id)
    if document is None or document.content_hash != sha256(
        document.raw_text.encode("utf-8")
    ).hexdigest():
        raise _stale()
    parts = tuple(part.strip() for part in serial_draft_parts(document.raw_text))
    scripts = [parse_script_markdown(part) for part in parts]
    numbers = [script.episode_number for script in scripts]
    if numbers != [episode.episode_number for episode in selection.episodes]:
        raise _stale()

    rows = (await session.execute(
        select(Episode.episode_number, Scene.scene_number, Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .join(Episode, Scene.episode_id == Episode.id)
        .where(Shot.project_id == project.id, Episode.project_id == project.id)
        .execution_options(populate_existing=True)
    )).all()
    shots: dict[tuple[int, int, int], Shot] = {}
    for episode_number, scene_number, shot in rows:
        slot = (episode_number, scene_number, shot.shot_number)
        if slot in shots:
            raise _stale()
        shots[slot] = shot
    chosen = {
        (episode.episode_number, clip.scene_number, clip.shot_number)
        for episode in selection.episodes
        for clip in episode.clips
    }
    if chosen != set(shots):
        # This initial saved-story path must cover every formal story shot. The
        # canonical revision path handles a deliberately smaller edit later.
        raise _stale()

    by_stage: dict[Literal["image_keyframe", "video"], list[ShotBatchChoice]] = defaultdict(list)
    for episode in selection.episodes:
        for clip in episode.clips:
            shot = shots[(episode.episode_number, clip.scene_number, clip.shot_number)]
            if shot.version != clip.expected_version:
                raise _stale()
            if clip.visual == "generate_video":
                by_stage["video"].append(
                    ShotBatchChoice(shot_id=shot.id, expected_shot_version=shot.version),
                )
            elif clip.visual == "generate_keyframe":
                by_stage["image_keyframe"].append(
                    ShotBatchChoice(shot_id=shot.id, expected_shot_version=shot.version),
                )
    requested_calls = sum(map(len, by_stage.values()))
    if requested_calls > max_provider_calls:
        raise ValidationAppError(
            "方案中的新增生成超过已声明的次数上限。",
            details={"code": "FLOW_PRODUCTION_LIMIT", "required": requested_calls},
        )

    # The exact saved Workbench compiler already rejects stale choices,
    # existing candidates/in-flight/unknown submissions and unsupported input.
    # It does not dispatch. Splitting into its existing bounded chunks does
    # not alter the single complete-film approval or execution chain.
    generations: dict[tuple[UUID, str], CompleteFilmGeneration] = {}
    for stage, choices in by_stage.items():
        for start in range(0, len(choices), MAX_BATCH_SHOTS):
            chunk = tuple(choices[start:start + MAX_BATCH_SHOTS])
            batch_data = await prepare_shot_batch_plan(
                session, actor=actor, project=project, run=run, turn=turn,
                selection=ShotBatchProposalInput(
                    stage=stage, shots=chunk, max_provider_calls=len(chunk),
                ),
            )
            frozen = FrozenShotBatch.model_validate(batch_data["shot_batch"])
            for entry in frozen.shots:
                key = f"g_{entry.shot_id.hex}"
                generations[(entry.shot_id, stage)] = CompleteFilmGeneration(
                    key=key, shot_id=entry.shot_id,
                    selection_rule="approved_plan_technical_selection_v1",
                    execution=entry.command,
                )

    episodes = []
    for choice, script, part in zip(selection.episodes, scripts, parts, strict=True):
        clips = []
        episode_generations: list[CompleteFilmGenerationInput] = []
        for clip in choice.clips:
            shot = shots[(choice.episode_number, clip.scene_number, clip.shot_number)]
            source: ClipSource | GeneratedFilmSource
            if clip.visual == "reuse_video" and shot.formal_video_artifact_id is not None:
                source = ClipSource(
                    kind="shot_formal", shot_id=shot.id, artifact_id=shot.formal_video_artifact_id,
                )
            elif clip.visual == "reuse_keyframe" and shot.formal_keyframe_artifact_id is not None:
                source = ClipSource(
                    kind="shot_formal_keyframe", shot_id=shot.id,
                    artifact_id=shot.formal_keyframe_artifact_id,
                )
            elif clip.visual in {"generate_video", "generate_keyframe"}:
                stage = "video" if clip.visual == "generate_video" else "image_keyframe"
                command = generations[(shot.id, stage)]
                episode_generations.append(command)
                source = GeneratedFilmSource(kind="generated_media", generation_key=command.key)
            else:
                raise ValidationAppError("所选镜头尚无对应正式素材，不能按复用方案提交。")
            clips.append(CompleteFilmClip(
                source=source, subtitle=clip.subtitle,
                duration_seconds=clip.duration_seconds or float(shot.duration_seconds),
                source_in_seconds=clip.source_in_seconds,
                source_out_seconds=clip.source_out_seconds,
            ))
        episodes.append(CompleteFilmEpisodeInput(
            episode_number=choice.episode_number, title=script.title, story_markdown=part,
            clips=clips, generations=episode_generations, fork_edit_from=choice.fork_edit_from,
        ))
    film = CompleteFilmPlanInput(title=selection.title, episodes=episodes)
    if not saved_story_matches(document, film):
        raise _stale()
    return film
