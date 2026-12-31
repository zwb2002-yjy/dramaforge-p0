"""Typed, frozen scope for an explicitly confirmed complete-film plan."""

from __future__ import annotations

from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from typing import TYPE_CHECKING, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.from_artifact_service import read_media_source
from app.assets.models import (
    Episode,
    Scene,
    ScriptDocument,
    Shot,
)
from app.assets.private_edit_media import read_private_edit_media
from app.assets.public_asset_models import ProjectPublicAssetLink
from app.assets.public_assets import PublicAssetService
from app.assets.public_edit_media import read_public_edit_media
from app.assets.script_import import (
    ParsedScene,
    ParsedScript,
    ParsedShot,
    parse_script_markdown,
    script_narration_for_episode,
    script_text_size_error,
    serial_draft_parts,
)
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredFirstFrameBinding,
    DeliveredMediaBinding,
    DeliveredMediaSource,
)
from app.contracts.film_edit import FilmEditFork
from app.contracts.film_story_additions import FilmNewShot, FilmSceneAddition, FilmStoryAddition
from app.contracts.film_story_updates import (
    EpisodeStoryText,
    FilmStoryMember,
    FilmStoryText,
    FilmStoryUpdate,
    SceneStoryText,
    ShotStoryText,
    film_story_text_hash,
)
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_commands import ExecutionBody
from app.contracts.production_film import (
    FORMAL_FILM_REUSE,
    CompleteFilmDraftExecution,
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmGenerationInput,
    CompleteFilmGenerationPreview,
    CompleteFilmNarrationApproval,
    CompleteFilmNarrationGeneration,
    FilmGenerationKey,
    FilmShotTarget,
    ProductionFilmPort,
)
from app.director.complete_film_inputs import CompleteFilmInputChange
from app.director.film_expression_views import FilmExpressionView
from app.editing.timeline_schema import (
    FORMAL_SHOT_SOURCES,
    ClipSource,
    normalize_timeline_for_save,
    observe_clip_audio_source,
)
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import media_execution_hash

if TYPE_CHECKING:
    from app.director.business_flows import BusinessFlowDefinition


SCHEMA_VERSION = "complete_film_plan_v1"
STORY_DEFINITION = "complete_film_story_v1"
MEDIA_DEFINITION = "complete_film_media_v1"
EPISODE_DEFINITION = "complete_film_episode_v1"
COMPLETE_FILM_DEFINITIONS = frozenset({STORY_DEFINITION, MEDIA_DEFINITION, EPISODE_DEFINITION})
STORY_FLOW_KEY = "complete_film.story"
FilmStepKey = Literal[
    "apply_story", "generate_media", "adopt_media", "save_edit", "queue_export", "deliver"
]
FilmReceipts = dict[str, dict[str, dict[str, object]]]
COMPLETION = [{"rule_id": "business_flow_completed_v1"}]


class GeneratedFilmSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["generated_media"]
    generation_key: FilmGenerationKey


def film_generation_dependencies(generation: CompleteFilmGenerationInput) -> tuple[str, ...]:
    if (
        isinstance(generation, CompleteFilmDraftGeneration) and generation.first_frame
        and generation.first_frame.source == "approved_plan_formal_keyframe"
    ):
        return tuple(dict.fromkeys((*generation.after, generation.first_frame.generation_key)))
    return tuple(generation.after)


