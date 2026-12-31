"""Compile a compact saved-story plan into the one complete-film contract.

The model chooses the shots, reuse/generation, timing and subtitles. The server
reads the actual adopted story, binds current shots, and prepares exact saved
Workbench commands through the existing batch preview. No generation, asset
adoption or formal story mutation happens during this compilation.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, Shot
from app.assets.script_import import (
    parse_script_markdown,
    script_narration_for_episode,
    serial_draft_parts,
)
from app.contracts.director_model_tools import VoiceCapabilitiesRead
from app.contracts.director_shot_batch import (
    MAX_BATCH_SHOTS,
    FrozenShotBatch,
    ShotBatchChoice,
    ShotBatchProposalInput,
)
from app.contracts.film_edit import FilmEditFork
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmDraftShot,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGeneration,
    CompleteFilmGenerationInput,
    CompleteFilmNarrationExecution,
    CompleteFilmNarrationGeneration,
    FilmGenerationKey,
)
from app.director.agent_source_basis import AgentSourceBasis
from app.director.assistant_models import DirectorToolCall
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
from app.shared.story_provenance import StoryEntityVersion

if TYPE_CHECKING:
    from app.director.turn_sources import TurnSources


SavedVisualChoice = Literal[
    "reuse_video", "reuse_keyframe", "generate_video", "generate_keyframe",
]


class SavedNarrationRead(BaseModel):
    """Only an exact saved segment identity and length, not the source passage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment_key: FilmGenerationKey
    text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    characters: int = Field(ge=1)


async def saved_narration_index(
    session: AsyncSession, *, project_id: UUID, episode_number: int,
) -> tuple[SavedNarrationRead, ...]:
    document = await latest_film_story_document(session, project_id=project_id)
    if document is None or document.content_hash != sha256(
        document.raw_text.encode("utf-8")
    ).hexdigest():
        return ()
    segments = script_narration_for_episode(document.raw_text, episode_number)
    return tuple(SavedNarrationRead(
        segment_key=key, text_hash=sha256(text.encode("utf-8")).hexdigest(),
        characters=len(text),
    ) for key, text in segments.items())


class _SavedVoiceSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    requested_binding_id: UUID
    voice_id: str = Field(min_length=1, max_length=120)
    rate_percent: int = Field(default=0, ge=-30, le=30)


class SavedDialogueSelection(_SavedVoiceSelection):
    kind: Literal["dialogue"]
    speaker_asset_version_id: UUID


class SavedNarrationSelection(_SavedVoiceSelection):
    kind: Literal["narration"]
    segment_key: FilmGenerationKey
    text_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class SavedSilentSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["silent"]


SavedAudioChoice = Annotated[
    SavedDialogueSelection | SavedNarrationSelection | SavedSilentSelection,
    Field(discriminator="kind"),
]


class SavedFilmShotChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    scene_number: int = Field(strict=True, ge=1)
    shot_number: int = Field(strict=True, ge=1)
    expected_version: int = Field(strict=True, ge=1)
    visual: SavedVisualChoice
    subtitle: str
    audio: SavedAudioChoice | None = Field(default=None, exclude_if=lambda value: value is None)
    duration_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    source_in_seconds: float = Field(default=0, ge=0, allow_inf_nan=False)
    source_out_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_static_range(self) -> Self:
        if self.visual in {"reuse_keyframe", "generate_keyframe"} and (
            self.source_in_seconds != 0 or self.source_out_seconds is not None
        ):
            raise ValueError("A static keyframe has a display duration, not a source range.")
        if isinstance(self.audio, SavedNarrationSelection) and (
            self.source_in_seconds != 0 or self.source_out_seconds is not None
        ):
            raise ValueError("Narration needs a fixed clip starting from zero.")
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
        narrations = [
            clip.audio.segment_key for clip in self.clips
            if isinstance(clip.audio, SavedNarrationSelection)
        ]
        if len(set(narrations)) != len(narrations):
            raise ValueError("Choose each saved narration once per episode.")
        return self


