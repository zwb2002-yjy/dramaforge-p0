"""Freeze film inputs and keep original receipts only when the scope remains compatible."""

from __future__ import annotations

from hashlib import sha256
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.script_import import parse_script_markdown, parse_serial_draft
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredFilmEvidence,
    DeliveredMediaBinding,
)
from app.contracts.film_edit import FilmEditFork
from app.contracts.film_story_updates import ShotStoryText
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmNarrationGeneration,
    ProductionFilmPort,
)
from app.director.agent_sources import (
    AgentSourceBasis,
    freeze_media_context_sources,
)
from app.director.complete_film_inputs import (
    require_open_film_generation_slot,
    story_with_adopted_versions,
)
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
    FilmReceipts,
    FilmStoryUpdatePreview,
    film_episode_key,
    film_media_key,
    film_narration_approval,
    film_story_receipt_matches,
    freeze_generation,
    freeze_timeline,
    read_story_receipt,
    require_film_production,
)
from app.director.delivered_film import (
    delivered_film_stale,
    delivered_first_frame,
)
from app.director.master_run_models import (
    DirectorMasterRun,
)
from app.director.master_run_state import (
    state_conflict,
)
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_schema import FORMAL_SHOT_SOURCES, ClipSource, timeline_hash
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    MEDIA_PLAN_CONTEXT_SOURCES,
)


