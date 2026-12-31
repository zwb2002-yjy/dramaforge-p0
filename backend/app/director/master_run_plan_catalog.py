"""Scoped reads of immutable plan candidates, confirmed plans and delivered film facts."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from math import gcd
from typing import Literal, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.access.models import Project, User, Workspace
from app.contracts.delivered_film import (
    DeliveredEpisodeSnapshot,
    DeliveredFilmBase,
    DeliveredFilmEvidence,
    DeliveredFirstFrameBinding,
    DeliveredMediaBinding,
)
from app.contracts.production_film import (
    CompleteFilmDraftGeneration,
    CompleteFilmDraftVoiceExecution,
    CompleteFilmGenerationPreview,
    ProductionFilmPort,
)
from app.director.agent_facts import GoalExecutionRead
from app.director.agent_sources import (
    AgentSourceBasis,
    require_plan_sources,
)
from app.director.assistant_models import DirectorThread
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import (
    BusinessFlowService,
    validate_plan_flows,
)
from app.director.complete_film_inputs import (
    CompleteFilmInputChange,
    complete_film_input_changes,
    read_complete_film_inputs,
    story_with_adopted_versions,
)
from app.director.complete_film_plan import (
    SCHEMA_VERSION as COMPLETE_FILM_SCHEMA,
)
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmChanges,
    CompleteFilmEpisodePreview,
    CompleteFilmPlanInput,
    CompleteFilmPreview,
    CompleteFilmRenderFrame,
    CompleteFilmReviewTarget,
    CompleteFilmSourceFact,
    CompleteFilmStepPreview,
    FilmReceipts,
    FilmStepKey,
    FilmStoryUpdatePreview,
    complete_film_definitions,
    complete_film_story_matches,
    film_episode_key,
    film_media_key,
    require_empty_story,
    require_film_production,
)
from app.director.delivered_film import (
    delivered_film_draft,
    delivered_film_input,
    delivered_film_stale,
    delivery_from_receipt,
    retained_film_deliveries,
)
from app.director.film_expression_views import film_expression_views
from app.director.film_expressions import read_film_expression_plan
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmPlanSectionRead,
    FilmRevisionBase,
    read_film_plan_section,
)
from app.director.film_timing_advice import FilmTimingAdvice, draft_voice_timing_repair
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunPlan,
)
from app.director.master_run_plan_contract import PLAN_COMMAND, plan_hash
from app.director.master_run_state import (
    get_master_run,
    get_project_plan,
    lock_master_run,
    state_conflict,
)
from app.director.natural_goal import film_basis, is_natural_turn, target_run_id
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.editing.adapter import EditingAdapter
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

FilmStepRecord = tuple[
    DirectorBusinessFlowInstance, DirectorBusinessFlowStep, DirectorBusinessFlowStepAttempt | None,
]


@dataclass(frozen=True)
class ConfirmedFilmPlanRead:
    """A bounded read plus private provenance for rechecking later model submissions.

    Only ``master_run_id`` and ``page`` belong in a tool response. ``source_basis``
    stays with the caller's internal tool receipt and submission checks.
    """

    master_run_id: UUID
    page: FilmPlanSectionRead
    source_basis: AgentSourceBasis


def is_unconfirmed_film_planning(run: DirectorMasterRun) -> bool:
    return run.status == "planning" and run.desired_state == "run" and run.current_plan_id is None


def can_revise_film_plan(run: DirectorMasterRun) -> bool:
    return is_unconfirmed_film_planning(run) or (
        run.status == "paused" and run.desired_state == "pause" and run.current_plan_id is not None
    )


def film_plan_scope(run: DirectorMasterRun) -> Select[tuple[DirectorMasterRunPlan]]:
    return select(DirectorMasterRunPlan).where(
        DirectorMasterRunPlan.master_run_id == run.id,
        DirectorMasterRunPlan.project_id == run.project_id,
        DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
    )


async def latest_pending_film_plan(
    session: AsyncSession, run: DirectorMasterRun,
) -> DirectorMasterRunPlan | None:
    result = await session.execute(
        film_plan_scope(run).join(
            DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
        ).where(
            DirectorProposalItem.project_id == run.project_id,
            DirectorProposalItem.command == PLAN_COMMAND,
            DirectorProposalItem.status == "pending",
        ).order_by(DirectorMasterRunPlan.revision.desc()).limit(1)
    )
    return result.scalar_one_or_none()


def pending_film_basis(
    run: DirectorMasterRun, candidate: DirectorMasterRunPlan | None,
) -> dict[str, object]:
    return {
        "run_revision": run.revision,
        "pending_plan": ({
            "plan_id": str(candidate.id), "revision": candidate.revision,
            "plan_hash": candidate.plan_hash,
        } if candidate is not None else None),
    }


def pending_film_basis_matches(
    turn: DirectorTurn, run: DirectorMasterRun, candidate: DirectorMasterRunPlan | None,
) -> bool:
    if candidate is not None and (
        plan_hash(candidate.schema_version, candidate.plan_data) != candidate.plan_hash
    ):
        return False
    expected = film_basis(turn, "pending_film_basis")
    if expected == pending_film_basis(run, candidate):
        return True
    # A later step of this same Turn may observe the candidate it wrote.
    return (
        isinstance(expected, dict) and expected.get("run_revision") == run.revision
        and candidate is not None and candidate.created_by_turn_id == turn.id
        and candidate.revision == turn.plan_revision
    )


def film_revision_ref(
    run: DirectorMasterRun,
    plan: DirectorMasterRunPlan,
    kind: Literal["pending", "accepted", "delivered"],
) -> FilmRevisionBase:
    return FilmRevisionBase(
        kind=kind, plan_id=plan.id, plan_revision=plan.revision, plan_hash=plan.plan_hash,
        run_revision=run.revision,
    )


def film_plan_intact(plan: DirectorMasterRunPlan) -> bool:
    return (
        plan.schema_version == COMPLETE_FILM_SCHEMA
        and plan_hash(plan.schema_version, plan.plan_data) == plan.plan_hash
    )


class MasterRunPlanCatalog:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flows: BusinessFlowService,
        film_production: ProductionFilmPort | None,
    ) -> None:
        self._session = session
        self._actor = actor
        self._project = project
        self._flows = flows
        self._film_production = film_production

    async def list_plans(
        self, run_id: UUID, *, limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRunPlan]:
        await get_master_run(self._session, self._project.id, run_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValidationAppError("Invalid plan page")
        return list(
            await self._session.scalars(
                select(DirectorMasterRunPlan)
                .where(
                    DirectorMasterRunPlan.master_run_id == run_id,
                    DirectorMasterRunPlan.project_id == self._project.id,
                )
                .order_by(DirectorMasterRunPlan.revision.desc())
                .limit(limit)
                .offset(offset)
            )
        )

    async def get_plan(self, run_id: UUID, plan_id: UUID) -> DirectorMasterRunPlan:
        await get_master_run(self._session, self._project.id, run_id)
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan).where(
                DirectorMasterRunPlan.id == plan_id,
                DirectorMasterRunPlan.master_run_id == run_id,
                DirectorMasterRunPlan.project_id == self._project.id,
            )
        )
        if plan is None:
            raise NotFoundError("master run plan not found")
        return plan

    async def current_plan(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        if run.current_plan_id is None:
            return None
        return await self.plan_by_id(run.current_plan_id)

    async def plan_by_id(self, plan_id: UUID) -> DirectorMasterRunPlan | None:
        return await get_project_plan(self._session, project_id=self._project.id, plan_id=plan_id)

    async def read_confirmed_film_plan(
        self, run_id: UUID, *, thread_id: UUID, model_resolution: dict[str, object],
        content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        """Read the bounded directory of this goal's current confirmed plan.

        This does not bind the conversation to a goal or grant revision authority.
        The returned base identifies the immutable plan for subsequent page reads.
        """
        require_project_scope(self._session, self._project.id)
        run = await self._session.scalar(select(DirectorMasterRun).where(
            DirectorMasterRun.id == run_id,
            DirectorMasterRun.project_id == self._project.id,
            DirectorMasterRun.workspace_id == self._project.workspace_id,
            DirectorMasterRun.actor_id == self._actor.id,
            DirectorMasterRun.source_thread_id == thread_id,
        ).execution_options(populate_existing=True))
        if run is None or run.current_plan_id is None:
            raise NotFoundError("confirmed film plan not found")
        plan = await self._session.scalar(select(DirectorMasterRunPlan).where(
            DirectorMasterRunPlan.id == run.current_plan_id,
            DirectorMasterRunPlan.master_run_id == run.id,
            DirectorMasterRunPlan.project_id == self._project.id,
        ).execution_options(populate_existing=True))
        if plan is None:
            raise NotFoundError("confirmed film plan not found")
        return await self.read_confirmed_film_plan_section(
            run_id, thread_id=thread_id, model_resolution=model_resolution,
            content_bytes=content_bytes,
            request=FilmPlanSectionInput(
                base=FilmRevisionBase(
                    kind="accepted", plan_id=plan.id, plan_revision=plan.revision,
                    plan_hash=plan.plan_hash, run_revision=run.revision,
                ),
                section="index",
            ),
        )

    async def read_confirmed_film_plan_section(
        self, run_id: UUID, *, thread_id: UUID, request: FilmPlanSectionInput,
        model_resolution: dict[str, object], content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        """Read an exact previously confirmed plan, never substitute the latest one.

        ``base.run_revision`` records the directory read, not a control precondition:
        progress, pause or replacement cannot change the immutable page being read.
        Revision commands retain their separate, stricter admission path.
        """
        require_project_scope(self._session, self._project.id)
        if request.base.kind != "accepted":
            raise ValidationAppError("只读入口仅接受已确认方案的精确引用。")
        plan = await self._session.scalar(
            select(DirectorMasterRunPlan)
            .join(DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id)
            .join(Workspace, Workspace.id == DirectorMasterRun.workspace_id)
            .join(DirectorThread, DirectorThread.id == DirectorMasterRun.source_thread_id)
            .join(
                DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref,
            )
            .join(DirectorProposal, DirectorProposal.id == DirectorProposalItem.proposal_id)
            .where(
                DirectorMasterRun.id == run_id,
                DirectorMasterRun.project_id == self._project.id,
                DirectorMasterRun.workspace_id == self._project.workspace_id,
                DirectorMasterRun.actor_id == self._actor.id,
                DirectorMasterRun.source_thread_id == thread_id,
                Workspace.owner_user_id == self._actor.id,
                DirectorThread.project_id == self._project.id,
                DirectorThread.created_by == self._actor.id,
                DirectorThread.scope_type == "project",
                DirectorThread.scope_entity_id == self._project.id,
                DirectorMasterRunPlan.id == request.base.plan_id,
                DirectorMasterRunPlan.project_id == self._project.id,
                DirectorMasterRunPlan.created_by_actor_id == self._actor.id,
                DirectorMasterRunPlan.schema_version == COMPLETE_FILM_SCHEMA,
                DirectorProposalItem.project_id == self._project.id,
                DirectorProposal.project_id == self._project.id,
                DirectorProposal.thread_id == thread_id,
                DirectorProposal.created_by == self._actor.id,
            ).execution_options(populate_existing=True)
        )
        if plan is None:
            raise NotFoundError("confirmed film plan not found")
        if (
            plan.revision != request.base.plan_revision or plan.plan_hash != request.base.plan_hash
            or not await self.plan_confirmed(plan, lock=False)
        ):
            raise state_conflict("MASTER_RUN_PLAN_STALE", "已确认方案引用不匹配或确认依据已失效。")
        basis = await require_plan_sources(
            self._session, plan=plan, project=self._project, actor_id=self._actor.id,
            thread_id=thread_id, model_resolution=model_resolution,
        )
        film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
        return ConfirmedFilmPlanRead(
            master_run_id=run_id, source_basis=basis,
            page=read_film_plan_section(film, request=request, content_bytes=content_bytes),
        )

    async def film_revision_bases(self, run: DirectorMasterRun) -> list[FilmRevisionBase]:
        """Capture available immutable sources while the caller holds the goal lock."""
        pending = await latest_pending_film_plan(self._session, run)
        bases = []
        if (
            pending is not None
            and plan_hash(pending.schema_version, pending.plan_data) == pending.plan_hash
        ):
            bases.append(film_revision_ref(run, pending, "pending"))
        if current := await self.confirmed_complete_film(run):
            bases.append(film_revision_ref(run, current, "accepted"))
        return bases

    async def original_film_plan(
        self, base: DeliveredFilmBase, *, thread_id: UUID,
    ) -> tuple[DirectorMasterRun, DirectorMasterRunPlan]:
        run = await get_master_run(self._session, self._project.id, base.master_run_id)
        if (
            run.status != "succeeded" or run.current_plan_id != base.plan_id
            or run.workspace_id != self._project.workspace_id
            or run.actor_id != self._actor.id or run.source_thread_id != thread_id
        ):
            raise delivered_film_stale()
        plan = await self.confirmed_complete_film(run)
        if (
            plan is None or plan.revision != base.plan_revision or plan.plan_hash != base.plan_hash
            or not film_plan_intact(plan)
        ):
            raise delivered_film_stale()
        return run, plan

    async def freeze_delivered_film(
        self, base: DeliveredFilmBase, *, thread_id: UUID,
    ) -> DeliveredFilmEvidence:
        run, plan = await self.original_film_plan(base, thread_id=thread_id)
        film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
        receipts = {
            instance.flow_key: await self._flows.complete_film_receipts(instance.id)
            for instance in await self._flows.list_for_run(run.id) if instance.plan_id == plan.id
        }
        story = receipts.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story is None:
            raise delivered_film_stale()
        retained = retained_film_deliveries(plan.plan_data)
        episodes = []
        try:
            for episode in film.episodes:
                number = episode.episode_number
                if (prior := retained.get(number)) is None:
                    raw = receipts.get(film_episode_key(number), {}).get("deliver")
                    if raw is None:
                        raise delivered_film_stale()
                    prior = delivery_from_receipt(number, raw)
                episodes.append(prior)
        except ValidationError as exc:
            raise delivered_film_stale() from exc
        frozen = DeliveredFilmEvidence(
            base=base, run_revision=run.revision, story=story, episodes=tuple(episodes),
        )
        _, _, first_frames = await self.delivered_revision_content(frozen, plan)
        return frozen.model_copy(update={"first_frames": first_frames})

    async def delivered_revision_content(
        self, evidence: DeliveredFilmEvidence, plan: DirectorMasterRunPlan,
    ) -> tuple[
        CompleteFilmPlanInput, dict[int, dict[str, DeliveredMediaBinding]],
        tuple[DeliveredFirstFrameBinding, ...],
    ]:
        production = require_film_production(self._film_production)
        snapshots: dict[int, DeliveredEpisodeSnapshot] = {}
        for episode in evidence.episodes:
            snapshots[episode.episode_number] = await production.original_delivery(
                project_id=self._project.id, evidence=episode,
            )
        try:
            parent = delivered_film_input(plan.plan_data)
            return delivered_film_draft(
                CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"]), snapshots,
                inherited_frames=parent.first_frames if parent is not None else (),
            )
        except ValidationError as exc:
            raise delivered_film_stale() from exc

    async def delivered_origin(self, run: DirectorMasterRun) -> DeliveredFilmEvidence | None:
        origin = await self._session.scalar(select(DirectorTurn).where(
            DirectorTurn.id == run.origin_turn_id,
            DirectorTurn.project_id == run.project_id,
            DirectorTurn.workspace_id == run.workspace_id,
            DirectorTurn.actor_id == run.actor_id,
            DirectorTurn.thread_id == run.source_thread_id,
        ))
        return delivered_film_input(origin.intent_snapshot) if origin is not None else None

    async def draft_voice_timing(
        self, turn: DirectorTurn, read: GoalExecutionRead,
    ) -> FilmTimingAdvice | None:
        return await draft_voice_timing_repair(
            self._session, project=self._project, turn=turn, read=read,
            production=self._film_production, flows=self._flows, catalog=self,
        )

    async def revision_film_base(
        self, turn: DirectorTurn, base: FilmRevisionBase, *, lock: bool = True,
    ) -> DirectorMasterRunPlan:
        def stale() -> ConflictError:
            return state_conflict("MASTER_RUN_PLAN_STALE", "修订所依据的方案已变化，请重新读取。")

        frozen = turn.intent_snapshot.get("film_revision_bases")
        natural = is_natural_turn(turn)
        run_id = target_run_id(turn) if natural else turn.master_run_id
        if (
            run_id is None or turn.scope_type != "project"
            or turn.scope_entity_id != self._project.id
            or (natural and turn.master_run_id not in (None, run_id))
            or turn.intent_snapshot.get("intent") not in {"revise_goal", "create_goal", "director"}
            or not isinstance(frozen, list) or base.model_dump(mode="json") not in frozen
        ):
            raise stale()
        run = (
            await lock_master_run(
                self._session, project_id=self._project.id, run_id=run_id,
            ) if lock else await get_master_run(self._session, self._project.id, run_id)
        )
        if (
            turn.project_id != run.project_id or turn.actor_id != run.actor_id
            or self._actor.id != run.actor_id or turn.thread_id != run.source_thread_id
            or turn.workspace_id != run.workspace_id
            or run.workspace_id != self._project.workspace_id
        ):
            raise stale()
        pending = await latest_pending_film_plan(self._session, run)
        if film_basis(turn, "pending_film_basis") != pending_film_basis(run, pending):
            raise stale()
        if base.kind == "delivered":
            delivered = await self.delivered_origin(run)
            if delivered is None or run.status not in {"planning", "paused"}:
                raise stale()
            original, plan = await self.original_film_plan(
                delivered.base, thread_id=run.source_thread_id,
            )
            if film_revision_ref(original, plan, "delivered") != base:
                raise stale()
            return plan
        if natural:
            # An ordinary message can inspect an active plan. Only acceptance of an
            # actual draft uses the existing pause control, within its savepoint.
            if run.archived_at is not None or not (
                can_revise_film_plan(run) or (
                    run.current_plan_id is not None and run.desired_state == "run"
                    and run.status in {"waiting", "running"}
                )
            ):
                raise stale()
        elif (
            turn.intent_snapshot.get("intent") != "revise_goal"
            or not can_revise_film_plan(run) or run.revision != base.run_revision
        ):
            raise stale()
        current_plan = pending if base.kind == "pending" else await self.current_plan(run)
        # The immutable base was selected before a possible pause advanced only
        # the run revision. The separate live basis check above still fences it.
        expected = base.model_copy(update={"run_revision": run.revision}) if natural else base
        if (
            current_plan is None or current_plan.schema_version != COMPLETE_FILM_SCHEMA
            or film_revision_ref(run, current_plan, base.kind) != expected
            or plan_hash(current_plan.schema_version, current_plan.plan_data)
            != current_plan.plan_hash
            or (base.kind == "accepted" and not await self.plan_confirmed(current_plan, lock=lock))
        ):
            raise stale()
        return current_plan

    async def plan_confirmed(self, plan: DirectorMasterRunPlan, *, lock: bool = True) -> bool:
        query = select(DirectorProposalItem).where(
            DirectorProposalItem.id == plan.decision_ref,
            DirectorProposalItem.project_id == self._project.id,
        ).execution_options(populate_existing=True)
        decision = await self._session.scalar(query.with_for_update(read=True) if lock else query)
        return bool(
            decision
            and decision.status == "accepted"
            and decision.command == PLAN_COMMAND
            and decision.payload.get("plan_id") == str(plan.id)
            and decision.payload.get("master_run_id") == str(plan.master_run_id)
            and decision.payload.get("plan_hash") == plan.plan_hash
            and plan_hash(plan.schema_version, plan.plan_data) == plan.plan_hash
        )

    async def confirmed_complete_film(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        plan = await self.current_plan(run)
        if (
            plan is not None and plan.schema_version == COMPLETE_FILM_SCHEMA
            and await self.plan_confirmed(plan)
        ):
            return plan
        return None

    async def _film_input_staleness(
        self, plan: DirectorMasterRunPlan, film: CompleteFilmPlanInput,
        recorded: dict[tuple[str, str], FilmStepRecord],
    ) -> tuple[list[CompleteFilmInputChange], set[int]]:
        stale_reasons = complete_film_input_changes(
            await read_complete_film_inputs(
                self._session, project_id=plan.project_id, project_version=self._project.version,
            ),
            plan.plan_data["input_versions"],
        )
        carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
        story_row = recorded.get((STORY_FLOW_KEY, "apply_story"))
        story = carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story_row and story_row[1].status == "succeeded" and story_row[2] is not None:
            story = story_row[2].receipt_ref
        elif story is None and isinstance(before := plan.plan_data.get("story_before"), dict):
            story = before
        stale_episodes: set[int] = set()
        if story is not None:
            episode_receipts = cast(dict[str, dict[str, object]], story["episodes"])
            for episode in film.episodes:
                number = episode.episode_number
                if episode.fork_edit_from is not None:
                    try:
                        await EditingAdapter(self._session).require_fork_source(
                            project_id=plan.project_id,
                            episode_id=UUID(str(episode_receipts[str(number)]["episode_id"])),
                            edit_session_id=episode.fork_edit_from.edit_session_id,
                            timeline_version=episode.fork_edit_from.timeline_version,
                            expected_timeline_hash=episode.fork_edit_from.timeline_hash,
                            lock=False,
                        )
                    except ConflictError:
                        if "edit_fork_changed" not in stale_reasons:
                            stale_reasons.append("edit_fork_changed")
                adoptions = []
                for command in episode.generations:
                    key = film_media_key(number, command.key)
                    row = recorded.get((key, "adopt_media"))
                    receipt = carried.get(key, {}).get("adopt_media")
                    if row and row[1].status == "succeeded" and row[2] is not None:
                        receipt = row[2].receipt_ref
                    if receipt:
                        adoptions.append(receipt)
                expected = story_with_adopted_versions(episode_receipts[str(number)], adoptions)
                if not await complete_film_story_matches(
                    self._session, project_id=plan.project_id, expected=expected, lock=False,
                ):
                    stale_episodes.add(number)
        else:
            try:
                await require_empty_story(self._session, plan.project_id)
            except ConflictError:
                return [*stale_reasons, "story_changed"], set()
        return stale_reasons, stale_episodes

    async def complete_film_preview(
        self, plan: DirectorMasterRunPlan,
    ) -> CompleteFilmPreview | None:
        if plan.schema_version != COMPLETE_FILM_SCHEMA:
            return None
        film = CompleteFilmPlanInput.model_validate(plan.plan_data["complete_film"])
        rows = await self._flows.complete_film_steps(plan)
        recorded = {(instance.flow_key, step.step_key): (instance, step, attempt)
                    for instance, step, attempt in rows}
        stale_reasons, stale_episodes = await self._film_input_staleness(plan, film, recorded)
        expressions = read_film_expression_plan(plan.plan_data, film)
        definitions = {item.definition_key: item for item in complete_film_definitions()}
        specs = validate_plan_flows(plan.plan_data["flows"])
        generation_facts = cast(dict[str, object], plan.plan_data["generation_facts"])
        dialogue_versions = {
            (episode.episode_number, command.key): command.execution.speaker_asset_version_id
            for episode in film.episodes for command in episode.generations
            if isinstance(command, CompleteFilmDraftGeneration)
            and isinstance(command.execution, CompleteFilmDraftVoiceExecution)
        }
        speakers = (
            await self._film_production.describe_dialogue_speakers(
                project_id=plan.project_id, version_ids=set(dialogue_versions.values()),
            ) if self._film_production is not None and dialogue_versions else {}
        )
        steps: dict[str, list[CompleteFilmStepPreview]] = {}
        for spec in specs:
            steps[spec.flow_key] = []
            for action in definitions[spec.definition_key].steps:
                row = recorded.get((spec.flow_key, action.step_key))
                instance, step, attempt = row if row else (None, None, None)
                receipt = attempt.receipt_ref if attempt else None
                waiting_review = receipt.get("review_target") if receipt else None
                wait_reason = step.wait_reason if step else None
                number = cast(int | None, spec.input.get("episode_number"))
                input_stale = bool(stale_reasons) or number in stale_episodes
                facts = generation_facts.get(spec.flow_key)
                if (step and step.status == "pending" and action.step_key == "generate_media"
                        and number is not None and isinstance(facts, dict)
                        and isinstance(reference := facts.get("reference_scope"), dict)
                        and reference.get("source") != "delivered_plan_formal_keyframe"):
                    predecessor = film_media_key(number, str(reference["generation_key"]))
                    source = recorded.get((predecessor, "adopt_media"))
                    if source is None or source[1].status != "succeeded":
                        wait_reason = "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
                if input_stale and (step is None or step.status in {
                    "pending", "ready", "waiting_user", "blocked",
                }) and wait_reason != "unknown_submission":
                    wait_reason = "input_stale"
                steps[spec.flow_key].append(CompleteFilmStepPreview(
                    key=cast(FilmStepKey, action.step_key), flow_key=spec.flow_key,
                    instance_id=instance.id if instance else None,
                    episode_number=number,
                    generation_key=cast(str | None, spec.input.get("generation_key")),
                    status=step.status if step else "proposed",
                    wait_reason=wait_reason,
                    retryable=bool(
                        not input_stale and step and step.status == "waiting_user" and receipt
                        and receipt.get("retryable") is True
                    ),
                    receipt=receipt,
                    review_target=(
                        CompleteFilmReviewTarget.model_validate(waiting_review)
                        if step and step.status == "waiting_user"
                        and isinstance(waiting_review, dict) else None
                    ),
                ))

        timelines = cast(dict[str, dict[str, object]], plan.plan_data["timelines"])
        carried = cast(FilmReceipts, plan.plan_data["carried_receipts"])
        story = carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        if story is None and isinstance(before := plan.plan_data.get("story_before"), dict):
            story = before
        story_episodes = cast(dict[str, dict[str, object]], story["episodes"]) if story else {}
        applied_step = recorded.get((STORY_FLOW_KEY, "apply_story"))
        applied_story = (
            applied_step[2].receipt_ref if applied_step and applied_step[1].status == "succeeded"
            and applied_step[2] is not None else carried.get(STORY_FLOW_KEY, {}).get("apply_story")
        )
        applied_episodes = (
            cast(dict[str, dict[str, object]], applied_story["episodes"]) if applied_story else {}
        )
        story_updates = [FilmStoryUpdatePreview.model_validate(change) for change in cast(
            list[object], plan.plan_data.get("story_update_previews", []),
        )]
        retained = retained_film_deliveries(plan.plan_data)
        limits = cast(dict[str, int], plan.plan_data["limits"])
        episodes = []
        for episode in film.episodes:
            number = episode.episode_number
            episode_key = film_episode_key(number)
            timeline = timelines[str(number)]
            source_facts = [
                CompleteFilmSourceFact.model_validate({
                    "clip_id": clip["id"],
                    "role": "audio" if field == "audio_selection_snapshot" else "visual",
                    "display_name": "已选音轨" if field == "audio_selection_snapshot"
                    else "原作正式素材",
                    "media_kind": "video" if snapshot.get("kind") == "shot_formal" else None,
                    **snapshot,
                })
                for clip in cast(list[dict[str, object]], timeline["clips"])
                for field in ("selection_snapshot", "audio_selection_snapshot")
                if isinstance(snapshot := clip.get(field), dict)
            ]
            frame = None
            first = next(
                (source for source in source_facts
                 if source.clip_id == "film-clip-1" and source.role == "visual"), None,
            )
            if first is not None and first.width and first.height:
                width = max(2, first.width // 2 * 2)
                height = max(2, first.height // 2 * 2)
                divisor = gcd(width, height)
                frame = CompleteFilmRenderFrame(
                    width=width, height=height,
                    aspect_ratio=f"{width // divisor}:{height // divisor}",
                )
            edit = carried.get(episode_key, {})
            updates = [change for change in story_updates if change.episode_number == number]
            story_episode_id = (story_episodes.get(str(number)) or {}).get("episode_id")
            additions = [
                item for item in film.story_additions
                if str(item.parent.episode_id) == str(story_episode_id)
            ]
            story_action: Literal["create", "retain", "update"] = (
                "update" if updates or additions else "retain" if str(number) in story_episodes
                else "create"
            )
            delivery_step = recorded.get((episode_key, "deliver"))
            delivery = (
                delivery_step[2].receipt_ref
                if delivery_step and delivery_step[1].status == "succeeded"
                and delivery_step[2] is not None else None
            )
            expression_evidence = await film_expression_views(
                self._session, plan=plan, project=self._project, actor=self._actor,
                number=number, own_frozen=expressions,
                draft_hash=sha256(episode.story_markdown.encode()).hexdigest(),
                story=applied_episodes.get(str(number)), delivered=delivery,
            )
            episodes.append(CompleteFilmEpisodePreview(
                **episode.model_dump(),
                expression_evidence=expression_evidence,
                outputs=("mp4", "srt") if episode.expects_subtitles else ("mp4",),
                render_frame=frame, source_facts=source_facts,
                generation_facts={
                    command.key: CompleteFilmGenerationPreview.model_validate(
                        generation_facts[film_media_key(number, command.key)],
                    ).model_copy(update={
                        "dialogue_speaker": speakers.get(version) if (
                            (version := dialogue_versions.get((number, command.key))) is not None
                        ) else None,
                    }) for command in episode.generations
                },
                steps=[
                    *(step for command in episode.generations
                      for step in steps[film_media_key(number, command.key)]),
                    *steps.get(episode_key, []),
                ],
                changes=CompleteFilmChanges(
                    story=story_action,
                    editing=("retain" if number in retained or "queue_export" in edit else
                             "replace" if "save_edit" in edit else "create"),
                    prior_story=story_episodes.get(str(number)), prior_edit=edit.get("save_edit"),
                ),
                story_updates=updates,
                retained_delivery=retained.get(number),
                story_additions=additions,
            ))
        if stale_episodes:
            stale_reasons.append("story_changed")
        return CompleteFilmPreview(
            title=film.title, episodes=episodes, story_step=steps[STORY_FLOW_KEY][0],
            max_provider_calls=limits["max_provider_calls"],
            new_provider_calls=cast(int, plan.plan_data["new_provider_calls"]),
            input_stale_reasons=stale_reasons,
        )