class SavedFilmPlanInput(BaseModel):
    """A compact initial plan with explicit audio choices over the adopted story."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    audio_mode: Literal["subtitle_only", "selected_voice"]
    episodes: list[SavedFilmEpisodeChoice] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_episodes(self) -> Self:
        if len({item.episode_number for item in self.episodes}) != len(self.episodes):
            raise ValueError("Choose each saved episode once.")
        choices = [clip.audio for item in self.episodes for clip in item.clips]
        if self.audio_mode == "subtitle_only" and any(choice is not None for choice in choices):
            raise ValueError("Subtitle-only plans cannot contain voice selections.")
        if self.audio_mode == "selected_voice" and (
            any(choice is None for choice in choices)
            or not any(isinstance(choice, (SavedDialogueSelection, SavedNarrationSelection))
                       for choice in choices)
        ):
            raise ValueError("Select dialogue, narration or deliberate silence for every clip.")
        return self


async def require_saved_voice_model_read(
    session: AsyncSession, *, turn: DirectorTurn, project: Project, sources: TurnSources,
) -> None:
    row = await session.scalar(select(DirectorToolCall).where(
        DirectorToolCall.turn_id == turn.id, DirectorToolCall.project_id == project.id,
        DirectorToolCall.tool_name == "voice_capabilities",
        DirectorToolCall.status == "completed",
    ).order_by(DirectorToolCall.step.desc(), DirectorToolCall.id.desc()).limit(1))
    if row is None or row.result.get("ok") is not True:
        raise ValidationAppError(
            "请先核对项目的语音模型及音色。",
            details={"code": "SAVED_FILM_VOICE_MODEL_READ_REQUIRED"},
        )
    await sources.checked_tool_sources(
        session, project=project, turn=turn, name=row.tool_name, call_id=row.call_id,
        receipt=row.result,
    )
    observed = VoiceCapabilitiesRead.model_validate(row.result.get("data"))
    if observed.status == "missing" and observed.reason_code == "VOICE_BINDING_MISSING":
        raise ValidationAppError(
            "项目尚未配置语音模型，无法提交配音方案。",
            details={"code": "VOICE_BINDING_MISSING"},
        )


def remember_saved_voice_request(turn: DirectorTurn, arguments: Mapping[str, object]) -> bool:
    """A tool correction cannot lower an already declared audio requirement."""
    raw = arguments.get("saved_film")
    if (
        isinstance(raw, dict) and raw.get("audio_mode") == "selected_voice"
        and turn.response_summary.get("saved_voice_requested") is not True
    ):
        turn.response_summary = {**turn.response_summary, "saved_voice_requested": True}
        return True
    return False


def preserve_saved_voice_scope(
    turn: DirectorTurn, *, saved: SavedFilmPlanInput | None, complete: CompleteFilmPlanInput | None,
) -> None:
    if turn.response_summary.get("saved_voice_requested") is not True:
        return
    choices: set[str] = set()
    if saved is not None and saved.audio_mode == "selected_voice":
        for episode in saved.episodes:
            for clip in episode.clips:
                if isinstance(clip.audio, SavedDialogueSelection):
                    choices.add(
                        f"dialogue:{episode.episode_number}:{clip.scene_number}:{clip.shot_number}",
                    )
                elif isinstance(clip.audio, SavedNarrationSelection):
                    choices.add(f"narration:{episode.episode_number}:{clip.audio.segment_key}")
    if complete is not None:
        for item in complete.episodes:
            for command in item.generations:
                if isinstance(command, CompleteFilmNarrationGeneration):
                    choices.add(f"narration:{item.episode_number}:{command.key}")
                elif isinstance(command, CompleteFilmDraftGeneration) and (
                    isinstance(command.execution, CompleteFilmDraftVoiceExecution)
                ):
                    choices.add(f"dialogue:{item.episode_number}:{command.draft_shot.slot}")
    prior = turn.response_summary.get("saved_voice_scope", [])
    if not choices or not isinstance(prior, list) or not set(prior).issubset(choices):
        raise ValidationAppError(
            "本轮原配音要求不能自动改为仅字幕或删除原配音片段，请先与用户确认。",
            details={"code": "SAVED_FILM_VOICE_SCOPE_REQUIRED"},
        )
    turn.response_summary = {**turn.response_summary, "saved_voice_scope": sorted(choices)}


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
    source_basis: AgentSourceBasis | None = None,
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
        select(Episode, Scene.scene_number, Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .join(Episode, Scene.episode_id == Episode.id)
        .where(Shot.project_id == project.id, Episode.project_id == project.id)
        .execution_options(populate_existing=True)
    )).all()
    shots: dict[tuple[int, int, int], Shot] = {}
    saved_episodes: dict[int, Episode] = {}
    for episode_row, scene_number, shot in rows:
        saved_episodes[episode_row.episode_number] = episode_row
        slot = (episode_row.episode_number, scene_number, shot.shot_number)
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
    requested_calls = sum(map(len, by_stage.values())) + sum(
        isinstance(clip.audio, (SavedDialogueSelection, SavedNarrationSelection))
        for episode in selection.episodes for clip in episode.clips
    )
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
    voice_members: list[StoryEntityVersion] = []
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
            subtitle = clip.subtitle
            audio_source = None
            if isinstance(clip.audio, (SavedDialogueSelection, SavedNarrationSelection)):
                episode_row = saved_episodes[choice.episode_number]
                voice_members.append(StoryEntityVersion(
                    kind="episode", id=episode_row.id, version=episode_row.version,
                ))
                audio = clip.audio
                if isinstance(audio, SavedDialogueSelection):
                    voice_members.append(StoryEntityVersion(
                        kind="shot", id=shot.id, version=shot.version,
                    ))
                    text = shot.dialogue.strip()
                    if not text:
                        raise ValidationAppError(
                            "当前镜头没有已保存的对白。",
                            details={"code": "SAVED_FILM_DIALOGUE_REQUIRED"},
                        )
                    voice_key = f"v_{shot.id.hex}"
                    speech: CompleteFilmGenerationInput = CompleteFilmDraftGeneration(
                        key=voice_key, selection_rule="approved_plan_technical_selection_v1",
                        draft_shot=CompleteFilmDraftShot(
                            scene_number=clip.scene_number, shot_number=clip.shot_number,
                        ),
                        execution=CompleteFilmDraftVoiceExecution(
                            stage="voice", mode_id="speech", prompt=text,
                            requested_binding_id=audio.requested_binding_id,
                            voice_id=audio.voice_id, rate_percent=audio.rate_percent,
                            speaker_asset_version_id=audio.speaker_asset_version_id,
                        ),
                    )
                else:
                    text = dict(script.narration).get(audio.segment_key, "")
                    if not text or sha256(text.encode("utf-8")).hexdigest() != audio.text_hash:
                        raise _stale()
                    voice_key = audio.segment_key
                    speech = CompleteFilmNarrationGeneration(
                        key=voice_key, selection_rule="approved_plan_technical_selection_v1",
                        execution=CompleteFilmNarrationExecution(
                            stage="voice", mode_id="narration", prompt=text, language="zh-CN",
                            requested_binding_id=audio.requested_binding_id,
                            voice_id=audio.voice_id, rate_percent=audio.rate_percent,
                        ),
                    )
                if subtitle and subtitle != text:
                    raise ValidationAppError(
                        "配音片段字幕须与已保存的对应原文一致。",
                        details={"code": "SAVED_FILM_VOICE_SUBTITLE_MISMATCH"},
                    )
                subtitle = text
                episode_generations.append(speech)
                audio_source = GeneratedFilmSource(kind="generated_media", generation_key=voice_key)
            clips.append(CompleteFilmClip(
                source=source, subtitle=subtitle, audio_source=audio_source,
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
    if voice_members:
        await _require_voice_source_reads(
            session, project=project, actor=actor,
            members=list(dict.fromkeys(voice_members)), basis=source_basis or AgentSourceBasis(),
        )
    return film


async def _require_voice_source_reads(
    session: AsyncSession, *, project: Project, actor: User,
    members: list[StoryEntityVersion], basis: AgentSourceBasis,
) -> None:
    """Compiling saved words server-side cannot remove their protected lineage."""
    from app.director.agent_sources import formal_story_source_basis, read_formal_story_refs

    refs = await read_formal_story_refs(
        session, project=project, actor_id=actor.id, members=members,
    )
    required = await formal_story_source_basis(
        session, project=project, actor_id=actor.id, refs=refs,
    )
    if (
        not set(required.origins).issubset(basis.origins)
        or any(not basis.includes_library_reference(ref) for ref in required.library_refs)
        or not set(required.asset_reads).issubset(basis.asset_reads)
        or not set(required.material_reads).issubset(basis.material_reads)
    ):
        raise ValidationAppError(
            "请先核对配音所用分集和镜头的当前来源。",
            details={"code": "SAVED_FILM_VOICE_SOURCE_READ_REQUIRED"},
        )