class MasterRunFilmScope:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        film_production: ProductionFilmPort | None,
        run_production: ProductionRunPort | None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._film_production = film_production
        self._run_production = run_production

    async def freeze(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, carried: FilmReceipts,
        retained_facts: dict[str, object], *, sources: AgentSourceBasis,
        story_before: dict[str, object] | None = None,
        delivered_media: dict[int, dict[str, DeliveredMediaBinding]] | None = None,
        retained_deliveries: dict[int, DeliveredEpisodeEvidence] | None = None,
        delivered: DeliveredFilmEvidence | None = None,
        qualify_model_choice: str | None = None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        numbers = {episode.episode_number for episode in film.episodes}
        if self._project.work_type == "serial_comic":
            declared_count = self._project.planned_episode_count
            if declared_count is not None and max(numbers) > declared_count:
                raise ValidationAppError("成片计划中的集号超出作品范围。")
            combined = parse_serial_draft(film.combined_story)
            if [script.episode_number for script in combined] != [
                episode.episode_number for episode in film.episodes
            ]:
                raise ValidationAppError("连续剧方案须在每集草稿中明确标注集号。")
        elif self._project.work_type not in {"animation_promo", "single_comic"}:
            raise ValidationAppError("请确认作品类型后提交成片计划。")
        elif numbers != {1}:
            raise ValidationAppError("该作品类型只包含第一集。")
        story = story_before or carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        story_episodes = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
        timelines: dict[str, object] = {}
        gen_facts: dict[str, object] = {}
        new_generations: dict[str, CompleteFilmGenerationFacts] = {}
        originals = {item.episode_number: item for item in delivered.episodes} if delivered else {}
        for episode in film.episodes:
            number = episode.episode_number
            script = parse_script_markdown(episode.story_markdown)
            if script.episode_number != number or not script.scenes or any(
                not scene.shots for scene in script.scenes
            ):
                raise ValidationAppError("每集草稿须注明对应集号，并包含场景和镜头。")
            if len({scene.scene_number for scene in script.scenes}) != len(script.scenes) or any(
                len({shot.shot_number for shot in scene.shots}) != len(scene.shots)
                for scene in script.scenes
            ):
                raise ValidationAppError("计划中的场景号或镜头号重复。")
            observed = story_episodes.get(str(number), {})
            if story is not None and not observed:
                raise state_conflict("COMPLETE_FILM_PLAN_STALE", "计划中有未绑定的正式分集。")
            await self._check_film_episode(
                observed, carried.get(film_episode_key(number), {}).get("save_edit"),
                fork_edit_from=episode.fork_edit_from,
            )
            retained = (retained_deliveries or {}).get(number)
            prior_timeline = None
            if original := retained or originals.get(number):
                # A later adoption does not replace the selected media in an original Export.
                saved = await require_film_production(self._film_production).original_delivery(
                    project_id=run.project_id, evidence=original,
                    require_current_use=retained is not None,
                )
                if retained is not None:
                    timelines[str(number)] = saved.timeline
                    continue
                prior_timeline = saved.timeline
            timelines[str(number)] = await freeze_timeline(
                self._session, project_id=self._project.id, actor=self._actor, film=episode,
                production=self._film_production,
                delivered_media=(delivered_media or {}).get(number),
                previous_timeline=prior_timeline,
            )
            slots = cast(dict[str, str], observed.get("shot_slots", {}))
            edited_shots = {str(change.before.shot_id) for change in film.story_updates
                            if change.before.shot_id is not None}
            reused_shots = {
                str(clip.source.shot_id) for clip in episode.clips
                if isinstance(clip.source, ClipSource) and clip.source.kind in FORMAL_SHOT_SOURCES
            }
            if reused_shots & edited_shots:
                raise ValidationAppError("复用的正式镜头不能在同一计划修改其故事内容。")
            identities = {}
            for generation in episode.generations:
                if isinstance(generation, CompleteFilmNarrationGeneration):
                    key = film_media_key(number, generation.key)
                    prior = carried.get(key, {})
                    if "generate_media" in prior:
                        facts = CompleteFilmGenerationFacts.model_validate(retained_facts[key])
                        if facts.narration_scope != film_narration_approval(episode, generation):
                            raise state_conflict(
                                "COMPLETE_FILM_PLAN_STALE", "旁白的批准区间已变化。",
                            )
                        if selection := prior.get("adopt_media"):
                            await require_film_production(self._film_production).require_selection(
                                cast(dict[str, object], selection["voice_selection"]),
                            )
                        gen_facts[key] = retained_facts[key]
                    else:
                        new_generations[key] = await freeze_generation(
                            self._session, actor=self._actor, project=self._project, film=episode,
                            generation=generation, story_receipt=observed,
                            production=self._film_production,
                        )
                    continue
                identity = (
                    slots.get(generation.draft_shot.slot, generation.draft_shot.slot)
                    if isinstance(generation, CompleteFilmDraftGeneration)
                    else str(generation.shot_id)
                )
                stage_key = (identity, generation.execution.stage)
                if identity in reused_shots and generation.execution.stage != "voice":
                    raise ValidationAppError("同一个镜头不能同时复用正式画面和重新制作画面。")
                is_edited = identity in edited_shots
                if is_edited and not isinstance(generation, CompleteFilmDraftGeneration):
                    raise ValidationAppError("改稿后生成须绑定逻辑镜头及实际采用的版本。")
                if stage_key in identities:
                    raise ValidationAppError("本集同一镜头阶段不能重复指定生成任务。")
                identities[stage_key] = generation
                key = film_media_key(number, generation.key)
                prior = carried.get(key, {})
                if "generate_media" in prior:
                    if adopted := prior.get("adopt_media"):
                        production = require_film_production(self._film_production)
                        if is_edited and generation.execution.stage == "image_keyframe":
                            await production.require_retained_first_frame(
                                project_id=run.project_id, run_id=run.id, shot_id=UUID(identity),
                                actor_id=run.actor_id,
                                receipt=adopted,
                            )
                        else:
                            await production.require_selection(
                                cast(dict[str, object], adopted.get("technical_selection")
                                     or adopted["voice_selection"]),
                            )
                    gen_facts[key] = retained_facts[key]
                else:
                    if isinstance(generation, CompleteFilmDraftGeneration) and (
                        first_frame := delivered_first_frame(
                            delivered, episode_number=number, generation=generation,
                        )
                    ) is not None:
                        if identity not in cast(list[str], observed.get("shot_ids", [])):
                            raise delivered_film_stale()
                        production = require_film_production(self._film_production)
                        await production.require_delivered_first_frame(
                            project_id=run.project_id,
                            actor_id=run.actor_id,
                            shot_id=UUID(identity),
                            binding=first_frame,
                            model_binding_id=generation.execution.requested_binding_id,
                        )
                    if identity in cast(list[str], observed.get("shot_ids", [])):
                        await require_open_film_generation_slot(
                            self._session, project_id=run.project_id, run_id=run.id,
                            episode_number=number, generation_key=generation.key,
                            shot_id=UUID(identity), stage=generation.execution.stage,
                            production=self._run_production,
                        )
                    new_generations[key] = await freeze_generation(
                        self._session, actor=self._actor, project=self._project, film=episode,
                        generation=generation, story_receipt=observed,
                        story_updates=tuple(film.story_updates),
                        story_additions=tuple(film.story_additions),
                        production=self._film_production,
                        require_create_qualification=key == qualify_model_choice,
                    )
            for (identity, stage), command in identities.items():
                frame = identities.get((identity, "image_keyframe"))
                if stage != "video" or frame is None:
                    continue
                if (
                    not isinstance(command, CompleteFilmDraftGeneration)
                    or command.first_frame is None
                    or command.first_frame.source != "approved_plan_formal_keyframe"
                    or command.first_frame.generation_key != frame.key
                ):
                    raise ValidationAppError("同镜头的两阶段生成须绑定到明确的首帧来源。")
        if qualify_model_choice is not None and qualify_model_choice not in new_generations:
            raise ValidationAppError("改选必须重新核对尚未制作的生成项。")
        # Freeze the actual media destinations before acquiring the source declaration locks.
        if new_generations and sources.has_sources:
            for facts in new_generations.values():
                egress = facts.egress
                if (
                    egress.blockers or not egress.source_eligibility.allowed
                    or egress.destination_revision_id is None
                    or egress.actual_processing_location == "unknown"
                    or facts.connection_revision_id is None
                ):
                    raise ValidationAppError(
                        "无法核对派生内容的媒体处理目的地和许可。",
                        details={"code": "MEDIA_CONTEXT_DESTINATION_UNAVAILABLE"},
                    )
            try:
                grants = await freeze_media_context_sources(
                    self._session, basis=sources, project=self._project,
                    actor_id=self._actor.id, thread_id=run.source_thread_id,
                )
            except ValidationAppError as exc:
                if any(facts.narration_scope for facts in new_generations.values()) and (
                    exc.details.get("code") in {"CONTEXT_STALE", "SOURCE_USE_BLOCKED"}
                ):
                    raise ValidationAppError(
                        "旁白所用资料的版本或模型处理许可未通过核对。"
                        "仅获准制作和导出的资料不会用于本次配音。",
                        details=exc.details,
                    ) from exc
                raise
            if not grants:
                raise ValidationAppError(
                    "无法核对派生内容的媒体来源和许可。",
                    details={"code": "MEDIA_CONTEXT_SOURCE_UNAVAILABLE"},
                )
            new_generations = {
                key: generation.model_copy(update={MEDIA_PLAN_CONTEXT_SOURCES: grants})
                for key, generation in new_generations.items()
            }
        gen_facts.update({
            key: generation.model_dump(mode="json") for key, generation in new_generations.items()
        })
        return timelines, gen_facts

    async def freeze_render_sources(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, carried: FilmReceipts,
        sources: AgentSourceBasis,
    ) -> list[dict[str, object]]:
        if not sources.has_sources or all(
            "deliver" in carried.get(film_episode_key(episode.episode_number), {})
            for episode in film.episodes
        ):
            return []
        grants = await freeze_media_context_sources(
            self._session, basis=sources, project=self._project, actor_id=self._actor.id,
            thread_id=run.source_thread_id, purpose="render",
        )
        if not grants:
            raise ValidationAppError(
                "无法核对本地成片使用的派生内容和导出许可。",
                details={"code": "RENDER_CONTEXT_SOURCE_UNAVAILABLE"},
            )
        return [grant.model_dump(mode="json") for grant in grants]

    async def _check_film_episode(
        self, story: dict[str, object], edit: dict[str, object] | None, *,
        fork_edit_from: FilmEditFork | None = None,
    ) -> None:
        if not story:
            if fork_edit_from is not None:
                raise ValidationAppError("新剪辑版本必须对应已保存的分集。")
            return
        actual = await read_story_receipt(
            self._session, project_id=self._project.id,
            episode_id=UUID(str(story["episode_id"])),
            script_id=UUID(str(story["script_document_id"])),
        )
        if not film_story_receipt_matches(story, actual):
            raise state_conflict("COMPLETE_FILM_PLAN_STALE", "方案所依据的剧本已变化，请重新预览")
        rows = list(await self._session.scalars(select(EditSession).where(
            EditSession.project_id == self._project.id,
            EditSession.episode_id == UUID(str(story["episode_id"])),
        ).with_for_update(read=True)))
        matches = edit is not None and any(
            str(row.id) == edit["edit_session_id"] and row.version == edit["timeline_version"]
            and timeline_hash(row.timeline) == edit["timeline_hash"] for row in rows
        )
        if fork_edit_from is not None:
            await EditingAdapter(self._session).require_fork_source(
                project_id=self._project.id, episode_id=UUID(str(story["episode_id"])),
                edit_session_id=fork_edit_from.edit_session_id,
                timeline_version=fork_edit_from.timeline_version,
                expected_timeline_hash=fork_edit_from.timeline_hash,
            )
            if edit is not None and edit["edit_session_id"] == str(fork_edit_from.edit_session_id):
                raise ValidationAppError("原剪辑不能作为新方案的写入目标。")
        if (edit is not None and not matches) or (edit is None and rows and fork_edit_from is None):
            raise state_conflict(
                "COMPLETE_FILM_PLAN_STALE", "作品剪辑已变更，请保留已有版本",
            )


_GENERATION_CONFIRMATION_FIELDS: dict[str, Literal[True] | set[str]] = {
    "after": True,
    "key": True,
    "execution": {"expected_shot_version", "plan_fingerprint", "compiler_wire_fingerprint"},
}


def carry_film_receipts(
    film: CompleteFilmPlanInput, previous: CompleteFilmPlanInput, committed: FilmReceipts,
    original_facts: dict[str, object], *, inputs_changed: bool = False,
    current_story: dict[str, dict[str, object]] | None = None,
    story_updates: list[FilmStoryUpdatePreview] | None = None,
) -> tuple[FilmReceipts, dict[str, object]]:
    carried: FilmReceipts = {}
    facts: dict[str, object] = {}
    story = committed.get(STORY_FLOW_KEY, {}).get("apply_story")
    prior_story = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
    prior_episodes = {episode.episode_number: episode for episode in previous.episodes}
    selected_story: dict[str, dict[str, object]] = {}
    for episode in film.episodes:
        number = episode.episode_number
        updates = [change for change in story_updates or () if change.episode_number == number]
        added = any(str(item.parent.episode_id) == str(
            (prior_story.get(str(number)) or {}).get("episode_id"),
        ) for item in film.story_additions)
        prior = prior_episodes.get(number)
        if prior is not None and prior.fork_edit_from != episode.fork_edit_from:
            raise ValidationAppError("已确认计划不能改变另建剪辑的原版本依据。")
        changed_shots = set()
        slots: dict[str, str] = {}
        if story is not None:
            source = prior_story.get(str(number))
            if source is None or (
                not updates and not added
                and source["episode_draft_hash"]
                != sha256(episode.story_markdown.encode()).hexdigest()
            ):
                raise ValidationAppError("已采用的分集剧本必须保留原内容，才能调整后续制作。")
            adoptions = (
                receipt for item in prior.generations
                if (receipt := committed.get(film_media_key(number, item.key), {}).get(
                    "adopt_media",
                ))
            ) if prior is not None else ()
            expected = story_with_adopted_versions(source, adoptions)
            latest = (current_story or {}).get(str(number), expected)
            expected_versions = cast(dict[str, int], expected["shot_versions"])
            latest_versions = cast(dict[str, int], latest["shot_versions"])
            changed_shots = {
                shot for shot, version in latest_versions.items()
                if expected_versions[shot] != version
            }
            slots = cast(dict[str, str], latest["shot_slots"])
            selected_story[str(number)] = latest

        old_commands = {command.key: command for command in prior.generations} if prior else {}
        story_shots = {str(change.before.shot_id): change for change in updates
                       if change.before.shot_id is not None}
        first_frame_keys = {
            command.first_frame.generation_key for command in episode.generations
            if isinstance(command, CompleteFilmDraftGeneration) and command.first_frame
            and command.first_frame.source == "approved_plan_formal_keyframe"
        }
        broadly_changed = any(change.before.kind != "shot" for change in updates)
        changed_generations = set()
        for command in old_commands.values():
            if isinstance(command, CompleteFilmNarrationGeneration):
                candidate = next((
                    item for item in episode.generations if item.key == command.key
                ), None)
                if (
                    updates or added or prior is None
                    or not isinstance(candidate, CompleteFilmNarrationGeneration)
                    or film_narration_approval(prior, command)
                    != film_narration_approval(episode, candidate)
                ):
                    changed_generations.add(command.key)
                continue
            shot_id = (slots.get(command.draft_shot.slot)
                       if isinstance(command, CompleteFilmDraftGeneration)
                       else str(command.shot_id))
            if broadly_changed or shot_id in changed_shots:
                changed_generations.add(command.key)
            elif shot_id is not None and (update := story_shots.get(shot_id)) is not None:
                retained_frame = (
                    not inputs_changed and command.key in first_frame_keys
                    and command.execution.stage == "image_keyframe"
                    and "adopt_media" in committed.get(film_media_key(number, command.key), {})
                    and isinstance(update.before_text, ShotStoryText)
                    and isinstance(update.after, ShotStoryText)
                    and update.before_text.visual_description == update.after.visual_description
                    and update.before_text.image_prompt == update.after.image_prompt
                )
                if not retained_frame:
                    changed_generations.add(command.key)

        episode_key = film_episode_key(number)
        old_edit = committed.get(episode_key, {})
        if saved := old_edit.get("save_edit"):
            carried[episode_key] = {"save_edit": saved}
            if (
                not inputs_changed and not changed_shots and not updates and not added and prior
                and prior.clips == episode.clips and prior.generations == episode.generations
            ):
                carried[episode_key].update({
                    key: old_edit[key] for key in ("queue_export", "deliver") if key in old_edit
                })
        if inputs_changed or broadly_changed or changed_generations:
            unfinished = [
                old for old in old_commands.values()
                if (inputs_changed or old.key in changed_generations)
                and "generate_media" in committed.get(film_media_key(number, old.key), {})
                and "adopt_media" not in committed[film_media_key(number, old.key)]
            ]
            if any(
                old.model_dump(exclude=_GENERATION_CONFIRMATION_FIELDS)
                == candidate.model_dump(exclude=_GENERATION_CONFIRMATION_FIELDS)
                for old in unfinished for candidate in episode.generations
            ):
                raise state_conflict(
                    "COMPLETE_FILM_INPUT_CHANGED",
                    "创作依据已变化，需先复核原生成结果或调整生成要求，再确认新方案",
                )
        reusable = {
            command.key for command in episode.generations
            if (old := old_commands.get(command.key)) is not None
            and command.key not in changed_generations
            and old.model_dump(exclude={"after"}) == command.model_dump(exclude={"after"})
            and "generate_media" in committed.get(film_media_key(number, command.key), {})
        }
        for command in episode.generations:
            key = film_media_key(number, command.key)
            if (
                isinstance(command, CompleteFilmDraftGeneration) and command.first_frame
                and command.first_frame.source == "approved_plan_formal_keyframe"
                and command.first_frame.generation_key not in reusable
            ):
                reusable.discard(command.key)
            if command.key in reusable:
                carried[key] = committed[key]
                facts[key] = original_facts[key]
    if story is not None and not story_updates and not film.story_additions:
        carried[STORY_FLOW_KEY] = {"apply_story": {**story, "episodes": selected_story}}
    return carried, facts
