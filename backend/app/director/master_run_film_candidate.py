"""Author complete-film plan candidates and carry only compatible original receipts."""

from __future__ import annotations

from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.creative_direction import require_story_avoids
from app.access.models import Project, User
from app.contracts.delivered_film import (
    DELIVERED_FILM_INPUT,
    DELIVERED_RENDER_MEDIA,
    DeliveredMediaBinding,
    DeliveredMediaSource,
    DeliveredRenderMedia,
)
from app.contracts.film_character_impact import FilmCharacterVersionImpact
from app.contracts.production_film import (
    ProductionFilmPort,
)
from app.director.agent_sources import (
    AgentSourceBasis,
    SourceKind,
    direct_source_basis,
    merge_source_bases,
    read_source_basis,
)
from app.director.business_flow_models import (
    FLOW_TERMINAL_STATUSES,
)
from app.director.business_flows import (
    BusinessFlowService,
)
from app.director.complete_film_inputs import (
    complete_film_input_changes,
    read_complete_film_inputs,
)
from app.director.complete_film_plan import (
    COMPLETION as COMPLETE_FILM_COMPLETION,
)
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
    FilmReceipts,
    FilmStoryUpdatePreview,
    complete_film_workflows,
    existing_story_receipt,
    film_episode_key,
    film_media_key,
    film_story_document,
    film_story_receipt_matches,
    freeze_film_story_draft,
    read_story_receipt,
    require_empty_story,
    require_film_production,
    require_film_story_additions,
    require_film_story_updates,
)
from app.director.delivered_film import (
    RETAINED_FILM_DELIVERIES,
    delivered_film_input,
    delivered_film_stale,
    retained_film_deliveries,
)
from app.director.film_character_impact import FilmReferenceImpactReader
from app.director.film_expressions import freeze_film_expressions, require_film_expression_sources
from app.director.film_model_choice import (
    FilmModelChoice,
    film_model_revision,
    require_only_selected_model_facts,
    require_unstarted_model_choice,
)
from app.director.film_revision import (
    FilmRevisionBase,
    FilmRevisionDiff,
    FilmRevisionInput,
    FilmRevisionProviderCalls,
    delivered_revision_impacts,
    describe_formal_revision,
    revise_film_plan,
)
from app.director.goal_limits import reserved_production_calls
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_film_scope import MasterRunFilmScope, carry_film_receipts
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunPlan,
)
from app.director.master_run_plan import (
    DELIVERY_LIMITS,
    MasterRunPlans,
    film_generation_keys,
    validate_plan_data,
)
from app.director.master_run_plan_catalog import (
    MasterRunPlanCatalog,
    can_revise_film_plan,
    film_plan_intact,
    film_plan_scope,
    film_revision_ref,
    latest_pending_film_plan,
    pending_film_basis_matches,
)
from app.director.master_run_state import (
    lock_master_run,
    state_conflict,
)
from app.director.natural_goal import under_natural_draft_binding
from app.director.plan_retirement import (
    is_retired_film_plan,
    retired_film_plan,
)
from app.director.story_expression import current_direction_expressions
from app.director.turn_models import DirectorTurn
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
    RENDER_PLAN_CONTEXT_SOURCES,
)
from app.shared.story_expression import FILM_EXPRESSION_PLAN


