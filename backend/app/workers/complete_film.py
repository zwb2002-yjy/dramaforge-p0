"""Execute the domain actions of a confirmed complete-film plan."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.assets.script_import import parse_script_markdown, parse_serial_draft
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredFirstFrameBinding,
    DeliveredRenderMedia,
)
from app.contracts.domain_events import FormalSelected
from app.contracts.film_edit import FilmEditFork
from app.contracts.film_story_additions import FilmSceneAddition, FilmStoryAdditionReceipt
from app.contracts.film_story_updates import (
    FilmStoryText,
    FilmStoryUpdateReceipt,
    ShotStoryText,
    film_story_text_hash,
)
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGeneration,
    CompleteFilmGenerationFacts,
    CompleteFilmGenerationInput,
    CompleteFilmNarrationApproval,
    CompleteFilmNarrationGeneration,
    CompleteFilmSavedLastFrameProof,
    FilmClipTimingTarget,
)
from app.director.agent_source_basis import read_source_basis
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.complete_film_inputs import (
    require_complete_film_episode_input,
    require_open_film_generation_slot,
)
from app.director.complete_film_plan import (
    CompleteFilmEpisodeInput,
    CompleteFilmPlanInput,
    FilmStoryState,
    film_media_key,
    film_narration_approval,
    film_story_document,
    film_story_receipt_matches,
    freeze_timeline,
    materialize_film_generation,
    read_film_story_members,
    read_story_receipt,
    require_film_story_additions,
    require_film_story_updates,
)
from app.director.delivered_film import (
    delivered_film_input,
    delivered_first_frame,
    delivered_render_media,
    retained_film_deliveries,
)
from app.director.film_expression_receipts import (
    record_film_expressions,
    require_film_expression_receipt,
)
from app.director.film_expressions import read_film_expression_plan, require_film_expression_sources
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.planned_dispatch import require_planned_execution
from app.director.proposal_commands import (
    FILM_STORY_ADDITION_PAYLOAD,
    FILM_STORY_DOCUMENT_PAYLOAD,
    FILM_STORY_UPDATE_PAYLOAD,
    film_story_addition_id,
    film_story_document_id,
    require_film_story_document,
)
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_proposal import (
    ProposalItemInput,
    create_film_story_update_proposal,
    create_story_proposal,
)
from app.director.turn_service import DirectorTurnService
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_schema import normalize_timeline_for_save, timeline_hash
from app.execution.models import Artifact, NodeRun
from app.production.application.authorization import ProductionAuthorizations
from app.production.application.events import (
    append_delivery_facts_changed,
    append_production_notice,
)
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_frame_references import matches_film_last_frame
from app.production.film_port import (
    FilmProduction,
    require_delivered_first_frame,
    require_film_first_frame,
)
from app.production.film_voice import (
    FilmVoiceSelection,
    PlannedNarrationSelection,
    PlannedVoiceSelection,
    observe_film_narration,
    observe_film_voice,
    queue_film_narration,
    queue_film_voice,
    require_film_voice,
    resolve_film_narration_target,
)
from app.production.final_film import (
    get_final_film_status,
    queue_final_film_render,
)
from app.production.formal_selection import set_formal_keyframe, set_formal_video
from app.production.planned_selection import (
    PlannedTechnicalSelection,
    matches_planned_first_frame,
    observe_planned_selection,
    require_planned_selection,
)
from app.production.private_edit_provenance import approved_formal_reuse_grants
from app.production.series_delivery import verify_delivery_target
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS
from app.shared.story_expression import (
    FILM_EXPRESSION_PLAN,
    FILM_EXPRESSION_PROOF,
    FilmExpressionPlan,
)
from app.workbench.shot_service import ShotDesignService
from app.workers.render_context import freeze_planned_render_context


def _invalid(message: str) -> ValidationAppError:
    return ValidationAppError(message, details={"code": "COMPLETE_FILM_INPUT_INVALID"})


def _stale(message: str) -> ConflictError:
    return ConflictError(message, details={"code": "COMPLETE_FILM_INPUT_CHANGED"})


def _source_observations(
    timeline: dict[str, object],
    *,
    allow_generated_slot: bool = False,
) -> list[tuple[object, ...]]:
    raw_clips = timeline.get("clips")
    if timeline.get("schema_version") != 2 or not isinstance(raw_clips, list) or not raw_clips:
        raise _invalid("完整成片方案必须包含已锁定媒体的剪辑")
    observations: list[tuple[object, ...]] = []
    for clip in raw_clips:
        if not isinstance(clip, dict):
            raise _invalid("无效的方案剪辑片段")
        if clip.get("audio_id") is not None:
            observations.append((f"{clip['id']}:audio", str(clip["audio_id"])))
        audio_source = clip.get("audio_source")
        if allow_generated_slot and isinstance(audio_source, dict) and (
            audio_source.get("kind") == "generated_media"
        ):
            audio_source = None
        if audio_source is not None:
            audio_snapshot = clip.get("audio_selection_snapshot")
            if (
                not isinstance(audio_source, dict)
                or audio_source.get("kind") not in {"asset_version", "public_material"}
                or not isinstance(audio_snapshot, dict)
                or audio_snapshot.get("media_kind") != "audio"
                or not isinstance(audio_snapshot.get("artifact_id"), str)
                or not isinstance(audio_snapshot.get("artifact_hash"), str)
            ):
                raise _invalid("方案音轨缺少有效的冻结来源")
            observations.append((
                f"{clip['id']}:audio",
                {key: value for key, value in audio_source.items() if value is not None},
                audio_snapshot["artifact_id"], audio_snapshot["artifact_hash"], "audio",
            ))
        snapshot = clip.get("selection_snapshot")
        source = clip.get("source")
        if (
            isinstance(source, dict)
            and source.get("kind") == "generated_media"
            and allow_generated_slot
        ):
            continue
        if (
            not isinstance(source, dict)
            or source.get("kind")
            not in {
                "asset_version",
                "public_material",
                "shot_formal",
                "shot_formal_keyframe",
            }
            or not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("artifact_id"), str)
            or not isinstance(snapshot.get("artifact_hash"), str)
        ):
            raise _invalid("每个方案片段都必须指向确切的已许可媒体")
        observations.append(
            (
                clip.get("id"),
                {key: value for key, value in source.items() if value is not None},
                snapshot["artifact_id"],
                snapshot["artifact_hash"],
                snapshot.get("media_kind"),
            )
        )
    return observations


async def _assert_current_sources(
    session: AsyncSession,
    project_id: UUID,
    actor: User,
    film: CompleteFilmEpisodeInput,
    timeline: dict[str, object],
    delivered: DeliveredRenderMedia | None,
    original: DeliveredEpisodeEvidence | None,
) -> None:
    production = FilmProduction(session)
    if delivered is not None:
        await production.require_delivered_media(
            project_id=project_id, actor_id=actor.id, media=delivered,
        )
    # Only the verified original delivery can attest a previously selected historical source.
    saved = await production.original_delivery(
        project_id=project_id, evidence=original,
    ) if original is not None else None
    current = await freeze_timeline(
        session, project_id=project_id, actor=actor, film=film, production=production,
        delivered_media=delivered.bindings if delivered is not None else None,
        previous_timeline=saved.timeline if saved is not None else None,
    )
    if current != timeline:
        raise _stale("方案中的剪辑来源或内容已变更，需要重新确认")


async def _apply_story(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    film: CompleteFilmPlanInput,
    scope: PlannedExecution,
    expressions: FilmExpressionPlan | None,
) -> dict[str, object]:
    story_markdown = film.combined_story
    episodes = (
        parse_serial_draft(story_markdown)
        if project.work_type == "serial_comic"
        else [parse_script_markdown(story_markdown)]
    )
    if [parsed.episode_number for parsed in episodes] != [
        requested.episode_number for requested in film.episodes
    ] or any(not item.scenes or any(not scene.shots for scene in item.scenes) for item in episodes):
        raise _invalid("批准的每集剧本必须包含一致的集号、场景和镜头")
    if await session.scalar(select(Episode.id).where(Episode.project_id == project.id).limit(1)):
        raise _stale("项目已有剧本分集，此方案不能覆盖")
    if await session.scalar(
        select(ScriptDocument.id).where(ScriptDocument.project_id == project.id).limit(1),
    ):
        raise _stale("项目已有剧本原稿，此方案不能覆盖")
    async with session.begin_nested():
        proposal = await create_story_proposal(
            session,
            project_id=project.id,
            actor=actor,
            brief="",
            filename="approved-film.md",
            draft_text=story_markdown,
            idempotency_key=scope.command_key,
        )
        if any(
            item.command
            not in {
                "story.set_script_document",
                "story.upsert_episode",
                "story.upsert_scene",
                "story.upsert_shot",
            }
            or item.payload.get("action") != "create"
            for item in proposal.items
        ):
            raise _stale("此方案只可创建当前项目的新剧本")
        decisions = [
            ProposalDecision(item_id=item.id, decision="accepted") for item in proposal.items
        ]
        result = await ProposalService(session, actor=actor).partial_apply(
            project=project,
            proposal_id=proposal.proposal.id,
            apply_input=PartialApplyInput(decisions=decisions),
        )
        if result.failed or result.accepted != [decision.item_id for decision in decisions]:
            raise _stale("方案剧本未完整采用")
        script = await session.scalar(
            select(ScriptDocument).where(
                ScriptDocument.project_id == project.id,
                ScriptDocument.content_hash == sha256(story_markdown.encode()).hexdigest(),
            )
        )
        if script is None:
            raise _stale("无法确认采用后的剧本和分集")
        created = dict(
            (
                await session.execute(
                    select(Episode.episode_number, Episode.id).where(
                        Episode.project_id == project.id,
                    )
                )
            )
            .tuples()
            .all()
        )
        if set(created) != {item.episode_number for item in film.episodes}:
            raise _stale("实际创建的集号与批准方案不一致")
        evidence = {}
        for item in film.episodes:
            receipt = await read_story_receipt(
                session,
                project_id=project.id,
                episode_id=created[item.episode_number],
                script_id=script.id,
            )
            if expressions is not None and (proof := await record_film_expressions(
                session, scope=scope, document=script, frozen=expressions, story=receipt,
            )):
                receipt[FILM_EXPRESSION_PROOF] = proof.model_dump(mode="json")
            evidence[str(item.episode_number)] = {
                **receipt,
                "episode_draft_hash": sha256(item.story_markdown.encode()).hexdigest(),
            }
        result_receipt: dict[str, object] = {
            "proposal_id": str(proposal.proposal.id),
            "proposal_item_ids": [str(item_id) for item_id in result.accepted],
            "episodes": evidence,
        }
        result_receipt["document"] = film_story_document(result_receipt)
        return result_receipt


async def _story_states(
    session: AsyncSession, *, project_id: UUID, episode_ids: set[UUID],
) -> dict[UUID, FilmStoryState]:
    return {
        row.member.entity_id: row
        for episode_id in sorted(episode_ids)
        for row in await read_film_story_members(
            session, project_id=project_id, episode_id=episode_id, lock=False,
        )
    }


async def _lock_updated_story(
    session: AsyncSession, *, project_id: UUID, episode_ids: set[UUID], document: dict[str, object],
) -> None:
    script_id = UUID(str(document["script_document_id"]))
    for statement in (
        select(ScriptDocument.id).where(
            ScriptDocument.project_id == project_id, ScriptDocument.id == script_id,
        ).with_for_update(),
        select(Episode.id).where(
            Episode.project_id == project_id, Episode.id.in_(episode_ids),
        ).order_by(Episode.id).with_for_update(),
        select(Scene.id).join(Episode, Episode.id == Scene.episode_id).where(
            Episode.project_id == project_id, Scene.episode_id.in_(episode_ids),
        ).order_by(Scene.id).with_for_update(of=Scene),
        select(Shot.id).join(Scene, Scene.id == Shot.scene_id).where(
            Shot.project_id == project_id, Scene.episode_id.in_(episode_ids),
        ).order_by(Shot.id).with_for_update(of=Shot),
    ):
        await session.execute(statement)


async def _apply_story_updates(
    session: AsyncSession, *, actor: User, project: Project, scope: PlannedExecution,
    film: CompleteFilmPlanInput, story: dict[str, object],
) -> dict[str, object]:
    original = await session.scalar(select(DirectorBusinessFlowStepAttempt).where(
        DirectorBusinessFlowStepAttempt.project_id == scope.project_id,
        DirectorBusinessFlowStepAttempt.supervisor_run_id == scope.master_run_id,
        DirectorBusinessFlowStepAttempt.plan_id == scope.plan_id,
        DirectorBusinessFlowStepAttempt.plan_revision == scope.plan_revision,
        DirectorBusinessFlowStepAttempt.command_key == scope.command_key,
        DirectorBusinessFlowStepAttempt.action_key == "complete_film.apply_story",
        DirectorBusinessFlowStepAttempt.status == "succeeded",
    ))
    if original is not None:
        receipt = original.receipt_ref
        if not receipt or not (
            receipt.get("story_update_receipts") or receipt.get("story_addition_receipts")
        ):
            raise _stale("原改稿命令缺少实际回执")
        return dict(receipt)

    episodes = cast(dict[str, dict[str, object]], story["episodes"])
    document = film_story_document(story)
    touched = {
        *(update.before.episode_id for update in film.story_updates),
        *(addition.parent.episode_id for addition in film.story_additions),
    }
    async with session.begin_nested():
        await _lock_updated_story(
            session, project_id=project.id, episode_ids=touched, document=document,
        )
        await require_film_story_updates(
            session, project_id=project.id, film=film, story_before=story, lock=False,
        )
        await require_film_story_additions(
            session, project_id=project.id, film=film, story_before=story, lock=False,
        )
        for prior_episode in episodes.values():
            episode_id = UUID(str(prior_episode["episode_id"]))
            if episode_id in touched:
                current = await read_story_receipt(
                    session, project_id=project.id, episode_id=episode_id,
                    script_id=UUID(str(prior_episode["script_document_id"])), lock=False,
                )
                if not film_story_receipt_matches(prior_episode, current):
                    raise _stale("批准改稿的原分集已经变更")
        before = await _story_states(session, project_id=project.id, episode_ids=touched)
        operations: list[ProposalItemInput] = []
        body_episodes: set[UUID] = set()
        addition_ids = []
        for addition in film.story_additions:
            body_episodes.add(addition.parent.episode_id)
            positions: list[int | None] = (
                [None, *(shot.shot_number for shot in addition.shots)]
                if isinstance(addition, FilmSceneAddition) else [addition.shot.shot_number]
            )
            identities = []
            for position in positions:
                identity = film_story_addition_id(
                    project.id, scope.command_key, addition, position,
                )
                identities.append(identity)
                operations.append(ProposalItemInput(
                    command="story.upsert_scene" if position is None else "story.upsert_shot",
                    payload={
                        FILM_STORY_ADDITION_PAYLOAD: addition.model_dump(mode="json"),
                        "action": "create", "shot_number": position,
                    },
                    expected_target_version=None, rationale="新增已确认的场景或镜头",
                    action="create", key=str(identity),
                ))
            addition_ids.append((addition, identities))
        for update in film.story_updates:
            state = before[update.before.entity_id]
            if (
                isinstance(state.text, ShotStoryText) and isinstance(update.after, ShotStoryText)
                and state.text.visual_description == update.after.visual_description
                and state.text.dialogue == update.after.dialogue
            ):
                continue
            body_episodes.add(state.member.episode_id)
            operations.append(ProposalItemInput(
                command=f"story.upsert_{state.member.kind}",
                payload={
                    "action": "update", "episode_number": state.episode_number,
                    "scene_number": state.scene_number, "shot_number": state.shot_number,
                    FILM_STORY_UPDATE_PAYLOAD: update.model_dump(mode="json"),
                },
                expected_target_version=state.member.version, rationale="应用已确认的正文改动",
                action="update", key=str(state.member.entity_id),
            ))
        for episode in film.episodes:
            prior = episodes[str(episode.episode_number)]
            draft_hash = sha256(episode.story_markdown.encode()).hexdigest()
            if (
                UUID(str(prior["episode_id"])) not in body_episodes
                and prior["episode_draft_hash"] != draft_hash
            ):
                raise _stale("非正文改动改变了原剧本段落")
        proposal_receipt: dict[str, object] = {}
        item_ids: dict[str, UUID] = {}
        final_document = document
        if operations:
            raw_text = film.combined_story
            original_document = await require_film_story_document(
                session, scope=scope, raw_before=document,
            )
            document_changed = raw_text != original_document.raw_text
            if document_changed:
                operations.insert(0, ProposalItemInput(
                    command="story.set_script_document", payload={
                        "action": "update", "raw_text": raw_text,
                        "content_hash": sha256(raw_text.encode()).hexdigest(),
                        FILM_STORY_DOCUMENT_PAYLOAD: document,
                    }, expected_target_version=None, rationale="保存现有剧本的批准改稿",
                    action="update", key="script_document",
                ))
            proposal = await create_film_story_update_proposal(
                session, project=project, actor=actor, command_key=scope.command_key,
                operations=operations,
            )
            selected = [ProposalDecision(item_id=item.id, decision="accepted")
                        for item in proposal.items]
            result = await ProposalService(
                session, actor=actor, planned_story_execution=scope,
            ).partial_apply(
                project=project, proposal_id=proposal.proposal.id,
                apply_input=PartialApplyInput(decisions=selected),
            )
            if result.failed or result.accepted != [decision.item_id for decision in selected]:
                raise _stale("改稿正文未能完整采用")
            proposal_receipt = {
                "proposal_id": str(proposal.proposal.id),
                "proposal_item_ids": [str(item) for item in result.accepted],
            }
            item_ids = {str(item.payload["key"]): item.id for item in proposal.items}
            if document_changed:
                script = await session.get(ScriptDocument, film_story_document_id(scope))
                if script is None or script.raw_text != raw_text:
                    raise _stale("无法核对已经保存的剧本原文")
                final_document = {
                    "script_document_id": str(script.id), "script_version": script.version,
                    "story_hash": script.content_hash,
                }

        current_states = await _story_states(session, project_id=project.id, episode_ids=touched)
        for update in film.story_updates:
            after = update.after
            current_state = current_states[update.before.entity_id]
            previous = current_state.text
            if not isinstance(after, ShotStoryText) or not isinstance(previous, ShotStoryText):
                continue
            image = after.image_prompt if after.image_prompt != previous.image_prompt else None
            video = after.video_prompt if after.video_prompt != previous.video_prompt else None
            if image is not None or video is not None:
                await ShotDesignService(
                    session, save_effects_factory=DirectorTurnService,
                ).update_shot_design(
                    project_id=project.id, shot_id=update.before.entity_id, actor=actor,
                    expected_version=current_state.member.version,
                    image_prompt=image, video_prompt=video,
                )

        after_states = await _story_states(session, project_id=project.id, episode_ids=touched)
        additions = []
        for addition, identities in addition_ids:
            added = [after_states[identity].member for identity in identities]
            expected: list[FilmStoryText] = (
                [addition.text, *(shot.text for shot in addition.shots)]
                if isinstance(addition, FilmSceneAddition) else [addition.shot.text]
            )
            if any(member.version != 1 or member.text_hash != film_story_text_hash(content)
                   for member, content in zip(added, expected, strict=True)):
                raise _stale("实际创建的内容与批准的新增段落不一致")
            additions.append(FilmStoryAdditionReceipt(
                addition=addition, members=tuple(added),
                proposal_item_ids=tuple(item_ids[str(identity)] for identity in identities),
            ).model_dump(mode="json"))
        changes = []
        for update in film.story_updates:
            actual = after_states[update.before.entity_id]
            if actual.member.version <= update.before.version or (
                actual.member.text_hash != film_story_text_hash(update.after)
            ):
                raise _stale("已保存正文或提示词与批准的改稿不一致")
            changes.append(FilmStoryUpdateReceipt(
                before=update.before, after=actual.member,
                proposal_item_id=item_ids.get(str(actual.member.entity_id)),
            ).model_dump(mode="json", exclude_none=True))
        final_episodes = dict(episodes)
        for episode in film.episodes:
            key = str(episode.episode_number)
            prior = episodes[key]
            episode_id = UUID(str(prior["episode_id"]))
            if episode_id not in touched:
                continue
            source = final_document if episode_id in body_episodes else prior
            final_episodes[key] = {
                **await read_story_receipt(
                    session, project_id=project.id, episode_id=episode_id,
                    script_id=UUID(str(source["script_document_id"])), lock=False,
                ),
                "episode_draft_hash": sha256(episode.story_markdown.encode()).hexdigest(),
            }
        if not operations:
            await append_delivery_facts_changed(session, project_id=project.id, actor_id=actor.id)
        return {
            **proposal_receipt, "document": final_document, "episodes": final_episodes,
            "story_update_receipts": changes, "story_update_command_key": scope.command_key,
            **({"story_addition_receipts": additions} if additions else {}),
        }


def _prior(receipts: dict[str, dict[str, object]], step: str) -> dict[str, object]:
    if not (receipt := receipts.get(step)):
        raise _invalid("缺少此方案的前置执行回执")
    return receipt


async def _require_story_receipt(
    session: AsyncSession,
    project_id: UUID,
    story: dict[str, object],
    *,
    all_shot_versions: bool = True,
) -> UUID:
    episode_id = UUID(str(story["episode_id"]))
    current = await read_story_receipt(
        session,
        project_id=project_id,
        episode_id=episode_id,
        script_id=UUID(str(story["script_document_id"])),
    )
    if not film_story_receipt_matches(story, current, ignore_shot_versions=not all_shot_versions):
        raise _stale("方案创建的剧本已变更，需要重新确认")
    return episode_id


async def _generate_media(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    plan: DirectorMasterRunPlan,
    scope: PlannedExecution,
    generation: CompleteFilmGenerationInput,
    generation_facts: object,
    story: dict[str, object],
    first_frame_receipt: dict[str, object] | None,
    original_frame: DeliveredFirstFrameBinding | None,
) -> dict[str, object]:
    await _require_story_receipt(session, scope.project_id, story, all_shot_versions=False)
    accepted_at = await session.scalar(
        select(DirectorProposalItem.decided_at).where(
            DirectorProposalItem.id == plan.decision_ref,
            DirectorProposalItem.project_id == scope.project_id,
        )
    )
    if accepted_at is None:
        raise _stale("当前计划缺少用户的原批准事实")
    expires_at = accepted_at.replace(tzinfo=accepted_at.tzinfo or UTC) + timedelta(hours=1)
    if expires_at <= datetime.now(UTC):
        raise _stale("本次生成授权已过期，请重新核对方案。")
    if isinstance(generation, CompleteFilmNarrationGeneration):
        return await queue_film_narration(
            session, project=project, scope=scope, generation=generation,
            facts=CompleteFilmGenerationFacts.model_validate(generation_facts), story=story,
        )
    if isinstance(generation, CompleteFilmDraftGeneration) and isinstance(
        generation.execution, CompleteFilmDraftVoiceExecution,
    ):
        voice_shot_id = _generation_target(generation, story)
        voice_version = cast(dict[str, int], story["shot_versions"]).get(str(voice_shot_id))
        if voice_shot_id is None or voice_version is None:
            raise _stale("配音缺少本集采用后的镜头身份。")
        await require_open_film_generation_slot(
            session, project_id=scope.project_id, run_id=scope.master_run_id,
            episode_number=cast(int, story["episode_number"]), generation_key=generation.key,
            shot_id=UUID(voice_shot_id), stage="voice", production=ProductionRunFacts(session),
        )
        return await queue_film_voice(
            session, scope=scope, generation=generation,
            facts=CompleteFilmGenerationFacts.model_validate(generation_facts),
            shot_id=UUID(voice_shot_id), shot_version=voice_version, story=story,
        )
    shot_id, body = await materialize_film_generation(
        FilmProduction(session),
        actor=actor,
        project=project,
        generation=generation,
        story_receipt=story,
        facts=generation_facts,
        scope=scope,
        first_frame_receipt=first_frame_receipt,
        delivered_first_frame=original_frame,
    )
    expected_version = cast(dict[str, int], story["shot_versions"]).get(str(shot_id))
    if first_frame_receipt is not None and expected_version is not None:
        source_version = first_frame_receipt.get("shot_version")
        if type(source_version) is not int:
            raise _stale("首帧采用回执缺少镜头版本")
        expected_version = max(expected_version, source_version)
    if (
        str(shot_id) not in cast(list[str], story["shot_ids"])
        or body.expected_shot_version != expected_version
        or body.stage != generation.execution.stage
    ):
        raise _stale("方案的生成范围与已采用剧本不一致")
    episode_number = story.get("episode_number")
    if type(episode_number) is not int:
        raise _stale("待生产镜头缺少原分集回执")
    await require_open_film_generation_slot(
        session, project_id=scope.project_id, run_id=scope.master_run_id,
        episode_number=episode_number, generation_key=generation.key,
        shot_id=shot_id, stage=body.stage, production=ProductionRunFacts(session),
    )
    authorizations = ProductionAuthorizations(session)
    authorization_id = await authorizations.approve_user_action(
        actor=actor,
        project_id=scope.project_id,
        shot_id=shot_id,
        decision_id=uuid5(NAMESPACE_URL, f"{plan.decision_ref}:{scope.command_key}"),
        body=body,
        expires_at=expires_at,
    )
    dispatched = await authorizations.submit(
        actor=actor,
        project_id=scope.project_id,
        authorization_id=authorization_id,
        planned_execution=scope,
    )
    return {
        **dispatched.model_dump(mode="json"),
        "execution": scope.model_dump(mode="json"),
        "authorization_id": str(authorization_id),
        "stage": body.stage,
        "shot_id": str(shot_id),
        "input_shot_version": body.expected_shot_version,
        "story": story,
    }


async def _adopt_media(
    session: AsyncSession,
    *,
    scope: PlannedExecution,
    generation: CompleteFilmGenerationInput,
    story: dict[str, object],
    accepted: dict[str, object],
    first_frame_receipt: dict[str, object] | None,
    original_frame: DeliveredFirstFrameBinding | None,
    narration_scope: CompleteFilmNarrationApproval | None = None,
    last_frame: CompleteFilmSavedLastFrameProof | None = None,
) -> dict[str, object] | None:
    if isinstance(generation, CompleteFilmNarrationGeneration):
        if narration_scope is None:
            raise _stale("独立旁白缺少已批准的段落和区间。")
        target = await resolve_film_narration_target(
            session, project_id=scope.project_id, story=story, approval=narration_scope,
        )
        if (
            accepted.get("stage") != "voice" or "shot_id" in accepted
            or accepted.get("narration_target") != target.model_dump(mode="json")
        ):
            raise _stale("旁白回执与已批准的段落身份不一致。")
        narrated = await observe_film_narration(
            session, scope=scope, origin=PlannedExecution.model_validate(accepted["execution"]),
            node_run_id=UUID(str(accepted["node_run_id"])), target=target,
        )
        if narrated is None:
            return None
        return {
            "node_run_id": str(narrated.candidate_node_run_id),
            "artifact_id": str(narrated.artifact_id), "artifact_hash": narrated.artifact_hash,
            "voice_selection": narrated.model_dump(mode="json"),
        }
    expected_id = _generation_target(generation, story)
    if (
        isinstance(generation, CompleteFilmGeneration)
        and accepted.get("plan_fingerprint") != generation.execution.plan_fingerprint
    ):
        raise _stale("生成回执与原批准方案不一致")
    expected_version = cast(dict[str, int], story["shot_versions"]).get(str(expected_id))
    stage = generation.execution.stage
    candidate_id = UUID(str(accepted["node_run_id"]))
    if stage == "voice":
        if expected_id is None or expected_version is None or (
            accepted.get("stage") != "voice" or accepted.get("shot_id") != expected_id
            or accepted.get("input_shot_version") != expected_version
        ):
            raise _stale("配音回执与已批准的镜头版本不一致。")
        voice = await observe_film_voice(
            session, scope=scope, origin=PlannedExecution.model_validate(accepted["execution"]),
            shot_id=UUID(expected_id), shot_version=expected_version, node_run_id=candidate_id,
        )
        if voice is None:
            return None
        return {
            "shot_id": expected_id, "shot_version": expected_version,
            "node_run_id": str(candidate_id), "artifact_id": str(voice.artifact_id),
            "artifact_hash": voice.artifact_hash, "voice_selection": voice.model_dump(mode="json"),
        }
    if (first_frame_receipt is not None or original_frame is not None) and (
        expected_id is not None and expected_version is not None
    ):
        if original_frame is not None:
            reference, source_version = await require_delivered_first_frame(
                session, project_id=scope.project_id, actor_id=scope.actor_id,
                shot_id=UUID(expected_id), binding=original_frame,
            )
        else:
            reference, source_version = await require_film_first_frame(
                session, scope=scope, shot_id=UUID(expected_id), receipt=first_frame_receipt,
            )
        expected_version = max(expected_version, source_version)
        workbench = await session.scalar(
            select(NodeRun.input_snapshot["workbench_plan"])
            .where(
                NodeRun.id == candidate_id,
                NodeRun.project_id == scope.project_id,
            )
            .with_for_update(read=True)
        )
        if (
            reference.artifact_id is None
            or reference.fingerprint is None
            or not matches_planned_first_frame(
                workbench,
                artifact_id=reference.artifact_id,
                artifact_hash=reference.fingerprint,
                mime_type=reference.mime_type, allow_saved_last_frame=last_frame is not None,
            )
            or last_frame is not None and not matches_film_last_frame(workbench, last_frame)
        ):
            raise _stale("原视频任务没有使用已批准的首帧和适用的尾帧")
    if (
        expected_id is None
        or expected_version is None
        or accepted.get("stage") != stage
        or accepted.get("shot_id") != expected_id
        or accepted.get("input_shot_version") != expected_version
    ):
        raise _stale("生成回执与原批准方案不一致")
    evidence = await observe_planned_selection(
        session,
        scope=scope,
        origin=PlannedExecution.model_validate(accepted["execution"]),
        shot_id=UUID(expected_id),
        input_shot_version=expected_version,
        candidate_node_run_id=candidate_id,
        stage=stage,
    )
    if evidence is None:
        return None
    select_formal = set_formal_video if stage == "video" else set_formal_keyframe
    shot = await select_formal(
        session,
        project_id=scope.project_id,
        shot_id=evidence.shot_id,
        artifact_id=evidence.artifact_id,
        expected_shot_version=evidence.input_shot_version,
        technical_selection=evidence if evidence.selection_origin == "technical" else None,
    )
    await append_production_notice(
        session,
        project_id=scope.project_id,
        actor_id=scope.actor_id,
        notice=FormalSelected(
            shot_id=shot.id,
            shot_version=shot.version,
            artifact_id=evidence.artifact_id,
            stage=stage,
        ),
    )
    return {
        "shot_id": str(shot.id),
        "shot_version": shot.version,
        "node_run_id": str(evidence.candidate_node_run_id),
        "artifact_id": str(evidence.artifact_id),
        "artifact_hash": evidence.artifact_hash,
        "selection_origin": evidence.selection_origin,
        "human_review_decision_id": (
            str(evidence.human_review_decision_id) if evidence.human_review_decision_id else None
        ),
        "technical_selection": evidence.model_dump(mode="json"),
    }


async def _resolve_generated_clips(
    session: AsyncSession,
    project_id: UUID,
    frozen: dict[str, object],
    adopted: dict[str, PlannedTechnicalSelection],
    voices: dict[str, FilmVoiceSelection],
) -> dict[str, object]:
    if not adopted and not voices:
        return frozen
    rows = await session.scalars(
        select(Artifact)
        .where(
            Artifact.id.in_(
                {selection.artifact_id for selection in adopted.values()}
                | {voice.artifact_id for voice in voices.values()},
            ),
            Artifact.project_id == project_id,
            Artifact.storage_state == "available",
            Artifact.deleted_at.is_(None),
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    artifacts = {artifact.id: artifact for artifact in rows}
    clips = [dict(clip) for clip in cast(list[dict[str, object]], frozen["clips"])]
    bound_audio = {}
    for clip_ordinal, clip in enumerate(clips):
        audio = clip.get("audio_source")
        if isinstance(audio, dict) and audio.get("kind") == "generated_media":
            generation_key = str(audio.get("generation_key"))
            voice = voices.get(generation_key)
            if voice is None:
                raise _stale("时间线缺少已批准配音的原产物回执。")
            await require_film_voice(session, voice)
            audio_artifact = artifacts.get(voice.artifact_id)
            if audio_artifact is None or audio_artifact.duration_seconds is None:
                raise _stale("新配音缺少可核对的实际时长。")
            voice_duration = float(audio_artifact.duration_seconds)
            clip_duration = float(str(clip["duration_seconds"]))
            if isinstance(voice, PlannedNarrationSelection):
                narration_scope = voice.narration_target.approval
                subtitle = clip.get("subtitle")
                if (
                    clip["id"] != f"film-clip-{narration_scope.clip_ordinal}"
                    or clip_duration != narration_scope.clip_duration_seconds
                    or not isinstance(subtitle, str)
                    or sha256(subtitle.encode("utf-8")).hexdigest() != narration_scope.text_hash
                ):
                    raise _stale("旁白音轨不属于本集批准的片段和字幕。")
            if voice_duration > clip_duration + 0.001:
                raise ValidationAppError(
                    "生成的配音长于本段画面，请调整片段时长后重新确认剪辑。",
                    details={
                        "code": "COMPLETE_FILM_VOICE_DURATION_MISMATCH",
                        **({"shot_id": str(voice.shot_id)}
                           if isinstance(voice, PlannedVoiceSelection) else {}),
                        "voice_duration_seconds": voice_duration,
                        "clip_duration_seconds": clip_duration,
                        "clip_timing_target": FilmClipTimingTarget(
                            clip_ordinal=clip_ordinal, generation_key=generation_key,
                            audio_kind=(
                                "narration" if isinstance(voice, PlannedNarrationSelection)
                                else "shot_voice"
                            ),
                        ).model_dump(mode="json"),
                    },
                )
            clip.pop("audio_source")
            clip["audio_id"] = str(voice.artifact_id)
            bound_audio[f"{clip['id']}:audio"] = str(voice.artifact_id)
    bound: dict[object, tuple[str, str]] = {}
    for clip in clips:
        source = cast(dict[str, object], clip["source"])
        if source.get("kind") != "generated_media":
            continue
        evidence = adopted.get(str(source.get("generation_key")))
        if evidence is None:
            raise _stale("生成片段缺少本集确切的采用回执")
        artifact = artifacts.get(evidence.artifact_id)
        media_kind = "video" if evidence.stage == "video" else "image"
        if (
            artifact is None
            or artifact.artifact_type != media_kind
            or artifact.content_hash != evidence.artifact_hash
        ):
            raise _stale("方案正式选用的媒体已不可用")
        start = float(str(clip.get("source_in_seconds", 0)))
        out = clip.get("source_out_seconds")
        end = float(str(out or 0))
        duration = float(str(clip["duration_seconds"]))
        if media_kind == "image" and (start != 0 or out is not None or duration <= 0):
            raise _invalid("静态关键帧仅支持已批准的正显示时长")
        if media_kind == "video" and (
            artifact.duration_seconds is None
            or max(end, start + duration) > float(artifact.duration_seconds) + 0.001
        ):
            raise _invalid("生成视频的实际时长不足以使用原方案的裁切范围")
        clip["source"] = {
            "kind": "shot_formal" if media_kind == "video" else "shot_formal_keyframe",
            "shot_id": str(evidence.shot_id),
            "artifact_id": str(evidence.artifact_id),
        }
        bound[clip["id"]] = (str(evidence.artifact_id), evidence.artifact_hash)
    resolved = await normalize_timeline_for_save(
        session,
        project_id=project_id,
        timeline={**frozen, "clips": clips},
        previous_timeline=frozen,
    )
    approved = _source_observations(frozen, allow_generated_slot=True)
    current = _source_observations(resolved)
    if [observed for observed in current
        if observed[0] not in bound and observed[0] not in bound_audio] != approved or {
        observed[0]: observed[2:4] for observed in current if observed[0] in bound
    } != bound or {
        observed[0]: observed[1] for observed in current if observed[0] in bound_audio
    } != bound_audio:
        raise _stale("剪辑媒体与批准的实际来源不一致")
    return resolved


async def _save_edit(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    story: dict[str, object],
    title: str,
    timeline: dict[str, object],
    prior_edit: dict[str, object] | None,
    fork_edit_from: FilmEditFork | None = None,
) -> dict[str, object]:
    episode_id = await _require_story_receipt(session, project.id, story)
    adapter = EditingAdapter(session)
    async with session.begin_nested():
        if fork_edit_from is not None:
            await adapter.require_fork_source(
                project_id=project.id, episode_id=episode_id,
                edit_session_id=fork_edit_from.edit_session_id,
                timeline_version=fork_edit_from.timeline_version,
                expected_timeline_hash=fork_edit_from.timeline_hash,
            )
        if prior_edit is not None:
            edit = await _load_saved_edit(session, project.id, prior_edit)
            if fork_edit_from is not None and edit.id == fork_edit_from.edit_session_id:
                raise _stale("原剪辑不能作为新方案的写入目标")
            if edit.episode_id != episode_id:
                raise _stale("上一版已保存剪辑对应其他集")
        else:
            existing = await session.scalar(
                select(EditSession.id)
                .where(
                    EditSession.project_id == project.id,
                    EditSession.episode_id == episode_id,
                )
                .limit(1)
            )
            if existing is not None and fork_edit_from is None:
                raise _stale("该集已有剪辑，此方案不能覆盖")
            edit = await adapter.create_session(
                project_id=project.id,
                user_id=actor.id,
                name=title,
                episode_id=episode_id,
            )
        saved = await adapter.save_timeline(
            project_id=project.id,
            session_id=edit.id,
            timeline=timeline,
            expected_session_version=edit.version,
        )
        if _source_observations(saved.timeline) != _source_observations(timeline):
            raise _stale("保存时发现方案授权的媒体来源已变更")
        if prior_edit is not None:
            await DirectorTurnService(session).mark_scope_stale(
                project_id=project.id,
                scope_type="edit_session",
                scope_entity_id=saved.id,
                reason=f"User approved Save of EditSession version {saved.version} in a film plan.",
            )
        await append_delivery_facts_changed(session, project_id=project.id, actor_id=actor.id)
        return {
            "episode_id": str(episode_id),
            "edit_session_id": str(saved.id),
            "timeline_version": saved.version,
            "timeline_hash": timeline_hash(saved.timeline),
            **({"fork_edit_from": fork_edit_from.model_dump(mode="json")}
               if fork_edit_from is not None else {}),
        }


async def _load_saved_edit(
    session: AsyncSession,
    project_id: UUID,
    saved: dict[str, object],
) -> EditSession:
    edit = await session.scalar(
        select(EditSession)
        .where(
            EditSession.id == UUID(str(saved["edit_session_id"])),
            EditSession.project_id == project_id,
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        edit is None
        or str(edit.episode_id) != saved["episode_id"]
        or edit.version != saved["timeline_version"]
        or timeline_hash(edit.timeline) != saved["timeline_hash"]
    ):
        raise _stale("已保存的剪辑版本已改变，需要重新确认导出")
    return edit


async def _queue_export(
    session: AsyncSession,
    *,
    scope: PlannedExecution,
    plan: DirectorMasterRunPlan,
    episode_number: int,
    saved: dict[str, object],
    timeline: dict[str, object],
    story: dict[str, object],
    title: str,
    technical_selections: tuple[PlannedTechnicalSelection, ...],
    voice_selections: tuple[FilmVoiceSelection, ...],
) -> dict[str, object]:
    edit = await _load_saved_edit(session, scope.project_id, saved)
    render_context = await freeze_planned_render_context(
        session, scope=scope, plan=plan, episode_number=episode_number,
        edit_session_id=edit.id, timeline_version=edit.version,
        timeline_hash=timeline_hash(edit.timeline),
    )
    job = await queue_final_film_render(
        session,
        project_id=scope.project_id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=scope.actor_id,
        idempotency_key=scope.command_key,
        name=title,
        planned_execution=scope,
        technical_selections=technical_selections,
        delivered_media=delivered_render_media(plan.plan_data, episode_number),
        render_context=render_context,
        formal_reuse=approved_formal_reuse_grants(timeline),
    )
    render_run = await session.get(NodeRun, job.node_run_id)
    if render_run is None:
        raise _stale("导出任务缺少原排队回执。")
    render_run.input_snapshot = {
        **render_run.input_snapshot,
        "voice_selections": [voice.model_dump(mode="json") for voice in voice_selections],
    }
    original_media = delivered_render_media(plan.plan_data, episode_number)
    if original_media is not None:
        original = await FilmProduction(session).original_delivery(
            project_id=scope.project_id, evidence=original_media.original,
        )
        audio_ids = {str(binding.artifact_id) for binding in original_media.bindings.values()
                     if binding.source_kind in {"shot_voice", "episode_narration"}}
        render_run.input_snapshot = {
            **render_run.input_snapshot,
            "delivered_voice_selections": [item for item in original.voice_selections
                                           if item.get("artifact_id") in audio_ids],
        }
    return {**saved, "node_run_id": str(job.node_run_id), "story": story}


async def _deliver(
    session: AsyncSession,
    *,
    project_id: UUID,
    queued: dict[str, object],
    require_subtitles: bool,
) -> dict[str, object] | None:
    node_run_id = UUID(str(queued["node_run_id"]))
    job = await get_final_film_status(session, project_id=project_id, node_run_id=node_run_id)
    if (
        str(job.edit_session_id) != queued["edit_session_id"]
        or job.timeline_version != queued["timeline_version"]
        or job.timeline_hash != queued["timeline_hash"]
        or str(job.episode_id) != queued["episode_id"]
    ):
        raise _stale("成片任务与本方案保存的剪辑版本不符")
    if job.status in {"queued", "running", "cancel_requested"}:
        return None
    if job.status != "completed" or job.export_id is None or job.episode_id is None:
        raise ValidationAppError(
            "成片任务没有完成可验证的导出",
            details={"code": job.error_code or "COMPLETE_FILM_EXPORT_FAILED", "status": job.status},
        )
    verified = await verify_delivery_target(
        session,
        project_id=project_id,
        episode_id=job.episode_id,
        edit_session_id=job.edit_session_id,
        timeline_version=job.timeline_version,
        export_id=job.export_id,
        require_subtitles=require_subtitles,
    )
    if verified.blockers or verified.render_node_run_id != node_run_id:
        raise ValidationAppError(
            "当前剪辑版本和所需交付文件尚未通过校验",
            details={"code": "COMPLETE_FILM_DELIVERY_UNVERIFIED", "blockers": verified.blockers},
        )
    return {
        **queued,
        "export_id": str(verified.export_id),
        "artifact_id": str(verified.mp4_artifact_id),
        "mp4_content_hash": verified.mp4_content_hash,
        **(
            {
                "subtitle_artifact_id": str(verified.srt_artifact_id),
                "srt_content_hash": verified.srt_content_hash,
            }
            if verified.srt_artifact_id is not None
            else {}
        ),
    }


async def execute_complete_film_step(
    session: AsyncSession,
    *,
    actor: User,
    project: Project,
    plan: DirectorMasterRunPlan,
    control_epoch: int,
    step_key: str,
    episode_number: int | None,
    generation_key: str | None,
    receipts: dict[str, dict[str, object]],
    command_key: str,
) -> dict[str, object] | None:
    """Run one registered action. The caller commits it together with its receipt."""
    content = plan.plan_data.get("complete_film")
    timelines = plan.plan_data.get("timelines")
    versions = plan.plan_data.get("input_versions")
    if (
        not isinstance(content, dict)
        or not isinstance(timelines, dict)
        or not isinstance(versions, dict)
        or type(versions.get("project")) is not int
    ):
        raise _invalid("完整成片方案缺少版本、剧本或剪辑")
    film = CompleteFilmPlanInput.model_validate(content)
    scope = PlannedExecution(
        project_id=project.id,
        workspace_id=project.workspace_id,
        actor_id=actor.id,
        master_run_id=plan.master_run_id,
        plan_id=plan.id,
        plan_revision=plan.revision,
        plan_hash=plan.plan_hash,
        control_epoch=control_epoch,
        project_version=versions["project"],
        command_key=command_key,
    )
    await require_planned_execution(session, scope)
    if step_key == "apply_story":
        if episode_number is not None or generation_key is not None:
            raise _invalid("剧本方案必须按作品一次采用")
        expressions = read_film_expression_plan(plan.plan_data, film)
        if expressions is not None and (
            film.story_updates or film.story_additions or "prior_story" in receipts
        ):
            raise _invalid("旧稿和局部改稿不能凭新计划继承逐点证据。")
        if film.story_updates or film.story_additions:
            story_before = plan.plan_data.get("story_before")
            if not isinstance(story_before, dict) or "prior_story" in receipts:
                raise _invalid("正式改稿缺少原采用剧本和版本")
            return await _apply_story_updates(
                session, actor=actor, project=project, scope=scope,
                film=film, story=story_before,
            )
        if previous_story := receipts.get("prior_story"):
            previous_episodes = previous_story.get("episodes")
            if not isinstance(previous_episodes, dict) or set(previous_episodes) != {
                str(episode.episode_number) for episode in film.episodes
            }:
                raise _stale("原剧本回执的集号与此方案不一致")
            for planned_episode in film.episodes:
                old = _prior(previous_episodes, str(planned_episode.episode_number))
                if (
                    old.get("episode_draft_hash")
                    != sha256(planned_episode.story_markdown.encode()).hexdigest()
                ):
                    raise _stale("此方案剧本与原采用回执不一致")
            return previous_story
        if expressions is not None:
            await require_film_expression_sources(
                session, project=project, actor=actor, frozen=expressions,
                sources=read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS)),
            )
        return await _apply_story(
            session, actor=actor, project=project, film=film, scope=scope, expressions=expressions,
        )
    episode = next((item for item in film.episodes if item.episode_number == episode_number), None)
    if episode is None:
        raise _invalid("成片步骤缺少已批准的集号")
    timeline = _episode_timeline(timelines, episode)
    story = _prior(receipts, "apply_story")
    if (
        story.get("episode_number") != episode.episode_number
        or story.get("episode_draft_hash") != sha256(episode.story_markdown.encode()).hexdigest()
    ):
        raise _stale("本集步骤与剧本采用回执不一致")
    await require_complete_film_episode_input(session, plan=plan, story=story)
    if FILM_EXPRESSION_PLAN in plan.plan_data:
        require_film_expression_receipt(
            story, FilmExpressionPlan.model_validate(plan.plan_data[FILM_EXPRESSION_PLAN]),
            plan_id=plan.id, plan_revision=plan.revision, plan_hash=plan.plan_hash,
        )
    if step_key in {"generate_media", "adopt_media"}:
        generation = next(
            (item for item in episode.generations if item.key == generation_key), None
        )
        if generation is None:
            raise _invalid("成片步骤缺少此集已批准的生成槽")
        first_frame_receipt = (
            _prior(receipts, f"adopt_media:{generation.first_frame.generation_key}")
            if isinstance(generation, CompleteFilmDraftGeneration) and generation.first_frame
            and generation.first_frame.source == "approved_plan_formal_keyframe"
            else None
        )
        original_frame = delivered_first_frame(
            delivered_film_input(plan.plan_data), episode_number=episode.episode_number,
            generation=generation,
        ) if isinstance(generation, CompleteFilmDraftGeneration) else None
        facts = plan.plan_data.get("generation_facts")
        generation_facts = (
            facts.get(film_media_key(episode.episode_number, generation.key))
            if isinstance(facts, dict) else None
        )
        if step_key == "generate_media":
            if not isinstance(facts, dict):
                raise _invalid("方案缺少已批准的生成事实")
            return await _generate_media(
                session,
                actor=actor,
                project=project,
                plan=plan,
                scope=scope,
                generation=generation,
                generation_facts=generation_facts,
                story=story,
                first_frame_receipt=first_frame_receipt,
                original_frame=original_frame,
            )
        last_frame = None
        if isinstance(generation, CompleteFilmDraftGeneration) and generation.last_frame:
            reference = CompleteFilmGenerationFacts.model_validate(generation_facts).reference_scope
            last_frame = reference.last_frame if reference is not None else None
            if last_frame is None or last_frame.selection != generation.last_frame:
                raise _stale("视频没有已批准的尾帧保存版本")
        return await _adopt_media(
            session,
            scope=scope,
            generation=generation,
            story=story,
            accepted=_prior(receipts, "generate_media"),
            first_frame_receipt=first_frame_receipt,
            original_frame=original_frame,
            narration_scope=film_narration_approval(episode, generation)
            if isinstance(generation, CompleteFilmNarrationGeneration) else None,
            last_frame=last_frame,
        )
    if generation_key is not None:
        raise _invalid("分集剪辑与交付步骤不能绑定单镜生成槽")
    if step_key in {"save_edit", "queue_export", "deliver"}:
        if episode.fork_edit_from is not None:
            await EditingAdapter(session).require_fork_source(
                project_id=project.id, episode_id=UUID(str(story["episode_id"])),
                edit_session_id=episode.fork_edit_from.edit_session_id,
                timeline_version=episode.fork_edit_from.timeline_version,
                expected_timeline_hash=episode.fork_edit_from.timeline_hash,
            )
            if step_key != "save_edit":
                cut = _prior(
                    receipts, "save_edit" if step_key == "queue_export" else "queue_export",
                )
                if (
                    cut.get("edit_session_id") == str(episode.fork_edit_from.edit_session_id)
                    or cut.get("fork_edit_from") != episode.fork_edit_from.model_dump(mode="json")
                ):
                    raise _stale("另建剪辑回执未绑定已批准的新会话")
        original = None
        if origin := delivered_film_input(plan.plan_data):
            original = next(
                (item for item in origin.episodes if item.episode_number == episode.episode_number),
                None,
            )
            if original is None:
                raise _stale("原作交付记录缺少此分集。")
        await _assert_current_sources(
            session, project.id, actor, episode, timeline,
            delivered_render_media(plan.plan_data, episode.episode_number),
            original,
        )
        adopted: dict[str, PlannedTechnicalSelection] = {}
        voices: dict[str, FilmVoiceSelection] = {}
        shot_versions = dict(cast(dict[str, int], story["shot_versions"]))
        for item in episode.generations:
            receipt = _prior(receipts, f"adopt_media:{item.key}")
            if isinstance(item, CompleteFilmNarrationGeneration):
                narration = PlannedNarrationSelection.model_validate(receipt.get("voice_selection"))
                current = await resolve_film_narration_target(
                    session, project_id=project.id, story=story,
                    approval=film_narration_approval(episode, item),
                )
                if not scope.same_run(narration.execution) or narration.narration_target != current:
                    raise _stale("旁白采用回执不属于此集批准的剧本与段落。")
                await require_film_voice(session, narration)
                voices[item.key] = narration
                continue
            if item.execution.stage == "voice":
                voice = PlannedVoiceSelection.model_validate(receipt.get("voice_selection"))
                if (
                    not scope.same_run(voice.execution)
                    or str(voice.shot_id) != _generation_target(item, story)
                    or voice.input_shot_version != shot_versions.get(str(voice.shot_id))
                    or receipt.get("shot_version") != voice.input_shot_version
                ):
                    raise _stale("配音采用回执不属于此集已批准的镜头。")
                await require_film_voice(session, voice)
                voices[item.key] = voice
                continue
            selection = PlannedTechnicalSelection.model_validate(receipt["technical_selection"])
            shot_id = str(selection.shot_id)
            version = receipt.get("shot_version")
            if (
                not scope.same_run(selection.execution)
                or shot_id != _generation_target(item, story)
                or shot_id not in shot_versions
                or selection.stage != item.execution.stage
                or type(version) is not int
                or version != selection.input_shot_version + 1
            ):
                raise _stale("采用回执不属于此集的已批准生成槽")
            adopted[item.key] = selection
            shot_versions[shot_id] = max(shot_versions[shot_id], version)
        current_story = {**story, "shot_versions": shot_versions}
        if step_key != "save_edit":
            await _require_story_receipt(session, project.id, current_story)
        if step_key == "deliver":
            for original in retained_film_deliveries(plan.plan_data).values():
                await FilmProduction(session).original_delivery(
                    project_id=project.id, evidence=original, require_current_use=True,
                )
            queued = _prior(receipts, "queue_export")
            if (
                queued.get("episode_id") != story["episode_id"]
                or queued.get("story") != current_story
            ):
                raise _stale("排队的成片任务不属于此集的已批准创作依据")
            for selection in adopted.values():
                await require_planned_selection(session, selection)
            return await _deliver(
                session,
                project_id=project.id,
                queued=queued,
                require_subtitles=episode.expects_subtitles,
            )
        if step_key == "queue_export":
            saved = _prior(receipts, "save_edit")
            if saved.get("episode_id") != story["episode_id"]:
                raise _stale("保存的编辑版本不属于此集")
            return await _queue_export(
                session,
                scope=scope,
                plan=plan,
                episode_number=episode.episode_number,
                saved=saved,
                timeline=timeline,
                story=current_story,
                title=episode.title,
                technical_selections=tuple(adopted.values()),
                voice_selections=tuple(voices.values()),
            )
        return await _save_edit(
            session,
            actor=actor,
            project=project,
            story=current_story,
            title=episode.title,
            timeline=await _resolve_generated_clips(session, project.id, timeline, adopted, voices),
            prior_edit=receipts.get("prior_edit"), fork_edit_from=episode.fork_edit_from,
        )
    raise _invalid("未注册的成片方案步骤")


def _episode_timeline(
    timelines: dict[str, object],
    episode: CompleteFilmEpisodeInput,
) -> dict[str, object]:
    result = timelines.get(str(episode.episode_number))
    if not isinstance(result, dict):
        raise _invalid("批准方案缺少此集的剪辑")
    return result


def _generation_target(
    generation: CompleteFilmGenerationInput,
    story: dict[str, object],
) -> str | None:
    if isinstance(generation, CompleteFilmGeneration):
        return str(generation.shot_id)
    if isinstance(generation, CompleteFilmDraftGeneration):
        return cast(dict[str, str], story["shot_slots"]).get(generation.draft_shot.slot)
    return None