class CompleteFilmClip(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source: ClipSource | GeneratedFilmSource | DeliveredMediaSource
    duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    source_in_seconds: float = Field(default=0, ge=0, allow_inf_nan=False)
    source_out_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    subtitle: str = ""
    audio_source: ClipSource | GeneratedFilmSource | DeliveredMediaSource | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_source_and_range(self) -> Self:
        for source, audio in ((self.source, False), (self.audio_source, True)):
            if isinstance(source, ClipSource) and not (
                (not audio and source.kind in FORMAL_SHOT_SOURCES
                 and source.shot_id and source.artifact_id)
                or (source.kind == "public_material" and source.publication_id
                    and source.publication_item_id and source.public_asset_link_id)
                or (source.kind == "asset_version" and source.asset_id
                    and source.asset_version_id and source.asset_version_reference_id)
            ):
                raise ValueError("请选用确切且已许可的公开素材、项目素材或同集正式画面。")
        if self.source_out_seconds is not None and (
            self.source_out_seconds - self.source_in_seconds < self.duration_seconds - 0.001
        ):
            raise ValueError("The clip duration cannot exceed its source range.")
        return self


class CompleteFilmEpisodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    episode_number: int = Field(strict=True, ge=1, le=2147483647)
    title: str = Field(min_length=1, max_length=200)
    story_markdown: str = Field(min_length=1)
    clips: list[CompleteFilmClip] = Field(min_length=1)
    generations: list[CompleteFilmGenerationInput] = Field(default_factory=list)
    fork_edit_from: FilmEditFork | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_generation_graph(self) -> Self:
        commands = {generation.key: generation for generation in self.generations}
        keys = set(commands)
        targets = {
            (
                str(generation.shot_id) if isinstance(generation, CompleteFilmGeneration)
                else generation.draft_shot.slot
                if isinstance(generation, CompleteFilmDraftGeneration)
                else f"narration:{generation.key}",
                generation.execution.stage,
            )
            for generation in self.generations
        }
        used = set()
        for clip in self.clips:
            for reference, audio in ((clip.source, False), (clip.audio_source, True)):
                if not isinstance(reference, GeneratedFilmSource):
                    continue
                command = commands.get(reference.generation_key)
                if command is None or (command.execution.stage == "voice") != audio:
                    raise ValueError("生成来源必须绑定同集的对应画面或配音生成槽。")
                if audio and clip.subtitle and clip.subtitle != command.execution.prompt:
                    raise ValueError("配音片段的字幕须与已批准的对白一致。")
                used.add(reference.generation_key)
        narrations = [item for item in self.generations
                      if isinstance(item, CompleteFilmNarrationGeneration)]
        if narrations:
            try:
                draft = parse_script_markdown(self.story_markdown)
            except ValidationAppError as exc:
                raise ValueError("旁白须写入有效分集的正式剧本草稿。") from exc
            passages = dict(draft.narration)
            for narration in narrations:
                if passages.get(narration.key) != narration.execution.prompt:
                    raise ValueError("旁白文本须与本集剧本中同编号的旁白段完全一致。")
                film_narration_approval(self, narration)
        for command in self.generations:
            if not isinstance(command, CompleteFilmDraftGeneration) or command.first_frame is None:
                continue
            if command.first_frame.source == "delivered_plan_formal_keyframe":
                if (command.draft_shot.slot, "image_keyframe") in targets:
                    raise ValueError("同次新关键帧不能覆盖已引用原作首帧。")
                continue
            source = commands.get(command.first_frame.generation_key)
            if (
                not isinstance(source, CompleteFilmDraftGeneration)
                or source.execution.stage != "image_keyframe"
                or source.draft_shot != command.draft_shot
            ):
                raise ValueError("首帧必须来自本集同一镜头的关键帧生成槽。")
            used.add(source.key)
        if keys != used or len(keys) != len(self.generations) or len(targets) != len(keys):
            raise ValueError("生成槽必须绑定同集的唯一镜头阶段，并供成片或其首帧使用。")
        if any(
            isinstance(command, CompleteFilmDraftGeneration)
            and command.execution.stage == "video"
            and command.first_frame is None
            and (command.draft_shot.slot, "image_keyframe") in targets
            for command in self.generations
        ):
            raise ValueError("同镜头的关键帧和视频必须通过显式的首帧来源关联。")
        prerequisites = {
            command.key: set(film_generation_dependencies(command)) for command in self.generations
        }
        if any(predecessors - keys for predecessors in prerequisites.values()) or any(
            len(command.after) != len(set(command.after)) for command in self.generations
        ):
            raise ValueError("前驱必须指向本集已声明的生成槽。")
        try:
            tuple(TopologicalSorter(prerequisites).static_order())
        except CycleError as exc:
            raise ValueError("生成槽前驱不能形成循环。") from exc
        return self

    @property
    def expects_subtitles(self) -> bool:
        return any(clip.subtitle.strip() for clip in self.clips)


def film_narration_approval(
    episode: CompleteFilmEpisodeInput, command: CompleteFilmNarrationGeneration,
) -> CompleteFilmNarrationApproval:
    matches = [
        (index, clip) for index, clip in enumerate(episode.clips, 1)
        if isinstance(clip.audio_source, GeneratedFilmSource)
        and clip.audio_source.generation_key == command.key
    ]
    if len(matches) != 1:
        raise ValueError("每条独立旁白须绑定本集唯一的成片片段。")
    ordinal, clip = matches[0]
    if clip.subtitle != command.execution.prompt:
        raise ValueError("独立旁白的字幕须与批准的原文完全一致。")
    if clip.source_in_seconds != 0 or clip.source_out_seconds is not None:
        raise ValueError("独立旁白首版须从固定片段起点播放，不支持截取或移动。")
    return CompleteFilmNarrationApproval(
        episode_number=episode.episode_number, segment_key=command.key,
        text_hash=sha256(command.execution.prompt.encode("utf-8")).hexdigest(),
        language=command.execution.language, clip_ordinal=ordinal,
        clip_duration_seconds=clip.duration_seconds,
    )


class CompleteFilmPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    episodes: list[CompleteFilmEpisodeInput] = Field(min_length=1)
    story_updates: list[FilmStoryUpdate] = Field(default_factory=list)
    story_additions: list[FilmStoryAddition] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def unique_episode_scope(self) -> Self:
        if len({episode.episode_number for episode in self.episodes}) != len(self.episodes):
            raise ValueError("计划不能重复指定同一集。")
        story_targets = {update.before.entity_id for update in self.story_updates}
        if len(story_targets) != len(self.story_updates):
            raise ValueError("正式故事的同一对象只能修改一次。")
        if size_error := script_text_size_error(self.combined_story):
            raise ValueError(size_error)
        return self

    @property
    def combined_story(self) -> str:
        return "\n\n".join(episode.story_markdown for episode in self.episodes)


class CompleteFilmSourceFact(BaseModel):
    clip_id: str
    role: Literal["visual", "audio"]
    artifact_id: UUID
    artifact_hash: str
    media_kind: Literal["image", "video", "audio"]
    display_name: str
    width: int | None = None
    height: int | None = None
    source_revisions: dict[UUID, UUID] = Field(default_factory=dict)
    source_link_version: int | None = None
    publication_revision: int | None = None


class CompleteFilmReviewTarget(BaseModel):
    shot_id: UUID
    artifact_id: UUID
    stage: Literal["image_keyframe", "video"]
    review_node_run_id: UUID | None = None
    reason: str


class CompleteFilmStepPreview(BaseModel):
    key: FilmStepKey
    instance_id: UUID | None = None
    flow_key: str
    episode_number: int | None = None
    generation_key: FilmGenerationKey | None = None
    status: str
    wait_reason: str | None = None
    retryable: bool = False
    receipt: dict[str, object] | None = None
    review_target: CompleteFilmReviewTarget | None = None


class CompleteFilmChanges(BaseModel):
    story: Literal["create", "retain", "update"]
    editing: Literal["create", "replace", "retain"]
    prior_story: dict[str, object] | None = None
    prior_edit: dict[str, object] | None = None


class CompleteFilmRenderFrame(BaseModel):
    width: int
    height: int
    aspect_ratio: str


class FilmStoryUpdatePreview(FilmStoryUpdate):
    episode_number: int
    scene_number: int | None = None
    shot_number: int | None = None
    before_text: FilmStoryText


class CompleteFilmEpisodePreview(CompleteFilmEpisodeInput):
    outputs: tuple[Literal["mp4"]] | tuple[Literal["mp4"], Literal["srt"]]
    source_facts: list[CompleteFilmSourceFact]
    generation_facts: dict[str, CompleteFilmGenerationPreview]
    render_frame: CompleteFilmRenderFrame | None = None
    changes: CompleteFilmChanges
    steps: list[CompleteFilmStepPreview]
    story_updates: list[FilmStoryUpdatePreview]
    retained_delivery: DeliveredEpisodeEvidence | None = None
    story_additions: list[FilmStoryAddition] = Field(default_factory=list)
    expression_evidence: list[FilmExpressionView] = Field(default_factory=list)


class CompleteFilmPreview(BaseModel):
    title: str
    episodes: list[CompleteFilmEpisodePreview]
    story_step: CompleteFilmStepPreview
    max_provider_calls: int
    new_provider_calls: int
    input_stale_reasons: list[CompleteFilmInputChange]


def complete_film_definitions() -> tuple[BusinessFlowDefinition, ...]:
    from app.director.business_flows import BusinessFlowDefinition, FlowStepSpec

    groups = {
        STORY_DEFINITION: (
            FlowStepSpec(
                "apply_story", "complete_film.apply_story", "apply", domain_receipt="complete_film"
            ),
        ),
        MEDIA_DEFINITION: (
            FlowStepSpec(
                "generate_media",
                "complete_film.generate_media",
                "production",
                input_keys=("episode_number", "generation_key"),
                domain_receipt="complete_film",
            ),
            FlowStepSpec(
                "adopt_media",
                "complete_film.adopt_media",
                "review",
                dependencies=("generate_media",),
                input_keys=("episode_number", "generation_key"),
                domain_receipt="complete_film",
            ),
        ),
        EPISODE_DEFINITION: (
            FlowStepSpec(
                "save_edit",
                "complete_film.save_edit",
                "apply",
                input_keys=("episode_number",),
                domain_receipt="complete_film",
            ),
            FlowStepSpec(
                "queue_export",
                "complete_film.queue_export",
                "apply",
                dependencies=("save_edit",),
                input_keys=("episode_number",),
                domain_receipt="complete_film",
            ),
            FlowStepSpec(
                "deliver",
                "complete_film.deliver",
                "review",
                dependencies=("queue_export",),
                input_keys=("episode_number",),
                domain_receipt="complete_film",
            ),
        ),
    }
    return tuple(
        BusinessFlowDefinition(
            flow_key=key,
            definition_key=key,
            definition_version="1",
            state_schema_version="business-flow-state-v1",
            scope_type="project",
            steps=steps,
            completion_rule_ids=("all_required_steps_succeeded", "no_unresolved_external"),
            resume_rule_id="retain_completed_steps",
            graph_entrypoint=key,
        )
        for key, steps in groups.items()
    )


def film_media_key(episode_number: int, generation_key: str) -> str:
    return f"complete_film.media.{episode_number}.{generation_key}"


def film_episode_key(episode_number: int) -> str:
    return f"complete_film.episode.{episode_number}"


def complete_film_workflows(
    project_id: UUID,
    film: CompleteFilmPlanInput,
    *,
    retained_episodes: frozenset[int] = frozenset(),
) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
    from app.director.business_flows import project_flow

    definitions = {item.definition_key: item for item in complete_film_definitions()}
    flows = [
        {**project_flow(definitions[STORY_DEFINITION], project_id, {}), "flow_key": STORY_FLOW_KEY}
    ]
    dependencies: list[dict[str, str]] = []
    for episode in film.episodes:
        number = episode.episode_number
        if number in retained_episodes:
            continue
        delivery_key = film_episode_key(number)
        for generation in episode.generations:
            key = film_media_key(number, generation.key)
            flows.append(
                {
                    **project_flow(
                        definitions[MEDIA_DEFINITION],
                        project_id,
                        {
                            "episode_number": number,
                            "generation_key": generation.key,
                        },
                    ),
                    "flow_key": key,
                }
            )
            dependencies.append({"before": STORY_FLOW_KEY, "after": key})
            dependencies.extend(
                {"before": film_media_key(number, previous), "after": key}
                for previous in film_generation_dependencies(generation)
            )
            dependencies.append({"before": key, "after": delivery_key})
        flows.append(
            {
                **project_flow(
                    definitions[EPISODE_DEFINITION],
                    project_id,
                    {
                        "episode_number": number,
                    },
                ),
                "flow_key": delivery_key,
            }
        )
        dependencies.append({"before": STORY_FLOW_KEY, "after": delivery_key})
    return flows, dependencies


async def require_empty_story(session: AsyncSession, project_id: UUID) -> None:
    for model in (ScriptDocument, Episode, Shot):
        if await session.scalar(select(model.id).where(model.project_id == project_id).limit(1)):
            raise ConflictError(
                "项目已有正式内容，不能用成片计划直接覆盖。",
                details={"code": "COMPLETE_FILM_STORY_EXISTS"},
            )


async def freeze_timeline(
    session: AsyncSession,
    *,
    project_id: UUID,
    actor: User,
    film: CompleteFilmEpisodeInput,
    production: ProductionFilmPort | None = None,
    delivered_media: dict[str, DeliveredMediaBinding] | None = None,
    previous_timeline: dict[str, object] | None = None,
) -> dict[str, object]:
    """Use the canonical timeline verifier and freeze exact export-eligible sources."""
    fixed = [
        (index, clip)
        for index, clip in enumerate(film.clips, 1)
        if not isinstance(clip.source, GeneratedFilmSource)
    ]
    delivered_audio = {}
    for index, clip in enumerate(film.clips, 1):
        if not isinstance(clip.audio_source, DeliveredMediaSource):
            continue
        binding = (delivered_media or {}).get(clip.audio_source.generation_key)
        if binding is None or binding.source_kind not in {"shot_voice", "episode_narration"}:
            raise ValidationAppError("音轨没有绑定原作配音回执。")
        delivered_audio_media = await read_media_source(session, artifact_id=binding.artifact_id)
        if delivered_audio_media is None or delivered_audio_media.project_id != project_id or (
            delivered_audio_media.artifact_type != "audio"
            or delivered_audio_media.content_hash != binding.artifact_hash
            or delivered_audio_media.storage_state != "available"
        ):
            raise ValidationAppError("原作配音已无法核对。")
        delivered_audio[index] = {
            "audio_id": str(binding.artifact_id),
            "audio_selection_snapshot": {
                "artifact_id": str(binding.artifact_id), "artifact_hash": binding.artifact_hash,
                "media_kind": "audio", "display_name": "原作配音",
            },
        }
    sources = {}
    for index, clip in fixed:
        source = clip.source
        if isinstance(source, DeliveredMediaSource):
            binding = (delivered_media or {}).get(source.generation_key)
            if binding is None:
                raise ValidationAppError("成片片段没有绑定原作正式素材。")
            match binding.source_kind:
                case "shot_formal" | "shot_formal_keyframe" as visual_kind:
                    source = ClipSource(
                        kind=visual_kind, shot_id=binding.shot_id, artifact_id=binding.artifact_id,
                    )
                case _:
                    raise ValidationAppError("画面不能使用原作配音来源。")
        sources[index] = source
    draft: dict[str, object] = {
        "schema_version": 2,
        "clips": [
            {
                **clip.model_dump(mode="json", exclude_none=True),
                **({"audio_source": None}
                   if isinstance(clip.audio_source, (GeneratedFilmSource, DeliveredMediaSource))
                   else {}),
                **({"audio_id": delivered_audio[index]["audio_id"]}
                   if index in delivered_audio else {}),
                "source": sources[index].model_dump(mode="json", exclude_none=True),
                "id": f"film-clip-{index}",
                "order": contiguous_order,
                "subtitle_enabled": bool(clip.subtitle),
            }
            for contiguous_order, (index, clip) in enumerate(fixed, 1)
        ],
        "metadata": {},
    }
    episode_id = None
    if any(isinstance(clip.source, ClipSource) and clip.source.kind in FORMAL_SHOT_SOURCES
           for _, clip in fixed):
        episode_id = await session.scalar(select(Episode.id).where(
            Episode.project_id == project_id, Episode.episode_number == film.episode_number,
        ))
        if episode_id is None:
            raise ValidationAppError("正式画面必须与已保存的同一集绑定。")
    timeline = await normalize_timeline_for_save(
        session, project_id=project_id, episode_id=episode_id, timeline=draft,
        previous_timeline=previous_timeline,
    )
    frozen = cast(list[dict[str, object]], timeline["clips"])
    for frozen_clip in frozen:
        if isinstance(audio := frozen_clip.get("audio_selection_snapshot"), dict):
            audio.pop("confirmed_at", None)
            audio["display_name"] = "已选音轨"
    for (index, intent), frozen_clip in zip(fixed, frozen, strict=True):
        frozen_clip["order"] = index
        if index in delivered_audio:
            frozen_clip.update(delivered_audio[index])
        if isinstance(intent.audio_source, GeneratedFilmSource):
            frozen_clip["audio_source"] = intent.audio_source.model_dump(mode="json")
        source = intent.source
        observed = cast(dict[str, object], frozen_clip["selection_snapshot"])
        if isinstance(source, DeliveredMediaSource):
            binding = (delivered_media or {})[source.generation_key]
            original = await read_media_source(session, artifact_id=binding.artifact_id)
            if (observed["artifact_id"], observed["artifact_hash"]) != (
                str(binding.artifact_id), binding.artifact_hash,
            ) or original is None or original.project_id != project_id:
                raise ConflictError(
                    "原作正式素材已变化。", details={"code": "DELIVERED_FILM_INPUT_STALE"},
                )
            if original.artifact_type == "video":
                playable = original.duration_seconds
                if playable is None or max(
                    intent.source_out_seconds or 0,
                    intent.source_in_seconds + intent.duration_seconds,
                ) > playable + 0.001:
                    raise ValidationAppError("片段超出原作视频的可用范围。")
            elif intent.source_in_seconds != 0 or intent.source_out_seconds is not None:
                raise ValidationAppError("静态图片片段只能指定显示时长。")
            observed["display_name"] = "原作正式素材"
            observed.pop("confirmed_at", None)
            continue
        assert isinstance(source, ClipSource)
        if source.kind in FORMAL_SHOT_SOURCES:
            assert episode_id is not None and source.shot_id and source.artifact_id
            is_keyframe = source.kind == "shot_formal_keyframe"
            reused = await require_film_production(production).observe_formal_source(
                project_id=project_id, episode_id=episode_id,
                shot_id=source.shot_id, artifact_id=source.artifact_id, keyframe=is_keyframe,
            )
            if (observed["artifact_id"], observed["artifact_hash"]) != (
                str(source.artifact_id), reused.artifact_hash,
            ):
                raise ConflictError(
                    "所选正式画面已变更。", details={"code": "COMPLETE_FILM_PLAN_STALE"},
                )
            if not is_keyframe and (
                reused.duration_seconds is None or max(
                    intent.source_out_seconds or 0,
                    intent.source_in_seconds + intent.duration_seconds,
                ) > reused.duration_seconds + 0.001
            ):
                raise ValidationAppError("方案片段超出正式视频的可用范围。")
            observed.update({
                FORMAL_FILM_REUSE: reused.selection.model_dump(mode="json"),
                "display_name": "已定版画面" if is_keyframe else "已定版视频",
                "source_revisions": {
                    str(subject): str(revision)
                    for subject, revision in reused.source_revisions.items()
                },
            })
            observed.pop("confirmed_at", None)
            continue
        if source.kind == "public_material":
            assert (
                source.public_asset_link_id and source.publication_id and source.publication_item_id
            )
            media = await read_public_edit_media(
                session,
                project_id=project_id,
                link_id=source.public_asset_link_id,
                publication_id=source.publication_id,
                item_id=source.publication_item_id,
                purpose="export",
            )
            link = await session.scalar(
                select(ProjectPublicAssetLink)
                .where(
                    ProjectPublicAssetLink.id == source.public_asset_link_id,
                    ProjectPublicAssetLink.project_id == project_id,
                    ProjectPublicAssetLink.publication_id == source.publication_id,
                    ProjectPublicAssetLink.detached_at.is_(None),
                )
                .with_for_update(read=True)
            )
            if link is None or media is None:
                raise ValidationAppError("所选公开素材无法用于成片导出。")
            publication = await PublicAssetService(session, actor=actor).read(source.publication_id)
            item = next(
                (entry for entry in publication.items if entry.id == source.publication_item_id),
                None,
            )
            if item is None:
                raise ValidationAppError("所选公开素材已公开的媒体记录不可用。")
            observed.update(
                display_name=link.local_label.strip() or publication.safe_name,
                width=item.width,
                height=item.height,
                source_link_version=link.version,
                publication_revision=publication.revision,
            )
        else:
            assert source.asset_version_reference_id
            member = await read_private_edit_media(
                session,
                project_id=project_id,
                reference_id=source.asset_version_reference_id,
                asset_id=source.asset_id,
                version_id=source.asset_version_id,
                media_kinds=("video", "image"),
                purpose="export",
                saved_artifact_id=UUID(str(observed["artifact_id"])),
                saved_hash=str(observed["artifact_hash"]),
            )
            media = member.artifact
            assert source.asset_id is not None and source.asset_version_id is not None
            display = await require_film_production(production).describe_private_source(
                project_id=project_id, asset_id=source.asset_id,
                asset_version_id=source.asset_version_id,
                reference_id=source.asset_version_reference_id, artifact_id=media.id,
            )
            observed.update(
                display_name=display.display_name, width=display.width, height=display.height,
            )
            observed["source_revisions"] = {
                str(subject): str(revision) for subject, revision in member.revisions.items()
            }
        if (
            media is None
            or str(media.id) != observed["artifact_id"]
            or (media.content_hash != observed["artifact_hash"])
        ):
            raise ValidationAppError("所选素材无法用于成片导出。")
        if media.artifact_type == "video" and (
            media.duration_seconds is None
            or max(
                intent.source_out_seconds or 0,
                intent.source_in_seconds + intent.duration_seconds,
            )
            > float(media.duration_seconds) + 0.001
        ):
            raise ValidationAppError("方案片段超出视频的可用范围。")
        observed.pop("confirmed_at", None)
    for index, clip_intent in enumerate(film.clips, 1):
        if isinstance(clip_intent.source, GeneratedFilmSource):
            audio = {}
            if isinstance(clip_intent.audio_source, ClipSource):
                audio = {"audio_selection_snapshot": {
                    **await observe_clip_audio_source(
                        session, project_id=project_id, source=clip_intent.audio_source,
                        clip_id=f"film-clip-{index}", previous_timeline=previous_timeline,
                    ),
                    "display_name": "已选音轨",
                }}
            frozen.insert(
                index - 1,
                {
                    **clip_intent.model_dump(mode="json", exclude_none=True),
                    "id": f"film-clip-{index}",
                    "order": index,
                    "subtitle_enabled": bool(clip_intent.subtitle),
                    **audio,
                    **delivered_audio.get(index, {}),
                },
            )
            if index in delivered_audio:
                frozen[index - 1].pop("audio_source", None)
    return timeline


@dataclass(frozen=True)
class FilmStoryState:
    member: FilmStoryMember
    text: FilmStoryText
    episode_number: int
    scene_number: int | None = None
    shot_number: int | None = None


async def read_film_story_members(
    session: AsyncSession, *, project_id: UUID, episode_id: UUID, lock: bool,
) -> list[FilmStoryState]:
    episodes = select(Episode).where(Episode.id == episode_id, Episode.project_id == project_id)
    scenes = select(Scene).where(Scene.episode_id == episode_id).order_by(Scene.scene_number)
    shots = (select(Shot).join(Scene, Scene.id == Shot.scene_id)
             .where(Shot.project_id == project_id, Scene.episode_id == episode_id)
             .order_by(Scene.scene_number, Shot.shot_number))
    if lock:
        episodes = episodes.with_for_update(read=True)
        scenes = scenes.with_for_update(read=True)
        shots = shots.with_for_update(read=True, of=Shot)
    episode = await session.scalar(episodes.execution_options(populate_existing=True))
    if episode is None:
        raise _story_stale()
    scene_rows = list(await session.scalars(scenes.execution_options(populate_existing=True)))
    shot_rows = list(await session.scalars(shots.execution_options(populate_existing=True)))
    numbers = {row.id: row.scene_number for row in scene_rows}
    episode_text = EpisodeStoryText(kind="episode", title=episode.title, synopsis=episode.synopsis)
    members = [FilmStoryState(
        FilmStoryMember(kind="episode", episode_id=episode.id, version=episode.version,
                        text_hash=film_story_text_hash(episode_text)),
        episode_text, episode.episode_number,
    )]
    for scene in scene_rows:
        scene_text = SceneStoryText(kind="scene", synopsis=scene.synopsis)
        members.append(FilmStoryState(
            FilmStoryMember(kind="scene", episode_id=episode.id, scene_id=scene.id,
                            version=scene.version, text_hash=film_story_text_hash(scene_text)),
            scene_text, episode.episode_number, scene.scene_number,
        ))
    for shot in shot_rows:
        shot_text = ShotStoryText(
            kind="shot", visual_description=shot.visual_description, dialogue=shot.dialogue,
            image_prompt=shot.image_prompt, video_prompt=shot.video_prompt,
        )
        members.append(FilmStoryState(
            FilmStoryMember(kind="shot", episode_id=episode.id, scene_id=shot.scene_id,
                            shot_id=shot.id, version=shot.version,
                            text_hash=film_story_text_hash(shot_text)),
            shot_text, episode.episode_number, numbers[shot.scene_id], shot.shot_number,
        ))
    return members


def _story_stale() -> ConflictError:
    return ConflictError("方案中的剧本或分集已变更。", details={"code": "COMPLETE_FILM_PLAN_STALE"})


def film_story_receipt_matches(
    expected: dict[str, object], actual: dict[str, object], *, ignore_shot_versions: bool = False,
) -> bool:
    if expected.get("narration_segments") != actual.get("narration_segments"):
        return False
    return all(
        expected.get(key) == value for key, value in actual.items()
        if not (ignore_shot_versions and key == "shot_versions")
        and not (key == "episode_semantic_hash" and key not in expected)
    )


def film_story_document(story: dict[str, object]) -> dict[str, object]:
    if isinstance(document := story.get("document"), dict):
        return dict(document)
    episodes = cast(dict[str, dict[str, object]], story["episodes"])
    identities = {
        (str(episode["script_document_id"]), int(str(episode["script_version"])),
         str(episode["story_hash"]))
        for episode in episodes.values()
    }
    if len(identities) != 1:
        raise _story_stale()
    identity, version, digest = identities.pop()
    return {"script_document_id": identity, "script_version": version, "story_hash": digest}


async def require_film_story_updates(
    session: AsyncSession, *, project_id: UUID, film: CompleteFilmPlanInput,
    story_before: dict[str, object], lock: bool = True,
) -> list[FilmStoryUpdatePreview]:
    """At confirmation and Apply, check the real original members and document."""
    episodes = cast(dict[str, dict[str, object]], story_before["episodes"])
    document = film_story_document(story_before)
    script = await session.scalar(select(ScriptDocument).where(
        ScriptDocument.id == UUID(str(document["script_document_id"])),
        ScriptDocument.project_id == project_id,
    ).execution_options(populate_existing=True))
    if script is None or script.version != document["script_version"] or (
        script.content_hash != document["story_hash"]
        or sha256(script.raw_text.encode()).hexdigest() != script.content_hash
    ):
        raise _story_stale()
    current_script_id = await session.scalar(select(ScriptDocument.id).where(
        ScriptDocument.project_id == project_id,
    ).order_by(ScriptDocument.created_at.desc(), ScriptDocument.id.desc()).limit(1))
    if current_script_id != script.id:
        raise _story_stale()
    states: dict[UUID, FilmStoryState] = {}
    ids = {update.before.episode_id for update in film.story_updates}
    for episode in episodes.values():
        episode_id = UUID(str(episode["episode_id"]))
        if episode_id in ids:
            for state in await read_film_story_members(
                session, project_id=project_id, episode_id=episode_id, lock=lock,
            ):
                states[state.member.entity_id] = state
    previews = []
    for update in film.story_updates:
        actual = states.get(update.before.entity_id)
        if actual is None or actual.member != update.before:
            raise _story_stale()
        if (
            isinstance(update.after, EpisodeStoryText) and isinstance(actual.text, EpisodeStoryText)
            and update.after.title != actual.text.title and not (update.after.title or "").strip()
        ):
            raise ValidationAppError("正式剧本文档需要保留分集标题。")
        previews.append(FilmStoryUpdatePreview(
            before=update.before, after=update.after, before_text=actual.text,
            episode_number=actual.episode_number, scene_number=actual.scene_number,
            shot_number=actual.shot_number,
        ))
    return previews


def film_added_shot(
    additions: list[FilmStoryAddition] | tuple[FilmStoryAddition, ...],
    *, episode_id: UUID, scene_number: int, shot_number: int,
) -> FilmNewShot | None:
    for addition in additions:
        if addition.parent.episode_id != episode_id or addition.scene_number != scene_number:
            continue
        shots = addition.shots if isinstance(addition, FilmSceneAddition) else [addition.shot]
        if found := next((shot for shot in shots if shot.shot_number == shot_number), None):
            return found
    return None


async def require_film_story_additions(
    session: AsyncSession, *, project_id: UUID, film: CompleteFilmPlanInput,
    story_before: dict[str, object], lock: bool = True,
) -> None:
    """An approved new row must still have its exact old parent and an empty slot."""
    if not film.story_additions:
        return
    episodes = cast(dict[str, dict[str, object]], story_before["episodes"])
    selected = {UUID(str(item["episode_id"])) for item in episodes.values()}
    targets = {item.parent.episode_id for item in film.story_additions}
    if targets - selected:
        raise _story_stale()
    total_shots = sum(
        len(item.shots) if isinstance(item, FilmSceneAddition) else 1
        for item in film.story_additions
    )
    if total_shots > 24:
        raise ValidationAppError("单次制作计划最多新增 24 个镜头。")
    for episode_id in sorted(targets):
        rows = await read_film_story_members(
            session, project_id=project_id, episode_id=episode_id, lock=lock,
        )
        members = {row.member.entity_id: row for row in rows}
        occupied = {(row.scene_number, row.shot_number) for row in rows}
        for addition in film.story_additions:
            if addition.parent.episode_id != episode_id:
                continue
            original = members.get(addition.parent.entity_id)
            if (original is None or original.member != addition.parent
                    or original.episode_number != addition.episode_number):
                raise _story_stale()
            slot: tuple[int, int | None]
            if isinstance(addition, FilmSceneAddition):
                slot = (addition.scene_number, None)
            else:
                if original.scene_number != addition.scene_number:
                    raise _story_stale()
                slot = (addition.scene_number, addition.shot.shot_number)
            if slot in occupied:
                raise _story_stale()
            occupied.add(slot)


def _added_draft_shot(shot: FilmNewShot) -> ParsedShot:
    return ParsedShot(
        shot_number=shot.shot_number, shot_type=shot.shot_type, visual=shot.text.visual_description,
        dialogue=shot.text.dialogue, camera_move=shot.camera_move,
        duration_seconds=shot.duration_seconds,
    )


def _render_film_episode(draft: ParsedScript) -> str:
    lines = [
        f"# Episode {draft.episode_number} — {draft.title}", draft.synopsis,
        *(f"旁白[{key}]：{passage}" for key, passage in draft.narration),
    ]
    for scene in draft.scenes:
        lines.extend([
            f"## Scene {scene.scene_number} — {scene.location_name} / {scene.time_of_day}",
            scene.synopsis,
        ])
        for shot in scene.shots:
            lines.extend([
                f"### Shot {shot.shot_number} — {shot.shot_type}",
                f"Visual: {shot.visual}", f"Dialogue: {shot.dialogue}",
                f"Camera: {shot.camera_move}", f"Duration: {shot.duration_seconds}",
            ])
    markdown = "\n".join(line for line in lines if line).strip()
    if parse_script_markdown(markdown) != draft:
        raise ValidationAppError("修改后的正文不能按现有剧本格式保存，请核对文本与段落范围。")
    return markdown


async def freeze_film_story_draft(
    session: AsyncSession, *, project_id: UUID, film: CompleteFilmPlanInput,
    previous: CompleteFilmPlanInput, story_before: dict[str, object],
) -> CompleteFilmPlanInput:
    """Project only explicitly updated fields onto the original fixed script structure."""
    frozen = cast(dict[str, dict[str, object]], story_before["episodes"])
    if [item.episode_number for item in film.episodes] != [
        item.episode_number for item in previous.episodes
    ]:
        raise ValidationAppError("已采用的分集不能增删或重新排序。")
    updates = {item.before.entity_id: item.after for item in film.story_updates}
    changed_episodes = {
        *(str(item.before.episode_id) for item in film.story_updates),
        *(str(item.parent.episode_id) for item in film.story_additions),
    }
    output = []
    for episode, original in zip(film.episodes, previous.episodes, strict=True):
        current = parse_script_markdown(original.story_markdown)
        actual_id = str(frozen[str(episode.episode_number)]["episode_id"])
        if actual_id not in changed_episodes:
            if episode.story_markdown != original.story_markdown:
                raise ValidationAppError("已采用剧本的正文需要指定原对象与具体字段。")
            output.append(episode)
            continue
        observed = await read_film_story_members(
            session, project_id=project_id,
            episode_id=UUID(actual_id), lock=True,
        )
        additions = [
            item for item in film.story_additions if str(item.parent.episode_id) == actual_id
        ]
        loci = {(row.scene_number, row.shot_number): row for row in observed}
        if loci.keys() != {
            (None, None), *((scene.scene_number, None) for scene in current.scenes),
            *((scene.scene_number, shot.shot_number)
              for scene in current.scenes for shot in scene.shots),
        }:
            raise _story_stale()
        after_episode = updates.get(observed[0].member.entity_id)
        scenes = []
        for scene in current.scenes:
            scene_state = loci[(scene.scene_number, None)]
            after_scene = updates.get(scene_state.member.entity_id)
            shots = []
            for shot in scene.shots:
                state = loci[(scene.scene_number, shot.shot_number)]
                after_shot = updates.get(state.member.entity_id)
                if (
                    isinstance(after_shot, ShotStoryText) and isinstance(state.text, ShotStoryText)
                    and (after_shot.visual_description, after_shot.dialogue)
                    != (state.text.visual_description, state.text.dialogue)
                ):
                    shot = replace(
                        shot, visual=after_shot.visual_description, dialogue=after_shot.dialogue,
                    )
                shots.append(shot)
            synopsis = scene.synopsis
            if isinstance(after_scene, SceneStoryText) and after_scene != scene_state.text:
                synopsis = after_scene.synopsis
            shots.extend(_added_draft_shot(item.shot) for item in additions
                         if not isinstance(item, FilmSceneAddition)
                         and item.scene_number == scene.scene_number)
            scenes.append(replace(scene, shots=shots, synopsis=synopsis))
        scenes.extend(ParsedScene(
            scene_number=item.scene_number, location_name=item.location_name,
            time_of_day=item.time_of_day, synopsis=item.text.synopsis,
            shots=[_added_draft_shot(shot) for shot in item.shots],
        ) for item in additions if isinstance(item, FilmSceneAddition))
        if additions:
            scenes.sort(key=lambda scene: scene.scene_number)
        draft = replace(current, scenes=scenes)
        original_text = observed[0].text
        episode_title = episode.title
        if isinstance(after_episode, EpisodeStoryText) and isinstance(
            original_text, EpisodeStoryText,
        ):
            draft = replace(
                draft, title=after_episode.title or draft.title, synopsis=after_episode.synopsis,
            )
            if after_episode.title is not None and after_episode.title != original_text.title:
                episode_title = after_episode.title
        proposed = parse_script_markdown(episode.story_markdown)
        if proposed != current and proposed != draft:
            raise ValidationAppError("正文或结构变动必须完全来自已声明的正式故事修改。")
        markdown = _render_film_episode(draft) if draft != current else original.story_markdown
        output.append(episode.model_copy(update={
            "story_markdown": markdown, "title": episode_title,
        }))
    return CompleteFilmPlanInput.model_validate({
        **film.model_dump(), "episodes": output,
    })


async def read_story_receipt(
    session: AsyncSession,
    *,
    project_id: UUID,
    episode_id: UUID,
    script_id: UUID,
    lock: bool = True,
) -> dict[str, object]:
    document_query = (
        select(ScriptDocument)
        .where(
            ScriptDocument.id == script_id,
            ScriptDocument.project_id == project_id,
        )
        .execution_options(populate_existing=True)
    )
    document = await session.scalar(
        document_query.with_for_update(read=True) if lock else document_query,
    )
    if document is None:
        raise _story_stale()
    members = await read_film_story_members(
        session, project_id=project_id, episode_id=episode_id, lock=lock,
    )
    episode = members[0]
    scenes = [state.member for state in members if state.member.kind == "scene"]
    shots = [state for state in members if state.member.kind == "shot"]
    narration = script_narration_for_episode(document.raw_text, episode.episode_number)
    return {
        **({"narration_segments": {
            key: sha256(passage.encode("utf-8")).hexdigest() for key, passage in narration.items()
        }} if narration else {}),
        "script_document_id": str(document.id),
        "script_version": document.version,
        "story_hash": document.content_hash,
        "episode_id": str(episode.member.episode_id),
        "episode_number": episode.episode_number,
        "episode_version": episode.member.version,
        "scene_ids": [str(row.entity_id) for row in scenes],
        "shot_ids": [str(row.member.entity_id) for row in shots],
        "scene_versions": {str(row.entity_id): row.version for row in scenes},
        "shot_versions": {str(row.member.entity_id): row.member.version for row in shots},
        "shot_slots": {
            f"{row.scene_number}:{row.shot_number}": str(row.member.entity_id) for row in shots
        },
        "episode_semantic_hash": media_execution_hash([
            (state.member.kind, str(state.member.entity_id), state.scene_number, state.shot_number,
             state.member.text_hash) for state in members
        ]),
    }


async def complete_film_story_matches(
    session: AsyncSession, *, project_id: UUID, expected: dict[str, object], lock: bool,
) -> bool:
    try:
        actual = await read_story_receipt(
            session, project_id=project_id, episode_id=UUID(str(expected["episode_id"])),
            script_id=UUID(str(expected["script_document_id"])), lock=lock,
        )
    except (ConflictError, KeyError, ValueError):
        return False
    return film_story_receipt_matches(expected, actual)


async def latest_film_story_document(
    session: AsyncSession, *, project_id: UUID,
) -> ScriptDocument | None:
    document: ScriptDocument | None = await session.scalar(
        select(ScriptDocument)
        .where(ScriptDocument.project_id == project_id)
        .order_by(ScriptDocument.created_at.desc(), ScriptDocument.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return document


def saved_story_matches(document: ScriptDocument, film: CompleteFilmPlanInput) -> bool:
    """Match exactly the saved episode texts, ignoring only outer episode whitespace.

    The persisted plan trims the edges of the episode string, and joins episodes
    with two LF characters. Imported documents may end with a newline, or
    separate headings with a single LF. Verify the original document hash first,
    then compare each original episode slice (not reconstructed or parsed text).
    The story receipt still freezes the original document identity and hash.
    """
    if document.content_hash != sha256(document.raw_text.encode("utf-8")).hexdigest():
        return False
    expected = tuple(part.strip() for part in serial_draft_parts(document.raw_text))
    return expected == tuple(episode.story_markdown for episode in film.episodes)


async def existing_story_receipt(
    session: AsyncSession,
    *,
    project_id: UUID,
    film: CompleteFilmPlanInput,
) -> dict[str, object] | None:
    document = await latest_film_story_document(session, project_id=project_id)
    if document is None or not saved_story_matches(document, film):
        return None
    numbers = {episode.episode_number for episode in film.episodes}
    episodes = {
        number: identity
        for number, identity in (
            await session.execute(
                select(Episode.episode_number, Episode.id).where(
                    Episode.project_id == project_id,
                    Episode.episode_number.in_(numbers),
                )
            )
        ).all()
    }
    if episodes.keys() != numbers:
        return None
    return {
        "episodes": {
            str(episode.episode_number): {
                **await read_story_receipt(
                    session,
                    project_id=project_id,
                    episode_id=episodes[episode.episode_number],
                    script_id=document.id,
                ),
                "episode_draft_hash": sha256(episode.story_markdown.encode()).hexdigest(),
            }
            for episode in film.episodes
        }
    }


def _check_generated_clips(
    episode: CompleteFilmEpisodeInput,
    generation_key: str,
    *,
    video_duration: float | None,
) -> None:
    for clip in episode.clips:
        if (
            not isinstance(clip.source, GeneratedFilmSource)
            or clip.source.generation_key != generation_key
        ):
            continue
        if video_duration is None:
            if clip.source_in_seconds != 0 or clip.source_out_seconds is not None:
                raise ValidationAppError("静态图片片段只能指定显示时长。")
        elif max(clip.source_out_seconds or 0, clip.source_in_seconds + clip.duration_seconds) > (
            video_duration + 0.001
        ):
            raise ValidationAppError("生成片段超出已锁定视频的时长。")


def require_film_production(production: ProductionFilmPort | None) -> ProductionFilmPort:
    if production is None:
        raise ValidationAppError(
            "自动制作暂不可用。",
            details={"code": "COMPLETE_FILM_PRODUCTION_UNAVAILABLE"},
        )
    return production


async def freeze_generation(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    film: CompleteFilmEpisodeInput,
    generation: CompleteFilmGenerationInput,
    story_receipt: dict[str, object],
    story_updates: tuple[FilmStoryUpdate, ...] = (),
    story_additions: tuple[FilmStoryAddition, ...] = (),
    production: ProductionFilmPort | None = None,
    require_create_qualification: bool = False,
) -> CompleteFilmGenerationFacts:
    """Bind the stage to its declared storyboard before asking production to preview."""
    known_shot_id = None
    if isinstance(generation, CompleteFilmNarrationGeneration):
        approval = film_narration_approval(film, generation)
        segments = story_receipt.get("narration_segments")
        if story_receipt and (
            not isinstance(segments, dict) or segments.get(generation.key) != approval.text_hash
        ):
            raise _story_stale()
        return await require_film_production(production).preview_narration(
            project_id=project.id, generation=generation, approval=approval,
        )
    if isinstance(generation, CompleteFilmDraftGeneration) and isinstance(
        generation.execution, CompleteFilmDraftVoiceExecution,
    ):
        slot = generation.draft_shot
        slots = story_receipt.get("shot_slots", {})
        shot_id = slots.get(slot.slot) if isinstance(slots, dict) else None
        shot = await session.scalar(select(Shot).where(
            Shot.project_id == project.id, Shot.id == UUID(shot_id),
        ).with_for_update(read=True)) if isinstance(shot_id, str) else None
        if shot is None:
            raise ValidationAppError("配音须绑定本作品已采用的角色镜头。")
        dialogue = shot.dialogue.strip()
        for change in story_updates:
            if change.before.shot_id == shot.id and isinstance(change.after, ShotStoryText):
                dialogue = change.after.dialogue.strip()
        if generation.execution.prompt != dialogue:
            raise ValidationAppError("配音须使用本次方案采用后的完整镜头对白。")
        return await require_film_production(production).preview_generation(
            project_id=project.id, actor_id=actor.id, generation=generation,
            known_shot_id=shot.id,
        )
    if isinstance(generation, CompleteFilmDraftGeneration):
        script = parse_script_markdown(film.story_markdown)
        slot = generation.draft_shot
        drafts = [
            shot
            for scene in script.scenes
            if scene.scene_number == slot.scene_number
            for shot in scene.shots
            if shot.shot_number == slot.shot_number
        ]
        body = generation.execution
        if isinstance(body, CompleteFilmDraftVoiceExecution):
            raise ValidationAppError("配音须绑定已采用的角色镜头。")
        video = isinstance(body, CompleteFilmDraftExecution)
        slots = story_receipt.get("shot_slots")
        saved_shot_id = slots.get(slot.slot) if isinstance(slots, dict) else None
        saved_shot = None
        if isinstance(saved_shot_id, str):
            saved_shot = await session.scalar(
                select(Shot)
                .where(Shot.id == UUID(saved_shot_id), Shot.project_id == project.id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        source_prompt = drafts[0].visual.strip() if len(drafts) == 1 else None
        source_duration = drafts[0].duration_seconds if len(drafts) == 1 else None
        if saved_shot is not None:
            known_shot_id = saved_shot.id
            configured = saved_shot.video_prompt if video else saved_shot.image_prompt
            visual = saved_shot.visual_description
            for change in story_updates:
                if change.before.shot_id == saved_shot.id and isinstance(
                    change.after, ShotStoryText,
                ):
                    configured = change.after.video_prompt if video else change.after.image_prompt
                    visual = change.after.visual_description
                    break
            source_prompt = (configured or "").strip() or visual.strip()
            source_duration = saved_shot.duration_seconds
        declared = None
        if saved_shot is None and story_additions and story_receipt:
            declared = film_added_shot(
                story_additions, episode_id=UUID(str(story_receipt["episode_id"])),
                scene_number=slot.scene_number, shot_number=slot.shot_number,
            )
            if declared is not None:
                prompt = declared.text.video_prompt if video else declared.text.image_prompt
                source_prompt = prompt.strip() or declared.text.visual_description.strip()
                source_duration = declared.duration_seconds
        duration = (
            body.output.duration_seconds if isinstance(body, CompleteFilmDraftExecution) else None
        )
        if (
            len(drafts) != 1
            or bool(story_receipt)
            and saved_shot is None and declared is None
            or source_prompt != body.prompt
            or duration is not None
            and source_duration != duration
            or body.output.aspect_ratio != project.aspect_ratio
        ):
            raise ValidationAppError("生成的提示词和时长须匹配当前镜头，比例须匹配作品。")
    else:
        versions = story_receipt.get("shot_versions")
        if (
            not isinstance(versions, dict)
            or versions.get(str(generation.shot_id)) != generation.execution.expected_shot_version
        ):
            raise ValidationAppError("生成必须使用本作品已锁定的镜头、模型和编译预览。")
    facts = await require_film_production(production).preview_generation(
        project_id=project.id,
        actor_id=actor.id,
        generation=generation,
        known_shot_id=known_shot_id,
        **({"require_create_qualification": True} if require_create_qualification else {}),
    )
    _check_generated_clips(film, generation.key, video_duration=facts.duration_seconds)
    return facts


async def materialize_film_generation(
    production: ProductionFilmPort,
    *,
    actor: User,
    project: Project,
    generation: CompleteFilmGenerationInput,
    story_receipt: dict[str, object],
    facts: object,
    scope: PlannedExecution | None = None,
    first_frame_receipt: dict[str, object] | None = None,
    delivered_first_frame: DeliveredFirstFrameBinding | None = None,
) -> tuple[UUID, ExecutionBody]:
    """The logical target can resolve only through the plan's committed Story receipt."""
    if isinstance(generation, CompleteFilmGeneration):
        return generation.shot_id, generation.execution
    if isinstance(generation, CompleteFilmNarrationGeneration):
        raise ValidationAppError("独立旁白必须从采用的故事段落执行。")
    slots = story_receipt.get("shot_slots")
    versions = story_receipt.get("shot_versions")
    raw_id = slots.get(generation.draft_shot.slot) if isinstance(slots, dict) else None
    version = versions.get(raw_id) if isinstance(versions, dict) else None
    if not isinstance(raw_id, str) or type(version) is not int:
        raise ConflictError(
            "已采用剧本没有方案指定的镜头回执。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )
    target = FilmShotTarget(UUID(raw_id), version)
    body = await production.materialize_generation(
        project_id=project.id,
        actor_id=actor.id,
        generation=generation,
        target=target,
        facts=CompleteFilmGenerationFacts.model_validate(facts),
        scope=scope,
        first_frame_receipt=first_frame_receipt,
        delivered_first_frame=delivered_first_frame,
    )
    return target.shot_id, body