class MasterRunFilmCandidate:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flows: BusinessFlowService,
        film_production: ProductionFilmPort | None,
        catalog: MasterRunPlanCatalog,
        film_scope: MasterRunFilmScope,
        plans: MasterRunPlans,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flows = flows
        self._film_production = film_production
        self._catalog = catalog
        self._film_scope = film_scope
        self._plans = plans

    async def _initial_plan_turn(self, run: DirectorMasterRun, turn: DirectorTurn) -> bool:
        if (
            run.current_plan_id is not None or run.status != "planning"
            or run.desired_state != "run"
            or turn.master_run_id != run.id or turn.project_id != run.project_id
            or turn.actor_id != run.actor_id or run.actor_id != self._actor.id
            or turn.thread_id != run.source_thread_id or turn.scope_type != "project"
        ):
            return False
        if run.origin_turn_id == turn.id:
            return True
        snapshot = turn.intent_snapshot
        if (
            snapshot.get("intent") != "create_goal"
            or snapshot.get("retry_origin_turn_id") != str(run.origin_turn_id)
        ):
            return False
        try:
            prior_id = UUID(str(snapshot.get("retry_of_turn_id")))
        except ValueError:
            return False
        prior = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == prior_id, DirectorTurn.project_id == run.project_id,
            DirectorTurn.master_run_id == run.id, DirectorTurn.thread_id == run.source_thread_id,
            DirectorTurn.actor_id == run.actor_id, DirectorTurn.status == "failed",
        ).execution_options(populate_existing=True))
        indeterminate = {"submission_started", "unknown_submission"}
        if (
            prior is None or prior.transport_status in indeterminate
            or prior.wait_reason in indeterminate
            or prior.proposal_id is not None or prior.output_snapshot.get("proposal_ids")
        ):
            return False
        earlier_plan = await self._session.scalar(select(DirectorMasterRunPlan.id).where(
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.project_id == run.project_id,
            DirectorMasterRunPlan.created_by_turn_id.in_((prior_id, run.origin_turn_id)),
        ).limit(1))
        uncertain = await self._session.scalar(select(DirectorInvocation.id).where(
            DirectorInvocation.project_id == run.project_id,
            DirectorInvocation.turn_id == prior.id,
            DirectorInvocation.status.in_(indeterminate),
        ).limit(1))
        return earlier_plan is None and uncertain is None

    async def propose_complete_film(
        self, turn: DirectorTurn, *, film: CompleteFilmPlanInput | None = None,
        revision: FilmRevisionInput | None = None,
        max_provider_calls: int | None = None,
        source_basis: AgentSourceBasis,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if (film is None) == (revision is None):
            raise ValidationAppError("必须恰好提供一个完整成片方案或冻结方案的局部修订。")
        if turn.master_run_id is None or turn.scope_type != "project":
            raise ValidationAppError("成片计划必须来自当前作品的持续目标")
        run = await lock_master_run(
            self._session, project_id=self._project.id, run_id=turn.master_run_id,
        )
        current = await self._catalog.current_plan(run)
        initial = await self._initial_plan_turn(run, turn)
        current_revision = current.revision if current else None
        revision_turn = (
            (
                turn.intent_snapshot.get("intent") == "revise_goal"
                or under_natural_draft_binding(turn)
            )
            and can_revise_film_plan(run)
            and (current is None or turn.plan_revision == current_revision)
        )
        if (
            turn.project_id != run.project_id or turn.actor_id != run.actor_id
            or turn.thread_id != run.source_thread_id
            or not (initial or revision_turn)
        ):
            raise ConflictError("当前对话轮次无法更改该成片计划")
        if (revision_turn or "pending_film_basis" in turn.intent_snapshot) and not (
            pending_film_basis_matches(
                turn, run, await latest_pending_film_plan(self._session, run),
            )
        ):
            raise state_conflict("MASTER_RUN_PLAN_STALE", "待确认方案已变化，请根据最新方案继续。")
        if revision is not None:
            base = await self._catalog.revision_film_base(turn, revision.base)
            return await self._revise_complete_film(
                run, turn.id, base, revision, max_provider_calls=max_provider_calls,
                source_basis=source_basis,
            )
        assert film is not None
        return await self._complete_film_candidate(
            run, film, turn_id=turn.id, max_provider_calls=max_provider_calls,
            source_basis=source_basis,
        )

    async def _revise_complete_film(
        self,
        run: DirectorMasterRun,
        turn_id: UUID | None,
        base: DirectorMasterRunPlan,
        revision: FilmRevisionInput,
        *,
        max_provider_calls: int | None,
        source_basis: AgentSourceBasis,
        model_choice_flow_key: str | None = None,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        delivered = (
            await self._catalog.delivered_origin(run) if revision.base.kind == "delivered" else None
        )
        if delivered is not None:
            original, _, _ = await self._catalog.delivered_revision_content(delivered, base)
        else:
            original = CompleteFilmPlanInput.model_validate(base.plan_data["complete_film"])
        if base.id == run.current_plan_id and (
            not (original.story_updates or original.story_additions) or any(
                instance.flow_key == STORY_FLOW_KEY and step.step_key == "apply_story"
                and step.status == "succeeded"
                for instance, step, _ in await self._flows.complete_film_steps(base)
            )
        ):
            original = original.model_copy(update={"story_updates": [], "story_additions": []})
        film, changes, affected, preserved = revise_film_plan(original, revision)
        if model_choice_flow_key is not None:
            await require_unstarted_model_choice(self._session, run=run, affected=affected)
        limit = cast(dict[str, int], base.plan_data["limits"])["max_provider_calls"]
        prior_new_calls = cast(int, base.plan_data["new_provider_calls"])
        reference_impacts = (
            await FilmReferenceImpactReader(
                self._session, project=self._project, actor=self._actor, catalog=self._catalog,
                flows=self._flows, production=self._film_production,
            ).revision(base, revision=revision, before=original, after=film, delivered=delivered)
            if self._film_production is not None else ()
        )
        diff = FilmRevisionDiff(
            base=revision.base, changes=changes, affected_generation_keys=affected,
            model_choice_flow_key=model_choice_flow_key,
            character_version_impacts=tuple(
                item for item in reference_impacts if isinstance(item, FilmCharacterVersionImpact)
            ),
            scene_version_impacts=tuple(
                item for item in reference_impacts
                if not isinstance(item, FilmCharacterVersionImpact)
            ),
            preserved_episode_numbers=preserved, provider_calls=FilmRevisionProviderCalls(
                before_total=limit, before_new=prior_new_calls, after_total=0, after_new=0,
            ),
        )
        total_cap = revision.max_total_provider_calls
        return await self._complete_film_candidate(
            run, film, turn_id=turn_id, source_basis=source_basis, revision_diff=diff,
            model_choice_base=base if model_choice_flow_key is not None else None,
            max_provider_calls=(
                (0 if delivered is not None else prior_new_calls)
                if max_provider_calls is None else max_provider_calls
            ),
            max_total_provider_calls=(
                limit if delivered is None and total_cap is None else total_cap
            ),
        )

    async def propose_complete_film_for_run(
        self, *, run_id: UUID, expected_run_revision: int, film: CompleteFilmPlanInput,
        base: FilmRevisionBase | None = None,
    ) -> DirectorMasterRunPlan:
        run, _ = await self._lock_manual_film_base(run_id, expected_run_revision, base)
        plan, _ = await self._complete_film_candidate(
            run, film, source_basis=await self._manual_film_origin(run),
        )
        return plan

    async def propose_model_choice(
        self, *, run_id: UUID, expected_run_revision: int, base: FilmRevisionBase,
        model_choice: FilmModelChoice,
    ) -> DirectorMasterRunPlan:
        run, prior = await self._lock_manual_film_base(run_id, expected_run_revision, base)
        if not can_revise_film_plan(run) or prior is None or run.archived_at is not None:
            raise state_conflict(
                "MASTER_RUN_STATE_CONFLICT", "只能在确认前或暂停制作后更换本次模型。",
            )
        if base.kind == "accepted":
            await self.require_revisable_film_plan(prior)
        if delivered_film_input(prior.plan_data) is not None:
            raise ValidationAppError("已交付作品请使用版本改稿，不替换原生成模型。")
        plan, _ = await self._revise_complete_film(
            run, None, prior, film_model_revision(prior, base, model_choice),
            max_provider_calls=None, source_basis=await self._manual_film_origin(run),
            model_choice_flow_key=film_media_key(
                model_choice.episode_number, model_choice.generation_key,
            ),
        )
        return plan

    async def _lock_manual_film_base(
        self, run_id: UUID, expected_run_revision: int, base: FilmRevisionBase | None,
    ) -> tuple[DirectorMasterRun, DirectorMasterRunPlan | None]:
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        if run.actor_id != self._actor.id:
            raise ConflictError("仅当前目标的所有者可以提交制作计划")
        if expected_run_revision != run.revision:
            raise state_conflict("MASTER_RUN_PLAN_STALE", "目标已变化，请重新预览")
        current = await self._catalog.current_plan(run)
        if is_retired_film_plan(current):
            raise retired_film_plan()
        pending = await latest_pending_film_plan(self._session, run)
        prior = pending if pending is not None else current
        if prior is not None and base is None:
            raise state_conflict("MASTER_RUN_PLAN_BASE_REQUIRED", "请提交当前成片方案的准确版本。")
        if prior is None:
            matches = base is None and run.current_plan_id is None
        else:
            kind: Literal["pending", "accepted"] = "pending" if pending is not None else "accepted"
            matches = base == film_revision_ref(run, prior, kind) and film_plan_intact(prior)
        if not matches:
            raise state_conflict("MASTER_RUN_PLAN_STALE", "原成片方案已变化，请重新读取。")
        return run, prior

    async def _manual_film_origin(self, run: DirectorMasterRun) -> AgentSourceBasis:
        origin = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == run.origin_turn_id,
            DirectorTurn.project_id == run.project_id,
            DirectorTurn.workspace_id == run.workspace_id,
            DirectorTurn.actor_id == run.actor_id,
            DirectorTurn.thread_id == run.source_thread_id,
            DirectorTurn.turn_kind == "agent",
        ))
        if origin is None:
            return read_source_basis(None)
        raw = origin.response_summary.get("source_basis")
        kinds: tuple[SourceKind, ...] = ("research", "vision")
        protected = [kind for kind in kinds if isinstance(origin.intent_snapshot.get(kind), dict)]
        if (
            "source_basis" not in origin.response_summary and not protected
            and origin.transport_status in {"created", "not_required"}
            and origin.response_summary.get("model_calls") in (None, 0)
        ):
            return AgentSourceBasis()
        basis = read_source_basis(raw)
        if any(direct_source_basis(origin, kind).origins[0] not in basis.origins
               for kind in protected):
            return read_source_basis(None)
        return basis

    async def _film_candidate_sources(
        self, run: DirectorMasterRun, current: DirectorMasterRunPlan | None,
        supplied: AgentSourceBasis,
    ) -> AgentSourceBasis:
        pending = await latest_pending_film_plan(self._session, run)
        prior = [plan for plan in (current, pending) if plan is not None]
        if not prior:
            # Rejection does not make earlier protected provenance disappear.
            historical = (await self._session.execute(
                film_plan_scope(run).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
            )).scalar_one_or_none()
            if historical is not None:
                prior.append(historical)
        if any(
            plan.master_run_id != run.id or plan.project_id != run.project_id
            or plan.created_by_actor_id != run.actor_id or not film_plan_intact(plan)
            for plan in prior
        ):
            raise state_conflict("MASTER_RUN_PLAN_STALE", "原成片方案已变化，请重新读取。")
        return merge_source_bases(
            supplied, *(read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS)) for plan in prior),
        )

    async def require_revisable_film_plan(self, plan: DirectorMasterRunPlan) -> None:
        if is_retired_film_plan(plan):
            raise retired_film_plan()
        if (
            plan.schema_version != COMPLETE_FILM_SCHEMA
            or not await self._catalog.plan_confirmed(plan)
        ):
            raise state_conflict("MASTER_RUN_STATE_CONFLICT", "当前目标没有已确认的成片计划")
        validate_plan_data(plan.plan_data, plan.schema_version)

    async def _complete_film_candidate(
        self, run: DirectorMasterRun, film: CompleteFilmPlanInput, *,
        turn_id: UUID | None = None,
        max_provider_calls: int | None = None,
        source_basis: AgentSourceBasis,
        revision_diff: FilmRevisionDiff | None = None,
        model_choice_base: DirectorMasterRunPlan | None = None,
        max_total_provider_calls: int | None = None,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if run.actor_id != self._actor.id:
            raise ConflictError("仅当前目标的所有者可以提交制作计划")
        inputs = await read_complete_film_inputs(
            self._session, project_id=run.project_id, project_version=self._project.version,
            lock=True,
        )
        current = await self._catalog.current_plan(run)
        if run.current_plan_id is not None and current is None:
            raise state_conflict("MASTER_RUN_PLAN_STALE", "当前成片方案已无法核对。")
        carried: FilmReceipts = {}
        dispositions: dict[str, str] = {}
        generation_facts: dict[str, object] = {}
        story_before: dict[str, object] | None = None
        story_updates: list[FilmStoryUpdatePreview] = []
        delivered = await self._catalog.delivered_origin(run)
        retained_deliveries = retained_film_deliveries(current.plan_data) if current else {}
        delivered_media: dict[int, dict[str, DeliveredMediaBinding]] = {}
        original_plan = None
        original_film = None
        previous: CompleteFilmPlanInput | None = None
        if delivered is not None:
            original_run, original_plan = await self._catalog.original_film_plan(
                delivered.base, thread_id=run.source_thread_id,
            )
            if delivered.run_revision != original_run.revision:
                raise delivered_film_stale()
            content = await self._catalog.delivered_revision_content(delivered, original_plan)
            original_film, delivered_media, first_frames = content
            if first_frames != delivered.first_frames:
                raise delivered_film_stale()
        if current is None:
            if run.status not in {"planning", "paused"}:
                raise state_conflict("MASTER_RUN_STATE_CONFLICT", "目标已离开规划状态")
            if delivered is not None and original_film is not None:
                previous = original_film
                if [item.episode_number for item in film.episodes] != [
                    item.episode_number for item in previous.episodes
                ]:
                    raise ValidationAppError("交付后改稿必须保留原作品分集。")
                adopted_story = delivered.story
                current_story = await self._current_film_story_inputs(film, adopted_story)
                if film.story_updates or film.story_additions:
                    story_before = {
                        "document": film_story_document(adopted_story), "episodes": current_story,
                        "drafts": {str(item.episode_number): item.story_markdown
                                   for item in previous.episodes},
                    }
                    story_updates = await require_film_story_updates(
                        self._session, project_id=run.project_id, film=film,
                        story_before=story_before,
                    )
                    await require_film_story_additions(
                        self._session, project_id=run.project_id, film=film,
                        story_before=story_before,
                    )
                    film = await freeze_film_story_draft(
                        self._session, project_id=run.project_id, film=film, previous=previous,
                        story_before=story_before,
                    )
                committed = {STORY_FLOW_KEY: {"apply_story": adopted_story}}
                for episode in delivered.episodes:
                    edit = await self._session.scalar(select(EditSession).where(
                        EditSession.id == episode.edit_session_id,
                        EditSession.project_id == run.project_id,
                        EditSession.episode_id == episode.episode_id,
                    ).with_for_update(read=True).execution_options(populate_existing=True))
                    if edit is None:
                        raise delivered_film_stale()
                    committed[film_episode_key(episode.episode_number)] = {"save_edit": {
                        "episode_id": str(episode.episode_id), "edit_session_id": str(edit.id),
                        "timeline_version": edit.version,
                        "timeline_hash": timeline_hash(edit.timeline),
                    }}
                carried, generation_facts = carry_film_receipts(
                    film, previous, committed, {}, current_story=current_story,
                    story_updates=story_updates,
                )
                retained_deliveries = {item.episode_number: item for item in delivered.episodes}
                max_provider_calls = 0 if max_provider_calls is None else max_provider_calls
        else:
            if run.status != "paused":
                raise state_conflict("MASTER_RUN_STATE_CONFLICT", "请从当前已暂停的成片计划修改")
            await self.require_revisable_film_plan(current)
            previous = CompleteFilmPlanInput.model_validate(current.plan_data["complete_film"])
            retained = cast(FilmReceipts, current.plan_data["carried_receipts"])
            committed = {key: dict(receipts) for key, receipts in retained.items()}
            for instance in await self._flows.list_for_run(run.id):
                if instance.plan_id == current.id:
                    committed.setdefault(instance.flow_key, {}).update(
                        await self._flows.complete_film_receipts(instance.id),
                    )
                if instance.status not in FLOW_TERMINAL_STATUSES:
                    dispositions[str(instance.id)] = "supersede"
            committed_story: dict[str, object] | None = (
                committed.get(STORY_FLOW_KEY, {}).get("apply_story")
            )
            pending_story = current.plan_data.get("story_before")
            if committed_story is None and isinstance(pending_story, dict):
                drafts = cast(dict[str, str], pending_story["drafts"])
                previous = previous.model_copy(update={"episodes": [
                    episode.model_copy(update={
                        "story_markdown": drafts[str(episode.episode_number)],
                    })
                    for episode in previous.episodes
                ]})
                committed_story = pending_story
                committed[STORY_FLOW_KEY] = {"apply_story": pending_story}
            current_story = await self._current_film_story_inputs(film, committed_story)
            if film.story_updates or film.story_additions:
                if committed_story is None:
                    raise ValidationAppError("修改正式正文需要原计划已完成真实剧本采用。")
                story_before = {
                    "document": film_story_document(committed_story),
                    "episodes": current_story,
                    "drafts": {str(item.episode_number): item.story_markdown
                               for item in previous.episodes},
                }
                story_updates = await require_film_story_updates(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                await require_film_story_additions(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                film = await freeze_film_story_draft(
                    self._session, project_id=run.project_id, film=film, previous=previous,
                    story_before=story_before,
                )
            carried, generation_facts = carry_film_receipts(
                film, previous, committed,
                cast(dict[str, object], current.plan_data["generation_facts"]),
                inputs_changed=bool(
                    complete_film_input_changes(inputs, current.plan_data["input_versions"]),
                ),
                current_story=current_story,
                story_updates=story_updates,
            )
        sources = await self._film_candidate_sources(run, current, source_basis)
        media_proofs: dict[int, DeliveredRenderMedia] = {}
        if original_plan is not None and original_film is not None:
            sources = merge_source_bases(
                sources, read_source_basis(original_plan.plan_data.get(PLAN_SOURCE_BASIS)),
            )
            updates = {item.episode_number for item in story_updates}
            added_episodes = {item.parent.episode_id for item in film.story_additions}
            if added_episodes:
                # The delivered evidence is required before any addition is read.
                assert delivered is not None
                updates.update(
                    item.episode_number for item in delivered.episodes
                    if item.episode_id in added_episodes
                )
            original_by_number = {item.episode_number: item for item in original_film.episodes}
            retained_deliveries = {
                item.episode_number: retained_deliveries[item.episode_number]
                for item in film.episodes
                if item.episode_number in retained_deliveries
                and item == original_by_number[item.episode_number]
                and item.episode_number not in updates
            }
            if len(retained_deliveries) == len(film.episodes):
                raise ValidationAppError("请先声明实际要修改的分集内容或剪辑。")
            assert delivered is not None
            originals = {item.episode_number: item for item in delivered.episodes}
            for entry in film.episodes:
                number = entry.episode_number
                keys = {source.generation_key for clip in entry.clips
                        for source in (clip.source, clip.audio_source)
                        if isinstance(source, DeliveredMediaSource)}
                if not keys or number in retained_deliveries:
                    continue
                possible = delivered_media.get(number, {})
                if keys - possible.keys():
                    raise delivered_film_stale()
                proof = DeliveredRenderMedia(
                    original=originals[number],
                    bindings={key: possible[key] for key in sorted(keys)},
                )
                await require_film_production(self._film_production).require_delivered_media(
                    project_id=run.project_id, actor_id=run.actor_id, media=proof,
                )
                media_proofs[number] = proof

        if (film.story_updates or film.story_additions) and story_before is None:
            raise ValidationAppError("只有已有正式剧本的方案可以修改或新增正式故事内容。")
        if story_before is None and STORY_FLOW_KEY not in carried and (
            story := await existing_story_receipt(
                self._session, project_id=run.project_id, film=film,
            )
        ):
            carried[STORY_FLOW_KEY] = {"apply_story": story}
        expression_plan = None
        if story_before is None and STORY_FLOW_KEY not in carried:
            await require_empty_story(self._session, self._project.id)
            if direction := await current_direction_expressions(self._session, run.project_id):
                expression_plan = freeze_film_expressions(film, direction)
                await require_film_expression_sources(
                    self._session, project=self._project, actor=self._actor,
                    frozen=expression_plan, sources=sources,
                )

        profile = inputs.get("creative_profile")
        if isinstance(profile, dict) and profile.get("forbidden_phrases"):
            phrases = cast(list[str], profile["forbidden_phrases"])
            before = {
                item.episode_number: item.story_markdown for item in previous.episodes
            } if previous is not None else {}
            if previous is not None or STORY_FLOW_KEY not in carried:
                for draft_episode in film.episodes:
                    if draft_episode.story_markdown != before.get(draft_episode.episode_number):
                        require_story_avoids(draft_episode.story_markdown, phrases)

        new_calls = sum(
            "generate_media" not in carried.get(key, {}) for key in film_generation_keys(film)
        )
        if max_provider_calls is not None and new_calls > max_provider_calls:
            raise ValidationAppError(
                "计划中的新增生成超过已声明的次数上限。",
                details={"code": "FLOW_PRODUCTION_LIMIT", "required": new_calls},
            )
        reserved = await reserved_production_calls(
            self._session, project_id=run.project_id, run_id=run.id,
        )
        total_calls = reserved + new_calls
        if max_total_provider_calls is not None and total_calls > max_total_provider_calls:
            raise ValidationAppError(
                "本次修订超出原方案或本次声明的累计生成次数，请核对新增操作。",
                details={"code": "FLOW_PRODUCTION_LIMIT", "required": total_calls},
            )
        qualify_choice = revision_diff.model_choice_flow_key if revision_diff is not None else None
        timelines, generation_facts = await self._film_scope.freeze(
            run, film, carried, generation_facts, sources=sources, story_before=story_before,
            delivered_media={number: proof.bindings for number, proof in media_proofs.items()},
            retained_deliveries=retained_deliveries,
            delivered=delivered, qualify_model_choice=qualify_choice,
        )
        if model_choice_base is not None and qualify_choice is not None:
            require_only_selected_model_facts(
                model_choice_base, selected=qualify_choice, after=generation_facts,
            )
        render_sources = await self._film_scope.freeze_render_sources(run, film, carried, sources)
        flows, dependencies = complete_film_workflows(
            self._project.id, film, retained_episodes=frozenset(retained_deliveries),
        )
        data: dict[str, object] = {
            "goal": film.title,
            "flows": flows,
            "dependencies": dependencies,
            "completion": COMPLETE_FILM_COMPLETION,
            "input_versions": inputs,
            "limits": {**DELIVERY_LIMITS, "max_provider_calls": total_calls},
            "provider_reservations": reserved,
            "new_provider_calls": new_calls,
            "decision_basis": {
                "expected_run_revision": run.revision,
                "expected_control_epoch": run.control_epoch,
                "current_plan_id": str(current.id) if current else None,
                "current_plan_revision": current.revision if current else None,
            },
            "complete_film": film.model_dump(mode="json"),
            "timelines": timelines,
            "carried_receipts": carried,
            "generation_facts": generation_facts,
            PLAN_SOURCE_BASIS: sources.model_dump(mode="json"),
        }
        if expression_plan is not None:
            data[FILM_EXPRESSION_PLAN] = expression_plan.model_dump(mode="json")
        if revision_diff is not None:
            calls = revision_diff.provider_calls.model_copy(
                update={"after_total": total_calls, "after_new": new_calls},
            )
            verified = {item.before.entity_id: item for item in story_updates}
            updated_episodes = {item.episode_number for item in story_updates}
            affected = {**revision_diff.affected_generation_keys, **{
                str(episode.episode_number): [
                    command.key for command in episode.generations
                    if "generate_media" not in carried.get(
                        film_media_key(episode.episode_number, command.key), {},
                    )
                ]
                for episode in film.episodes if episode.episode_number in updated_episodes
            }}
            impacts = None
            if original_film is not None:
                impacts = delivered_revision_impacts(
                    original_film, film,
                    story_changes={
                        change.episode_number for change in revision_diff.changes
                        if change.kind in {
                            "replace_story_segment", "update_formal_story", "add_formal_story",
                        }
                    },
                    retained_deliveries=set(retained_deliveries),
                    retained_edits={
                        episode.episode_number for episode in film.episodes
                        # A prior Save alone is the version check for a new Save.
                        # The worker retains a Save receipt only with its queued export.
                        if {"save_edit", "queue_export"} <= carried.get(
                            film_episode_key(episode.episode_number), {},
                        ).keys()
                    },
                    provider_calls={
                        episode.episode_number: sum(
                            "generate_media" not in carried.get(
                                film_media_key(episode.episode_number, command.key), {},
                            )
                            for command in episode.generations
                        )
                        for episode in film.episodes
                    },
                )
            data["film_revision"] = revision_diff.model_copy(
                update={"provider_calls": calls, "episode_impacts": impacts, "changes": [
                    describe_formal_revision(change, verified[change.story_entity_id])
                    if change.story_entity_id is not None else change
                    for change in revision_diff.changes
                ], "affected_generation_keys": affected},
            ).model_dump(mode="json")
        if render_sources:
            data[RENDER_PLAN_CONTEXT_SOURCES] = render_sources
        if delivered is not None:
            data[DELIVERED_FILM_INPUT] = delivered.model_dump(mode="json")
            data[RETAINED_FILM_DELIVERIES] = [
                item.model_dump(mode="json") for item in retained_deliveries.values()
            ]
            data[DELIVERED_RENDER_MEDIA] = {
                str(number): proof.model_dump(mode="json") for number, proof in media_proofs.items()
            }
        if story_before is not None:
            data["story_before"] = story_before
            data["story_update_previews"] = [
                change.model_dump(mode="json") for change in story_updates
            ]
        if current is not None:
            data.update(
                supersedes_plan_id=str(current.id), change_reason=film.title,
                flow_dispositions=dispositions,
            )
        return await self._plans.propose_delivery_plan(
            run, data, turn_id=turn_id, schema_version=COMPLETE_FILM_SCHEMA,
        )

    async def _current_film_story_inputs(
        self, film: CompleteFilmPlanInput, adopted: dict[str, object] | None,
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
                self._session, project_id=self._project.id,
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
