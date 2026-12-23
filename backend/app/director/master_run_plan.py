"""Append and apply immutable plans through the typed proposal decision."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.delivered_film import (
    DELIVERED_FILM_INPUT,
    DELIVERED_RENDER_MEDIA,
    DeliveredMediaBinding,
    DeliveredMediaSource,
)
from app.contracts.delivery_verification import COMPLETION_RULES
from app.contracts.director_shot_batch import SHOT_BATCH_SCHEMA
from app.contracts.domain_events import (
    MasterRunPlanApplied,
    MasterRunPlanProposed,
)
from app.contracts.production_film import (
    CompleteFilmGenerationFacts,
    ProductionFilmPort,
)
from app.director.agent_sources import (
    read_source_basis,
)
from app.director.business_flows import (
    BusinessFlowService,
    normalize_dispositions,
    validate_plan_flows,
)
from app.director.complete_film_inputs import (
    require_complete_film_inputs,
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
    film_media_key,
    require_empty_story,
    require_film_production,
    require_film_story_additions,
    require_film_story_updates,
)
from app.director.delivered_film import (
    RETAINED_FILM_DELIVERIES,
    delivered_film_input,
    delivered_film_stale,
    delivered_render_media,
    retained_film_deliveries,
)
from app.director.film_expressions import read_film_expression_plan, require_film_expression_sources
from app.director.film_model_choice import require_unstarted_model_choice
from app.director.film_revision import (
    FilmRevisionDiff,
)
from app.director.goal_limits import reserved_production_calls
from app.director.master_run_film_scope import MasterRunFilmScope
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunPlan,
)
from app.director.master_run_notices import append_master_run_notice
from app.director.master_run_plan_catalog import (
    MasterRunPlanCatalog,
    film_plan_scope,
    latest_pending_film_plan,
)
from app.director.master_run_plan_contract import (
    PLAN_COMMAND,
    PLAN_SCHEMA_VERSION,
    PlanConfirmation,
    plan_hash,
)
from app.director.master_run_state import (
    TERMINAL_STATUSES,
    lock_master_run,
    require_run_edge,
    state_conflict,
)
from app.director.plan_retirement import (
    is_retired_film_plan,
    is_retired_film_plan_data,
    retired_film_plan,
)
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.shot_batch_plan import require_shot_batch_confirmation, validate_shot_batch_plan
from app.director.turn_models import DirectorTurn
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.production_source_evidence import (
    PLAN_SOURCE_BASIS,
    RENDER_PLAN_CONTEXT_SOURCES,
)
from app.shared.story_expression import FILM_EXPRESSION_PLAN

PLAN_TOP_LEVEL_KEYS = frozenset(
    {"goal", "flows", "dependencies", "completion", "input_versions", "limits", "decision_basis"}
)
PLAN_OPTIONAL_KEYS = frozenset({"supersedes_plan_id", "change_reason", "flow_dispositions"})
_PREVIOUS_FILM_CANDIDATE = "previous_candidate_plan_id"
DELIVERY_LIMITS = {"max_model_calls": 0, "max_tool_calls": 0, "max_provider_calls": 0}


def valid_delivery_limits(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != DELIVERY_LIMITS.keys():
        return False
    return (
        type(value["max_model_calls"]) is int and 0 <= value["max_model_calls"] <= 6
        and type(value["max_tool_calls"]) is int and 0 <= value["max_tool_calls"] <= 12
        and type(value["max_provider_calls"]) is int
        and 0 <= value["max_provider_calls"] <= 1000
    )


def film_generation_keys(film: CompleteFilmPlanInput) -> Iterator[str]:
    return (
        film_media_key(episode.episode_number, generation.key)
        for episode in film.episodes for generation in episode.generations
    )


def validate_plan_data(
    plan_data: dict[str, object], schema_version: str = PLAN_SCHEMA_VERSION,
) -> None:
    if is_retired_film_plan_data(schema_version, plan_data):
        raise retired_film_plan()
    keys = set(plan_data)
    required = PLAN_TOP_LEVEL_KEYS
    optional = PLAN_OPTIONAL_KEYS
    if schema_version == COMPLETE_FILM_SCHEMA:
        required |= {
            "complete_film", "timelines", "carried_receipts", "generation_facts",
            "provider_reservations", "new_provider_calls",
        }
        optional |= {
            _PREVIOUS_FILM_CANDIDATE, "film_revision", PLAN_SOURCE_BASIS,
            RENDER_PLAN_CONTEXT_SOURCES,
            "story_before", "story_update_previews", FILM_EXPRESSION_PLAN,
            DELIVERED_FILM_INPUT, RETAINED_FILM_DELIVERIES, DELIVERED_RENDER_MEDIA,
        }
    if schema_version == SHOT_BATCH_SCHEMA:
        required |= {"shot_batch"}
    if required - keys or keys - required - optional:
        raise ValidationAppError(
            "计划字段不完整或包含未知字段",
            details={"code": "MASTER_RUN_PLAN_SHAPE"},
        )
    basis = plan_data.get("decision_basis")
    if not isinstance(basis, dict):
        raise ValidationAppError("计划缺少 decision_basis")
    basis_keys = {
        "expected_run_revision", "expected_control_epoch",
        "current_plan_id", "current_plan_revision",
    }
    if (
        set(basis) != basis_keys
        or type(basis.get("expected_run_revision")) is not int
        or type(basis.get("expected_control_epoch")) is not int
        or (basis.get("current_plan_revision") is not None
            and type(basis["current_plan_revision"]) is not int)
    ):
        raise ValidationAppError(
            "decision_basis 字段不正确", details={"code": "MASTER_RUN_PLAN_BASIS"},
        )
    if (basis["current_plan_id"] is None) != (basis["current_plan_revision"] is None):
        raise ValidationAppError(
            "current_plan_id 与 current_plan_revision 必须同时为空或同时存在",
            details={"code": "MASTER_RUN_PLAN_BASIS"},
        )
    try:
        COMPLETION_RULES.validate_python(plan_data.get("completion"))
    except ValidationError as exc:
        raise ValidationAppError(
            "完成条件必须是已注册的目标声明",
            details={"code": "MASTER_RUN_COMPLETION_SHAPE"},
        ) from exc
    # Validate the flow list early so a bad plan never reaches Apply.
    specs = validate_plan_flows(plan_data.get("flows"), allow_empty=True)
    validate_shot_batch_plan(schema_version, plan_data, specs)
    if schema_version == COMPLETE_FILM_SCHEMA:
        try:
            film = CompleteFilmPlanInput.model_validate(plan_data["complete_film"])
            expression_plan = read_film_expression_plan(plan_data, film)
            if expression_plan is not None and (
                "story_before" in plan_data
                or STORY_FLOW_KEY in cast(FilmReceipts, plan_data["carried_receipts"])
            ):
                raise ValidationAppError("原稿复用和局部改稿不能自动建立新的表达点证据。")
            generation_facts = cast(dict[str, object], plan_data["generation_facts"])
            keys = set(film_generation_keys(film))
            if generation_facts.keys() != keys:
                raise ValidationAppError("成片计划缺少冻结的生成槽范围。")
            for generation in generation_facts.values():
                CompleteFilmGenerationFacts.model_validate(generation)
            if "film_revision" in plan_data:
                FilmRevisionDiff.model_validate(plan_data["film_revision"])
            original = delivered_film_input(plan_data)
            retained = retained_film_deliveries(plan_data)
            originals = (
                {item.episode_number: item for item in original.episodes} if original else {}
            )
            if (
                set(retained) - {item.episode_number for item in film.episodes}
                or any(originals.get(number) != item for number, item in retained.items())
                or (original is None and DELIVERED_RENDER_MEDIA in plan_data)
            ):
                raise ValidationAppError("保留的分集交付不属于原作。")
            for episode in film.episodes:
                number = episode.episode_number
                proof = delivered_render_media(plan_data, number)
                referenced = {source.generation_key for clip in episode.clips
                              for source in (clip.source, clip.audio_source)
                              if isinstance(source, DeliveredMediaSource)}
                if (
                    (number not in retained and
                     referenced != (set(proof.bindings) if proof else set()))
                    or (proof is not None and originals.get(number) != proof.original)
                    or (number in retained and (episode.generations or proof is not None))
                ):
                    raise ValidationAppError("原作素材缺少确切、完整的交付依据。")
            if film.story_updates or film.story_additions:
                previews = cast(list[object], plan_data.get("story_update_previews"))
                if (
                    not isinstance(plan_data.get("story_before"), dict)
                    or not isinstance(previews, list)
                    or len(previews) != len(film.story_updates)
                ):
                    raise ValidationAppError("正式改稿缺少冻结原文和真实目标依据。")
                for item in previews:
                    FilmStoryUpdatePreview.model_validate(item)
            elif "story_before" in plan_data or "story_update_previews" in plan_data:
                raise ValidationAppError("没有正式改稿时不能声明原稿更新授权。")
            read_source_basis(plan_data.get(PLAN_SOURCE_BASIS))
        except ValidationError as exc:
            raise ValidationAppError("成片计划的生成与剪辑范围不完整") from exc
        if not specs:
            raise ValidationAppError("成片计划必须包含登记的工作流。")
        expected_flows, expected_edges = complete_film_workflows(
            specs[0].scope_entity_id, film, retained_episodes=frozenset(retained),
        )
        reserved = plan_data["provider_reservations"]
        new_calls = plan_data["new_provider_calls"]
        carried = cast(FilmReceipts, plan_data["carried_receipts"])
        if (
            plan_data["flows"] != expected_flows
            or plan_data["dependencies"] != expected_edges
            or plan_data["completion"] != COMPLETE_FILM_COMPLETION
            or type(reserved) is not int or reserved < 0
            or type(new_calls) is not int
            or new_calls != sum("generate_media" not in carried.get(key, {}) for key in keys)
            or plan_data["limits"] != {
                **DELIVERY_LIMITS, "max_provider_calls": reserved + new_calls,
            }
        ):
            raise ValidationAppError("成片计划须绑定登记的步骤、完成规则和制作次数")


class MasterRunPlans:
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
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flows = flows
        self._film_production = film_production
        self._catalog = catalog
        self._film_scope = film_scope

    async def propose_delivery_plan(
        self, run: DirectorMasterRun, data: dict[str, object], *, turn_id: UUID | None = None,
        schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if schema_version == COMPLETE_FILM_SCHEMA:
            pending = await latest_pending_film_plan(self._session, run)
            if (pending is not None
                    and pending.plan_hash == plan_hash(pending.schema_version, pending.plan_data)
                    and {
                        key: value for key, value in pending.plan_data.items()
                        if key != _PREVIOUS_FILM_CANDIDATE
                    } == data):
                decision = await self._session.get(DirectorProposalItem, pending.decision_ref)
                assert decision is not None
                return pending, decision.proposal_id
            previous = await self._session.scalar(
                film_plan_scope(run).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
            )
            if previous is not None:
                data = {**data, _PREVIOUS_FILM_CANDIDATE: str(previous.id)}
        proposal = DirectorProposal(
            project_id=run.project_id,
            thread_id=run.source_thread_id,
            scope_type="project",
            scope_entity_id=run.project_id,
            created_by=self._actor.id,
        )
        self._session.add(proposal)
        await self._session.flush()
        plan = await self.append_plan(
            run_id=run.id,
            proposal_id=proposal.id,
            plan_data=data,
            created_by_turn_id=turn_id,
            schema_version=schema_version,
        )
        item = await self._session.get(DirectorProposalItem, plan.decision_ref)
        assert item is not None
        if item.proposal_id != proposal.id:
            await self._session.delete(proposal)
        elif schema_version == COMPLETE_FILM_SCHEMA:
            await self._stale_prior_film_candidates(run, plan)
        return plan, item.proposal_id

    async def _stale_prior_film_candidates(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan,
    ) -> None:
        rows = await self._session.execute(select(DirectorProposalItem, DirectorProposal).join(
            DirectorMasterRunPlan, DirectorMasterRunPlan.decision_ref == DirectorProposalItem.id,
        ).join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id).where(
            DirectorMasterRunPlan.project_id == run.project_id,
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
            DirectorMasterRunPlan.revision < plan.revision,
            DirectorProposalItem.project_id == run.project_id,
            DirectorProposalItem.command == PLAN_COMMAND,
            DirectorProposalItem.status == "pending",
        ).with_for_update(of=(DirectorProposalItem, DirectorProposal)))
        decided_at = datetime.now(UTC)
        for item, proposal in rows:
            item.status, item.decided_at = "stale", decided_at
            proposal.status, proposal.decided_at = "stale", decided_at

    async def _basis_matches(self, run: DirectorMasterRun, basis: dict[str, object]) -> bool:
        current = await self._catalog.current_plan(run)
        return (
            basis["expected_run_revision"] == run.revision
            and basis["expected_control_epoch"] == run.control_epoch
            and (str(current.id) if current else None) == (
                str(basis["current_plan_id"]) if basis["current_plan_id"] else None
            )
            and (current.revision if current else None) == basis["current_plan_revision"]
        )

    async def append_plan(
        self,
        *,
        run_id: UUID,
        proposal_id: UUID,
        plan_data: dict[str, object],
        created_by_turn_id: UUID | None = None,
        schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> DirectorMasterRunPlan:
        """Append an immutable plan candidate; the run's business revision is untouched."""
        validate_plan_data(plan_data, schema_version)
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        if run.status in TERMINAL_STATUSES:
            raise state_conflict("MASTER_RUN_TERMINAL", "持续目标已结束，不能再提交计划")
        basis = plan_data["decision_basis"]
        assert isinstance(basis, dict)
        if not await self._basis_matches(run, basis):
            raise state_conflict(
                "MASTER_RUN_PLAN_STALE",
                "计划依据已过期，请基于当前目标状态重新生成",
                run_revision=run.revision,
                control_epoch=run.control_epoch,
            )
        proposal = await self._session.scalar(
            select(DirectorProposal).where(
                DirectorProposal.id == proposal_id,
                DirectorProposal.project_id == self._project.id,
                DirectorProposal.thread_id == run.source_thread_id,
            ).with_for_update().execution_options(populate_existing=True)
        )
        if proposal is None:
            raise ValidationAppError(
                "计划提案不属于当前目标的项目对话",
                details={"code": "MASTER_RUN_PLAN_DECISION"},
            )
        digest = plan_hash(schema_version, plan_data)
        existing = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.master_run_id == run.id,
                DirectorMasterRunPlan.plan_hash == digest,
            )
        )
        occupied = await self._session.scalar(
            select(DirectorProposalItem.id).where(
                DirectorProposalItem.proposal_id == proposal.id,
            ).limit(1)
        )
        if existing is not None and (occupied is None or existing.decision_ref == occupied):
            return existing
        if occupied is not None or proposal.status != "pending":
            raise ValidationAppError(
                "新计划需要独立的待确认提案", details={"code": "MASTER_RUN_PLAN_DECISION"},
            )
        next_revision = int(
            await self._session.scalar(
                select(func.coalesce(func.max(DirectorMasterRunPlan.revision), 0)).where(
                    DirectorMasterRunPlan.master_run_id == run.id
                )
            )
            or 0
        ) + 1
        plan_id = uuid4()
        item = DirectorProposalItem(
            id=uuid4(), proposal_id=proposal.id, project_id=run.project_id, command=PLAN_COMMAND,
            status="pending", payload=PlanConfirmation(
                master_run_id=run.id, plan_id=plan_id, plan_hash=digest,
                expected_run_revision=run.revision, expected_control_epoch=run.control_epoch,
            ).model_dump(mode="json"),
        )
        plan = DirectorMasterRunPlan(
            id=plan_id,
            project_id=self._project.id,
            master_run_id=run.id,
            revision=next_revision,
            schema_version=schema_version,
            plan_hash=digest,
            plan_data=plan_data,
            decision_ref=item.id,
            created_by_turn_id=created_by_turn_id,
            created_by_actor_id=self._actor.id,
        )
        self._session.add_all([item, plan])
        await self._session.flush()
        if created_by_turn_id is not None:
            turn = await self._session.scalar(
                select(DirectorTurn).where(
                    DirectorTurn.id == created_by_turn_id,
                    DirectorTurn.project_id == self._project.id,
                )
            )
            if turn is not None and turn.master_run_id == run.id:
                turn.plan_revision = plan.revision
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunPlanProposed(
                run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
                decision_ref=item.id,
            ),
        )
        return plan

    async def apply_plan(
        self, *, run_id: UUID, plan_id: UUID, expected_revision: int,
        expected_control_epoch: int, decision_ref: UUID, expected_plan_hash: str,
        continue_after_apply: bool = False,
    ) -> DirectorMasterRunPlan:
        """Persist the accepted plan: current pointer, epoch and revision advance."""
        run = await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)
        if run.status in TERMINAL_STATUSES:
            raise state_conflict("MASTER_RUN_TERMINAL", "持续目标已结束，不能确认计划")
        if run.revision != expected_revision:
            raise state_conflict(
                "MASTER_RUN_VERSION_CONFLICT", "目标已变化，请刷新后重新确认",
                current_revision=run.revision,
            )
        if run.control_epoch != expected_control_epoch:
            raise state_conflict(
                "MASTER_RUN_EPOCH_CONFLICT", "目标控制状态已变化，请重新生成计划",
                current_epoch=run.control_epoch,
            )
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == plan_id,
                DirectorMasterRunPlan.master_run_id == run.id,
                DirectorMasterRunPlan.project_id == self._project.id,
            )
        )
        if plan is None:
            raise NotFoundError("master run plan not found")
        if (
            plan.decision_ref != decision_ref or plan.plan_hash != expected_plan_hash
            or plan_hash(plan.schema_version, plan.plan_data) != expected_plan_hash
        ):
            raise state_conflict("MASTER_RUN_PLAN_DECISION", "点选的确认项与计划内容不一致")
        if is_retired_film_plan(plan):
            raise retired_film_plan()
        current = await self._catalog.current_plan(run)
        if continue_after_apply and (
            plan.schema_version != COMPLETE_FILM_SCHEMA or current is None
            or run.status != "paused" or run.desired_state != "pause"
            or plan.plan_data.get("supersedes_plan_id") != str(current.id)
        ):
            raise state_conflict(
                "MASTER_RUN_STATE_CONFLICT", "仅可在替换已暂停的成片计划时同时继续制作。",
            )
        if current is not None and plan.revision < current.revision:
            raise state_conflict(
                "MASTER_RUN_PLAN_SUPERSEDED", "不能把目标退回到更早的计划快照",
                current_plan_revision=current.revision,
            )
        basis = plan.plan_data.get("decision_basis")
        if not isinstance(basis, dict) or not await self._basis_matches(run, basis):
            raise state_conflict("MASTER_RUN_PLAN_STALE", "计划的原始确认依据已变化，请重新预览")
        if plan.schema_version == SHOT_BATCH_SCHEMA:
            latest_revision = await self._session.scalar(select(func.max(
                DirectorMasterRunPlan.revision,
            )).where(DirectorMasterRunPlan.master_run_id == run.id))
            if run.current_plan_id is not None or latest_revision != plan.revision:
                raise state_conflict(
                    "MASTER_RUN_PLAN_STALE", "请确认尚未制作目标的最新批量预览。",
                )
            await require_shot_batch_confirmation(
                self._session, project=self._project, actor=self._actor, plan=plan,
            )
        if plan.schema_version == COMPLETE_FILM_SCHEMA:
            pending = await latest_pending_film_plan(self._session, run)
            if pending is None or pending.id != plan.id:
                raise state_conflict(
                    "MASTER_RUN_PLAN_STALE", "此方案已失效，请核对最新待确认方案。",
                )
            await require_complete_film_inputs(
                self._session, project_id=run.project_id, project_version=self._project.version,
                expected=plan.plan_data["input_versions"],
            )
            film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
            reserved = await reserved_production_calls(
                self._session, project_id=run.project_id, run_id=run.id,
            )
            if reserved != plan.plan_data["provider_reservations"]:
                raise state_conflict("MASTER_RUN_PLAN_STALE", "作品或生产占用已变化，请重新预览")
            carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
            story_before = plan.plan_data.get("story_before")
            if isinstance(story_before, dict):
                updates = await require_film_story_updates(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                await require_film_story_additions(
                    self._session, project_id=run.project_id, film=film, story_before=story_before,
                )
                if [item.model_dump(mode="json") for item in updates] != plan.plan_data.get(
                    "story_update_previews",
                ):
                    raise state_conflict(
                        "COMPLETE_FILM_PLAN_STALE", "被修改的原文已变化，请重新预览。",
                    )
            elif STORY_FLOW_KEY not in carried:
                await require_empty_story(self._session, self._project.id)
            frozen_facts = cast(dict[str, object], plan.plan_data["generation_facts"])
            sources = read_source_basis(plan.plan_data.get(PLAN_SOURCE_BASIS))
            if expression_plan := read_film_expression_plan(plan.plan_data, film):
                await require_film_expression_sources(
                    self._session, project=self._project, actor=self._actor,
                    frozen=expression_plan, sources=sources,
                )
            original = delivered_film_input(plan.plan_data)
            media: dict[int, dict[str, DeliveredMediaBinding]] = {}
            if original is not None:
                if await self._catalog.delivered_origin(run) != original:
                    raise delivered_film_stale()
                origin_run, _ = await self._catalog.original_film_plan(
                    original.base, thread_id=run.source_thread_id,
                )
                if origin_run.revision != original.run_revision:
                    raise delivered_film_stale()
                production = require_film_production(self._film_production)
                for item in original.episodes:
                    await production.original_delivery(
                        project_id=run.project_id, evidence=item,
                    )
                for episode in film.episodes:
                    if proof := delivered_render_media(plan.plan_data, episode.episode_number):
                        await production.require_delivered_media(
                            project_id=run.project_id, actor_id=run.actor_id, media=proof,
                        )
                        media[episode.episode_number] = proof.bindings
            revision = plan.plan_data.get("film_revision")
            diff = FilmRevisionDiff.model_validate(revision) if revision is not None else None
            qualify_choice = diff.model_choice_flow_key if diff is not None else None
            if diff is not None and qualify_choice is not None:
                await require_unstarted_model_choice(
                    self._session, run=run, affected=diff.affected_generation_keys,
                )
            timelines, facts = await self._film_scope.freeze(
                run, film, carried, frozen_facts, sources=sources,
                story_before=story_before if isinstance(story_before, dict) else None,
                delivered_media=media,
                retained_deliveries=retained_film_deliveries(plan.plan_data),
                delivered=original, qualify_model_choice=qualify_choice,
            )
            render_sources = await self._film_scope.freeze_render_sources(
                run, film, carried, sources,
            )
            if (
                timelines != plan.plan_data["timelines"] or facts != frozen_facts
                or render_sources != plan.plan_data.get(RENDER_PLAN_CONTEXT_SOURCES, [])
            ):
                raise state_conflict(
                    "COMPLETE_FILM_PLAN_STALE", "素材、模型或外发许可已变化，请重新预览",
                )
        # A command rejection is returned per item. Roll back all changes made by
        # this item even when validation of a later flow fails after a flush.
        async with self._session.begin_nested():
            await self._activate_plan(run, plan, continue_after_apply=continue_after_apply)
        return plan

    async def _activate_plan(
        self, run: DirectorMasterRun, plan: DirectorMasterRunPlan, *, continue_after_apply: bool,
    ) -> None:
        run.current_plan_id = plan.id
        if plan.plan_data.get("supersedes_plan_id") is not None:
            run.goal = str(plan.plan_data["goal"])
        run.control_epoch += 1
        run.revision += 1
        if continue_after_apply:
            require_run_edge(run, "waiting")
            run.desired_state = "run"
        if run.status == "planning" or continue_after_apply:
            run.status = "waiting"
            run.wait_reason = "production_pending"
        run.updated_at = datetime.now(UTC)
        await self._session.flush()
        # Flow dispositions must cover every prior non-terminal instance before
        # the new plan may create its own frozen instances. Retained flows keep
        # their original plan identity and are not duplicated.
        flows = self._flows
        dispositions = await flows.apply_dispositions(
            run=run,
            plan=plan,
            dispositions=normalize_dispositions(plan.plan_data.get("flow_dispositions")),
        )
        retained = dispositions.get("retained_flow_keys")
        await flows.create_from_plan(
            run=run,
            plan=plan,
            created_by_turn_id=plan.created_by_turn_id,
            skip_flow_keys=set(retained) if isinstance(retained, list) else (),
        )
        await append_master_run_notice(
            self._session, project_id=self._project.id, actor_id=self._actor.id,
            notice=MasterRunPlanApplied(
                run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
                applied_run_revision=run.revision, control_epoch=run.control_epoch,
            ),
        )
