"""Typed, frozen scope for an explicitly confirmed complete-film plan."""

from __future__ import annotations

from collections.abc import Mapping
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Literal, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import (
    Asset,
    AssetVersion,
    AssetVersionReference,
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
from app.contracts.egress_preview import EgressPreview
from app.contracts.production_commands import ExecutionBody, ExecutionPlanBody
from app.editing.timeline_schema import ClipSource, normalize_timeline_for_save
from app.execution.models import Artifact
from app.providers.intents import VideoOutputIntent
from app.shared.errors import ConflictError, ValidationAppError

if TYPE_CHECKING:
    from app.director.business_flows import BusinessFlowDefinition


SCHEMA_VERSION = "complete_film_plan_v1"
STORY_DEFINITION = "complete_film_story_v1"
MEDIA_DEFINITION = "complete_film_media_v1"
EPISODE_DEFINITION = "complete_film_episode_v1"
COMPLETE_FILM_DEFINITIONS = frozenset({STORY_DEFINITION, MEDIA_DEFINITION, EPISODE_DEFINITION})
STORY_FLOW_KEY = "complete_film.story"
FilmGenerationKey = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")]
FilmStepKey = Literal[
    "apply_story", "generate_media", "adopt_media", "save_edit", "queue_export", "deliver"
]
FilmReceipts = dict[str, dict[str, dict[str, object]]]
COMPLETION = [{"rule_id": "business_flow_completed_v1"}]


class GeneratedFilmSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["generated_media"]
    generation_key: FilmGenerationKey


class CompleteFilmGenerationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: FilmGenerationKey
    after: list[FilmGenerationKey] = Field(default_factory=list)
    selection_rule: Literal["approved_plan_technical_selection_v1"]


class CompleteFilmGeneration(CompleteFilmGenerationScope):
    shot_id: UUID
    execution: ExecutionBody

    @model_validator(mode="after")
    def use_saved_workbench_options(self) -> Self:
        if self.execution.planned_output_options is not None:
            raise ValueError("An existing shot requires its exact saved Workbench preview.")
        return self


class CompleteFilmDraftShot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scene_number: int = Field(strict=True, ge=1)
    shot_number: int = Field(strict=True, ge=1)

    @property
    def slot(self) -> str:
        return f"{self.scene_number}:{self.shot_number}"


class CompleteFilmDraftOutput(VideoOutputIntent):
    model_config = ConfigDict(extra="forbid", frozen=True)
    aspect_ratio: Literal["9:16", "16:9", "1:1"]
    duration_seconds: int = Field(strict=True, ge=1, le=120)


class CompleteFilmDraftExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["video"]
    mode_id: Literal["text_to_video"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    output: CompleteFilmDraftOutput


class CompleteFilmDraftImageOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    aspect_ratio: Literal["9:16", "16:9", "1:1"]
    size: str | None = Field(default=None, max_length=40)
    seed: int | None = Field(default=None, strict=True, ge=0)


class CompleteFilmDraftImageExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    stage: Literal["image_keyframe"]
    mode_id: Literal["text_to_image"]
    prompt: str = Field(min_length=1, max_length=20000)
    requested_binding_id: UUID
    output: CompleteFilmDraftImageOutput


class CompleteFilmDraftGeneration(CompleteFilmGenerationScope):
    draft_shot: CompleteFilmDraftShot
    execution: CompleteFilmDraftExecution | CompleteFilmDraftImageExecution


CompleteFilmGenerationInput = CompleteFilmGeneration | CompleteFilmDraftGeneration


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
        keys = {generation.key for generation in self.generations}
        targets = {
            str(generation.shot_id)
            if isinstance(generation, CompleteFilmGeneration)
            else generation.draft_shot.slot
            for generation in self.generations
        }
        used = {
            clip.source.generation_key
            for clip in self.clips
            if isinstance(clip.source, GeneratedFilmSource)
        }
        if keys != used or len(keys) != len(self.generations) or len(targets) != len(keys):
            raise ValueError("每个生成槽须有唯一镜头，并被本集成片使用。")
        prerequisites = {command.key: set(command.after) for command in self.generations}
        if any(predecessors - keys for predecessors in prerequisites.values()) or any(
            len(command.after) != len(prerequisites[command.key]) for command in self.generations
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


class CompleteFilmGenerationFacts(BaseModel):
    model_id: str
    model_revision: str | None
    binding_id: UUID
    connection_revision_id: UUID | None
    credential_revision_id: UUID | None
    manifest_hash: str
    wire_fingerprint: str
    effective_prompt: str
    output_aspect_ratio: str | None = None
    output_size: str | None = None
    output_resolution: str | None = None
    duration_seconds: float | None = None
    previous_formal_artifact_id: UUID | None = None
    egress: EgressPreview


class CompleteFilmRenderFrame(BaseModel):
    width: int
    height: int
    aspect_ratio: str


class CompleteFilmEpisodePreview(CompleteFilmEpisodeInput):
    outputs: tuple[Literal["mp4"]] | tuple[Literal["mp4"], Literal["srt"]]
    source_facts: list[CompleteFilmSourceFact]
    generation_facts: dict[str, CompleteFilmGenerationFacts]
    render_frame: CompleteFilmRenderFrame | None = None
    changes: CompleteFilmChanges
    steps: list[CompleteFilmStepPreview]


class CompleteFilmPreview(BaseModel):
    title: str
    episodes: list[CompleteFilmEpisodePreview]
    story_step: CompleteFilmStepPreview
    max_provider_calls: int
    new_provider_calls: int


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
                for previous in generation.after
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
            display = (
                await session.execute(
                    select(Asset.name, AssetVersionReference.label, Artifact.width, Artifact.height)
                    .select_from(Asset)
                    .join(AssetVersion, AssetVersion.asset_id == Asset.id)
                    .join(
                        AssetVersionReference,
                        AssetVersionReference.asset_version_id == AssetVersion.id,
                    )
                    .join(Artifact, Artifact.id == AssetVersionReference.artifact_id)
                    .where(
                        Asset.id == source.asset_id,
                        Asset.project_id == project_id,
                        AssetVersion.id == source.asset_version_id,
                        Artifact.id == media.id,
                        AssetVersionReference.id == source.asset_version_reference_id,
                        AssetVersionReference.project_id == project_id,
                        Artifact.project_id == project_id,
                    )
                )
            ).one()
            observed.update(
                display_name=display.label.strip() or display.name,
                width=display.width,
                height=display.height,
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
) -> dict[str, object]:
    document = await session.scalar(
        select(ScriptDocument)
        .where(
            ScriptDocument.id == script_id,
            ScriptDocument.project_id == project_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    episode = await session.scalar(
        select(Episode)
        .where(
            Episode.id == episode_id,
            Episode.project_id == project_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if document is None or episode is None:
        raise ConflictError(
            "方案中的剧本或分集已变更。", details={"code": "COMPLETE_FILM_PLAN_STALE"}
        )
    scenes = (
        await session.execute(
            select(Scene.id, Scene.version)
            .where(
                Scene.episode_id == episode.id,
            )
            .order_by(Scene.scene_number)
            .with_for_update(read=True)
        )
    ).all()
    shots = (
        await session.execute(
            select(Shot.id, Shot.version, Scene.scene_number, Shot.shot_number)
            .join(Scene, Scene.id == Shot.scene_id)
            .where(Shot.project_id == project_id, Scene.episode_id == episode.id)
            .order_by(Scene.scene_number, Shot.shot_number)
            .with_for_update(read=True, of=Shot)
        )
    ).all()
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
    episodes = dict(
        (
            await session.execute(
                select(Episode.episode_number, Episode.id).where(
                    Episode.project_id == project_id,
                    Episode.episode_number.in_(numbers),
                )
            )
        ).all()
    )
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


async def _previous_formal(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    stage: str,
) -> UUID | None:
    field = Shot.formal_video_artifact_id if stage == "video" else Shot.formal_keyframe_artifact_id
    return await session.scalar(
        select(field)
        .where(
            Shot.id == shot_id,
            Shot.project_id == project_id,
        )
        .with_for_update(read=True)
    )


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


def _output_labels(options: Mapping[str, object]) -> dict[str, str]:
    return {
        f"output_{key}": value
        for key in ("aspect_ratio", "size", "resolution")
        if isinstance(value := options.get(key), str) and value
    }


async def freeze_generation(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    film: CompleteFilmEpisodeInput,
    generation: CompleteFilmGenerationInput,
    story_receipt: dict[str, object],
) -> CompleteFilmGenerationFacts:
    from app.production.application.commands import execution_input
    from app.production.workbench_execution import WorkbenchExecutionService

    if isinstance(generation, CompleteFilmDraftGeneration):
        return await _freeze_draft_generation(
            session, project=project, film=film, generation=generation
        )
    body = generation.execution
    shot_versions = story_receipt.get("shot_versions")
    if (
        body.requested_binding_id is None
        or body.compiler_wire_fingerprint is None
        or not isinstance(shot_versions, dict)
        or shot_versions.get(str(generation.shot_id)) != body.expected_shot_version
    ):
        raise ValidationAppError("生成必须使用本作品已锁定的镜头、模型和编译预览。")
    service = WorkbenchExecutionService(session, user_id=actor.id)
    checked = await service.build_plan(
        project=project,
        execution_input=execution_input(project.id, generation.shot_id, body),
    )
    wire = await service.preview_compiler_contract(project=project, plan=checked)
    model = checked.resolved_model
    formal = await _previous_formal(
        session,
        project_id=project.id,
        shot_id=generation.shot_id,
        stage=body.stage,
    )
    if (
        checked.plan_fingerprint != body.plan_fingerprint
        or sorted(checked.accepted_approximations) != sorted(body.accepted_approximations)
        or wire is None
        or wire.readiness != "contract_validated"
        or wire.wire_fingerprint != body.compiler_wire_fingerprint
        or checked.egress is None
        or checked.egress.blockers
        or not model.resolved_model_id
        or not model.manifest_hash
        or model.provider_model_binding_id != body.requested_binding_id
    ):
        raise ConflictError(
            "生成输入、模型或外发许可已变更，需重新确认。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )
    duration = checked.duration_seconds if body.stage == "video" else None
    if body.stage == "video" and duration is None:
        raise ValidationAppError("方案缺少已锁定的视频时长。")
    _check_generated_clips(film, generation.key, video_duration=duration)
    return CompleteFilmGenerationFacts(
        model_id=model.resolved_model_id,
        model_revision=model.model_revision,
        binding_id=body.requested_binding_id,
        connection_revision_id=model.provider_connection_revision_id,
        credential_revision_id=model.credential_revision_id,
        manifest_hash=model.manifest_hash,
        wire_fingerprint=body.compiler_wire_fingerprint,
        effective_prompt=checked.prompt,
        duration_seconds=duration,
        previous_formal_artifact_id=formal,
        egress=checked.egress,
        **_output_labels({**checked.effective_options, **wire.effective_options}),
    )


async def _freeze_draft_generation(
    session: AsyncSession,
    *,
    project: Project,
    film: CompleteFilmEpisodeInput,
    generation: CompleteFilmDraftGeneration,
) -> CompleteFilmGenerationFacts:
    from app.production.media_egress import media_egress_preview
    from app.production.workbench_execution import preview_draft_prompt
    from app.providers.capabilities import Capability
    from app.providers.catalog_models import ModelCatalogEntry
    from app.providers.compile_preview import preview_compile
    from app.providers.intents import (
        ImageGenerationIntent,
        ModelSelectionIntent,
        VideoGenerationIntentV1,
    )
    from app.providers.manifest import ModelCapabilityManifest
    from app.providers.model_resolution import ExecutionModelResolver
    from app.providers.workbench_contract import implemented_workbench_options

    script = parse_script_markdown(film.story_markdown)
    slot = generation.draft_shot
    shots = [
        shot
        for scene in script.scenes
        if scene.scene_number == slot.scene_number
        for shot in scene.shots
        if shot.shot_number == slot.shot_number
    ]
    body = generation.execution
    video = isinstance(body, CompleteFilmDraftExecution)
    duration = (
        body.output.duration_seconds if isinstance(body, CompleteFilmDraftExecution) else None
    )
    if (
        len(shots) != 1
        or shots[0].visual.strip() != body.prompt
        or duration is not None
        and shots[0].duration_seconds != duration
        or body.output.aspect_ratio != project.aspect_ratio
    ):
        raise ValidationAppError("生成的镜头、提示词、时长和比例须匹配已列明的草稿与作品。")
    model = await ExecutionModelResolver(session).resolve(
        project=project,
        capability=Capability.VIDEO_TEXT_TO_VIDEO if video else Capability.IMAGE_GENERATE,
        purpose="video" if video else "keyframe",
        mode_id=body.mode_id,
        requested_binding_id=body.requested_binding_id,
    )
    entry = (
        await session.get(ModelCatalogEntry, model.catalog_entry_id)
        if model.catalog_entry_id
        else None
    )
    egress = await media_egress_preview(
        session,
        project=project,
        binding_id=body.requested_binding_id,
        purpose="video_generation" if video else "image_generation",
        lock=True,
        legacy_current=True,
    )
    if (
        entry is None
        or model.status != "RESOLVED"
        or not model.resolved_model_id
        or not model.manifest_hash
        or not model.invoke_model_value
        or entry.contract_manifest_hash != model.manifest_hash
        or model.provider_model_binding_id != body.requested_binding_id
        or egress.blockers
    ):
        raise ValidationAppError(
            "草稿镜头的模型或外发许可不可用。",
            details={
                "code": egress.blockers[0]
                if egress.blockers
                else "COMPLETE_FILM_DRAFT_MODEL_UNAVAILABLE"
            },
        )
    manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
    options = body.output.model_dump(mode="json", exclude_none=True)
    unsupported = set(options) - implemented_workbench_options(manifest)
    unsupported -= {"aspect_ratio", "duration_seconds"}
    if unsupported:
        raise ValidationAppError(
            "所选模型不支持计划中的输出选项。",
            details={"code": "MODEL_OPTION_NOT_IMPLEMENTED", "options": sorted(unsupported)},
        )
    prompt = await preview_draft_prompt(session, project_id=project.id, base_prompt=body.prompt)
    selection = ModelSelectionIntent(
        mode="explicit_binding", model_binding_id=body.requested_binding_id
    )
    intent = (
        VideoGenerationIntentV1(
            prompt=prompt, mode_id=body.mode_id, output=body.output, selection=selection
        )
        if isinstance(body, CompleteFilmDraftExecution)
        else ImageGenerationIntent(
            prompt=prompt,
            mode_id=body.mode_id,
            selection=selection,
            **body.output.model_dump(),
        )
    )
    result = await preview_compile(
        manifest=manifest,
        invoke_model_value=model.invoke_model_value,
        intent=intent,
        references=[],
    )
    if result.readiness != "contract_validated" or result.wire_fingerprint is None:
        raise ValidationAppError(
            "草稿的生成规格尚未通过编译器检查。",
            details={"code": "COMPLETE_FILM_DRAFT_COMPILER_BLOCKED", "errors": result.errors},
        )
    _check_generated_clips(film, generation.key, video_duration=duration)
    return CompleteFilmGenerationFacts(
        model_id=model.resolved_model_id,
        model_revision=model.model_revision,
        binding_id=body.requested_binding_id,
        connection_revision_id=model.provider_connection_revision_id,
        credential_revision_id=model.credential_revision_id,
        manifest_hash=model.manifest_hash,
        wire_fingerprint=result.wire_fingerprint,
        effective_prompt=prompt,
        duration_seconds=duration,
        egress=egress,
        **_output_labels({**options, **result.effective_options}),
    )


async def materialize_film_generation(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    generation: CompleteFilmGenerationInput,
    story_receipt: dict[str, object],
    facts: object,
) -> tuple[UUID, ExecutionBody]:
    """Bind the approved logical shot solely to the committed Story step receipt."""
    from app.production.application.commands import execution_input
    from app.production.workbench_execution import WorkbenchExecutionService

    if isinstance(generation, CompleteFilmGeneration):
        return generation.shot_id, generation.execution
    expected = CompleteFilmGenerationFacts.model_validate(facts)
    slots = story_receipt.get("shot_slots")
    versions = story_receipt.get("shot_versions")
    raw_id = slots.get(generation.draft_shot.slot) if isinstance(slots, dict) else None
    version = versions.get(raw_id) if isinstance(versions, dict) else None
    if not isinstance(raw_id, str) or type(version) is not int:
        raise ConflictError(
            "已采用剧本没有方案指定的镜头回执。", details={"code": "COMPLETE_FILM_PLAN_STALE"}
        )
    body = generation.execution
    shot_id = UUID(raw_id)
    command = ExecutionPlanBody(
        stage=body.stage,
        mode_id=body.mode_id,
        prompt=body.prompt,
        requested_binding_id=body.requested_binding_id,
        expected_shot_version=version,
    )
    service = WorkbenchExecutionService(session, user_id=actor.id)
    options = body.output.model_dump(mode="json", exclude_none=True)
    actual = await service.build_plan(
        project=project,
        execution_input=execution_input(project.id, shot_id, command),
        approved_output_options=options,
    )
    wire = await service.preview_compiler_contract(project=project, plan=actual)
    model = actual.resolved_model
    current_formal = await _previous_formal(
        session, project_id=project.id, shot_id=shot_id, stage=body.stage
    )
    if (
        actual.plan_fingerprint is None
        or wire is None
        or wire.readiness != "contract_validated"
        or wire.wire_fingerprint != expected.wire_fingerprint
        or actual.prompt != expected.effective_prompt
        or actual.planned_references
        or actual.accepted_approximations
        or actual.egress != expected.egress
        or body.stage == "video"
        and actual.duration_seconds != expected.duration_seconds
        or actual.effective_options.get("aspect_ratio") != body.output.aspect_ratio
        or model.provider_model_binding_id != expected.binding_id
        or model.resolved_model_id != expected.model_id
        or model.model_revision != expected.model_revision
        or model.provider_connection_revision_id != expected.connection_revision_id
        or model.credential_revision_id != expected.credential_revision_id
        or model.manifest_hash != expected.manifest_hash
        or current_formal != expected.previous_formal_artifact_id
    ):
        raise ConflictError(
            "实际镜头的编译结果、模型或外发范围与所确认规格不同，等待重新规划。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )
    return shot_id, ExecutionBody(
        **command.model_dump(),
        plan_fingerprint=actual.plan_fingerprint,
        compiler_wire_fingerprint=expected.wire_fingerprint,
        planned_output_options=options,
    )
