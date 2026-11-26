"""Typed, frozen scope for an explicitly confirmed complete-film plan."""

from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from typing import TYPE_CHECKING, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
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
from app.assets.script_import import parse_script_markdown, script_text_size_error
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_commands import ExecutionBody
from app.contracts.production_film import (
    CompleteFilmDraftExecution,
    CompleteFilmDraftGeneration,
    CompleteFilmGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmGenerationInput,
    CompleteFilmGenerationPreview,
    FilmGenerationKey,
    FilmShotTarget,
    ProductionFilmPort,
)
from app.director.complete_film_inputs import CompleteFilmInputChange
from app.editing.timeline_schema import ClipSource, normalize_timeline_for_save
from app.shared.errors import ConflictError, ValidationAppError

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
    if isinstance(generation, CompleteFilmDraftGeneration) and generation.first_frame:
        return tuple(dict.fromkeys((*generation.after, generation.first_frame.generation_key)))
    return tuple(generation.after)


class CompleteFilmClip(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source: ClipSource | GeneratedFilmSource
    duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    source_in_seconds: float = Field(default=0, ge=0, allow_inf_nan=False)
    source_out_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    subtitle: str = ""

    @model_validator(mode="after")
    def validate_source_and_range(self) -> Self:
        source = self.source
        if isinstance(source, ClipSource) and not (
            source.kind == "public_material"
            and source.publication_id
            and source.publication_item_id
            and source.public_asset_link_id
            or source.kind == "asset_version"
            and source.asset_id
            and source.asset_version_id
            and source.asset_version_reference_id
        ):
            raise ValueError("Use an exact, already licensed public or project material.")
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

    @model_validator(mode="after")
    def validate_generation_graph(self) -> Self:
        commands = {generation.key: generation for generation in self.generations}
        keys = set(commands)
        targets = {
            (
                str(generation.shot_id)
                if isinstance(generation, CompleteFilmGeneration)
                else generation.draft_shot.slot,
                generation.execution.stage,
            )
            for generation in self.generations
        }
        used = {
            clip.source.generation_key
            for clip in self.clips
            if isinstance(clip.source, GeneratedFilmSource)
        }
        for command in self.generations:
            if not isinstance(command, CompleteFilmDraftGeneration) or command.first_frame is None:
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


class CompleteFilmPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    episodes: list[CompleteFilmEpisodeInput] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_episode_scope(self) -> Self:
        if len({episode.episode_number for episode in self.episodes}) != len(self.episodes):
            raise ValueError("计划不能重复指定同一集。")
        if size_error := script_text_size_error(self.combined_story):
            raise ValueError(size_error)
        return self

    @property
    def combined_story(self) -> str:
        return "\n\n".join(episode.story_markdown for episode in self.episodes)


class CompleteFilmSourceFact(BaseModel):
    clip_id: str
    artifact_id: UUID
    artifact_hash: str
    media_kind: Literal["image", "video"]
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
    story: Literal["create", "retain"]
    editing: Literal["create", "replace", "retain"]
    prior_story: dict[str, object] | None = None
    prior_edit: dict[str, object] | None = None


class CompleteFilmRenderFrame(BaseModel):
    width: int
    height: int
    aspect_ratio: str


class CompleteFilmEpisodePreview(CompleteFilmEpisodeInput):
    outputs: tuple[Literal["mp4"]] | tuple[Literal["mp4"], Literal["srt"]]
    source_facts: list[CompleteFilmSourceFact]
    generation_facts: dict[str, CompleteFilmGenerationPreview]
    render_frame: CompleteFilmRenderFrame | None = None
    changes: CompleteFilmChanges
    steps: list[CompleteFilmStepPreview]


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
) -> tuple[list[dict[str, object]], list[dict[str, str]]]:
    from app.director.business_flows import project_flow

    definitions = {item.definition_key: item for item in complete_film_definitions()}
    flows = [
        {**project_flow(definitions[STORY_DEFINITION], project_id, {}), "flow_key": STORY_FLOW_KEY}
    ]
    dependencies: list[dict[str, str]] = []
    for episode in film.episodes:
        number = episode.episode_number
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
) -> dict[str, object]:
    """Use the canonical timeline verifier and freeze exact export-eligible sources."""
    fixed = [
        (index, clip)
        for index, clip in enumerate(film.clips, 1)
        if isinstance(clip.source, ClipSource)
    ]
    draft: dict[str, object] = {
        "schema_version": 2,
        "clips": [
            {
                **clip.model_dump(mode="json", exclude_none=True),
                "id": f"film-clip-{index}",
                "order": contiguous_order,
                "subtitle_enabled": bool(clip.subtitle),
            }
            for contiguous_order, (index, clip) in enumerate(fixed, 1)
        ],
        "metadata": {},
    }
    timeline = await normalize_timeline_for_save(session, project_id=project_id, timeline=draft)
    frozen = cast(list[dict[str, object]], timeline["clips"])
    for (index, intent), clip in zip(fixed, frozen, strict=True):
        clip["order"] = index
        source = intent.source
        assert isinstance(source, ClipSource)
        observed = cast(dict[str, object], clip["selection_snapshot"])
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
            frozen.insert(
                index - 1,
                {
                    **clip_intent.model_dump(mode="json", exclude_none=True),
                    "id": f"film-clip-{index}",
                    "order": index,
                    "subtitle_enabled": bool(clip_intent.subtitle),
                },
            )
    return timeline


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
    episode_query = (
        select(Episode)
        .where(
            Episode.id == episode_id,
            Episode.project_id == project_id,
        )
        .execution_options(populate_existing=True)
    )
    document = await session.scalar(
        document_query.with_for_update(read=True) if lock else document_query,
    )
    episode = await session.scalar(
        episode_query.with_for_update(read=True) if lock else episode_query,
    )
    if document is None or episode is None:
        raise ConflictError(
            "方案中的剧本或分集已变更。", details={"code": "COMPLETE_FILM_PLAN_STALE"}
        )
    scene_query = (select(Scene.id, Scene.version).where(Scene.episode_id == episode.id)
                   .order_by(Scene.scene_number))
    shot_query = (
        select(Shot.id, Shot.version, Scene.scene_number, Shot.shot_number)
        .join(Scene, Scene.id == Shot.scene_id)
        .where(Shot.project_id == project_id, Scene.episode_id == episode.id)
        .order_by(Scene.scene_number, Shot.shot_number)
    )
    if lock:
        scene_query = scene_query.with_for_update(read=True)
        shot_query = shot_query.with_for_update(read=True, of=Shot)
    scenes = (await session.execute(scene_query)).all()
    shots = (await session.execute(shot_query)).all()
    return {
        "script_document_id": str(document.id),
        "script_version": document.version,
        "story_hash": document.content_hash,
        "episode_id": str(episode.id),
        "episode_number": episode.episode_number,
        "episode_version": episode.version,
        "scene_ids": [str(row.id) for row in scenes],
        "shot_ids": [str(row.id) for row in shots],
        "scene_versions": {str(row.id): row.version for row in scenes},
        "shot_versions": {str(row.id): row.version for row in shots},
        "shot_slots": {f"{row.scene_number}:{row.shot_number}": str(row.id) for row in shots},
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
    return all(expected.get(key) == value for key, value in actual.items())


async def existing_story_receipt(
    session: AsyncSession,
    *,
    project_id: UUID,
    film: CompleteFilmPlanInput,
) -> dict[str, object] | None:
    document = await session.scalar(
        select(ScriptDocument)
        .where(
            ScriptDocument.project_id == project_id,
        )
        .order_by(ScriptDocument.created_at.desc(), ScriptDocument.id.desc())
        .limit(1)
    )
    if (
        document is None
        or document.content_hash != sha256(film.combined_story.encode()).hexdigest()
    ):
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
    production: ProductionFilmPort | None = None,
) -> CompleteFilmGenerationFacts:
    """Bind the stage to its declared storyboard before asking production to preview."""
    known_shot_id = None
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
            source_prompt = (configured or "").strip() or saved_shot.visual_description.strip()
            source_duration = saved_shot.duration_seconds
        duration = (
            body.output.duration_seconds if isinstance(body, CompleteFilmDraftExecution) else None
        )
        if (
            len(drafts) != 1
            or bool(story_receipt)
            and saved_shot is None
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
) -> tuple[UUID, ExecutionBody]:
    """The logical target can resolve only through the plan's committed Story receipt."""
    if isinstance(generation, CompleteFilmGeneration):
        return generation.shot_id, generation.execution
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
    )
    return target.shot_id, body
