"""Project-facing MasterRun entry points for goals, immutable plans and control."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.contracts.delivered_film import (
    DeliveredFilmBase,
    DeliveredFilmEvidence,
    DeliveredFirstFrameBinding,
    DeliveredMediaBinding,
)
from app.contracts.director_shot_batch import SHOT_BATCH_SCHEMA, ShotBatchProposalInput
from app.contracts.production_facts import ProductionRunPort
from app.contracts.production_film import (
    ProductionFilmPort,
)
from app.director.agent_facts import GoalExecutionRead
from app.director.agent_sources import (
    AgentSourceBasis,
)
from app.director.business_flows import (
    BusinessFlowDefinitionRegistry,
    BusinessFlowService,
)
from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    CompleteFilmPreview,
)
from app.director.film_model_choice import FilmModelChoice
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionBase,
    FilmRevisionInput,
)
from app.director.film_timing_advice import FilmTimingAdvice
from app.director.master_run_control import CONTROL_OPERATIONS, MasterRunControl
from app.director.master_run_film_candidate import MasterRunFilmCandidate
from app.director.master_run_film_scope import MasterRunFilmScope
from app.director.master_run_goal import MasterRunGoals
from app.director.master_run_models import (
    DirectorMasterRun,
    DirectorMasterRunPlan,
)
from app.director.master_run_plan import MasterRunPlans, validate_plan_data
from app.director.master_run_plan_catalog import (
    ConfirmedFilmPlanRead,
    MasterRunPlanCatalog,
    can_revise_film_plan,
    is_unconfirmed_film_planning,
    latest_pending_film_plan,
    pending_film_basis,
    pending_film_basis_matches,
)
from app.director.master_run_plan_contract import (
    PLAN_COMMAND,
    PLAN_SCHEMA_VERSION,
    PlanConfirmation,
    plan_hash,
)
from app.director.master_run_state import (
    ALLOWED_EDGES,
    lock_master_run,
)
from app.director.shot_batch_plan import prepare_shot_batch_plan
from app.director.turn_models import DirectorTurn


class MasterRunService:
    """Use cases share the caller-owned transaction and project scope."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        actor: User,
        project: Project,
        flow_registry: BusinessFlowDefinitionRegistry | None = None,
        run_production: ProductionRunPort | None = None,
        film_production: ProductionFilmPort | None = None,
    ) -> None:
        self._session = session
        self._project = project
        self._actor = actor
        self._business_flows = BusinessFlowService(
            session, actor=actor, project=project, registry=flow_registry,
            run_production=run_production,
        )
        self._catalog = MasterRunPlanCatalog(
            session, actor=actor, project=project, flows=self._business_flows,
            film_production=film_production,
        )
        film_scope = MasterRunFilmScope(
            session, actor=actor, project=project, film_production=film_production,
            run_production=run_production,
        )
        self._plans = MasterRunPlans(
            session, actor=actor, project=project, flows=self._business_flows,
            film_production=film_production, catalog=self._catalog, film_scope=film_scope,
        )
        self._film = MasterRunFilmCandidate(
            session, actor=actor, project=project, flows=self._business_flows,
            film_production=film_production, catalog=self._catalog, film_scope=film_scope,
            plans=self._plans,
        )
        self._goals = MasterRunGoals(
            session, actor=actor, project=project, flows=self._business_flows,
            run_production=run_production, catalog=self._catalog,
        )
        self._control = MasterRunControl(
            session, actor=actor, project=project, flows=self._business_flows,
            run_production=run_production, catalog=self._catalog,
        )

    validate_plan_data = staticmethod(validate_plan_data)

    def _flows(self) -> BusinessFlowService:
        return self._business_flows

    async def _locked(self, run_id: UUID) -> DirectorMasterRun:
        return await lock_master_run(self._session, project_id=self._project.id, run_id=run_id)

    async def get(self, run_id: UUID) -> DirectorMasterRun:
        return await self._goals.get(run_id)

    async def list_runs(
        self, *, status: str | None = None, include_archived: bool = False,
        limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        return await self._goals.list_runs(
            status=status, include_archived=include_archived, limit=limit, offset=offset,
        )

    async def list_readable_goals(
        self, *, thread_id: UUID, limit: int = 6, offset: int = 0,
    ) -> list[DirectorMasterRun]:
        return await self._goals.list_readable_goals(
            thread_id=thread_id, limit=limit, offset=offset,
        )

    async def create_for_origin_turn(
        self, *, turn_id: UUID, goal: str,
    ) -> DirectorMasterRun:
        return await self._goals.create_for_origin_turn(turn_id=turn_id, goal=goal)

    async def last_verification(self, run: DirectorMasterRun) -> dict[str, object] | None:
        return await self._goals.last_verification(run)

    async def activity(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        unresolved_external_count: int | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> tuple[str, str | None]:
        return await self._goals.activity(
            run, plan=plan, unresolved_external_count=unresolved_external_count,
            film_preview=film_preview,
        )

    async def summary(
        self, run: DirectorMasterRun, *, plan: DirectorMasterRunPlan | None = None,
        film_preview: CompleteFilmPreview | None = None,
    ) -> dict[str, Any]:
        return await self._goals.summary(run, plan=plan, film_preview=film_preview)

    async def list_plans(
        self, run_id: UUID, *, limit: int = 50, offset: int = 0,
    ) -> list[DirectorMasterRunPlan]:
        return await self._catalog.list_plans(run_id, limit=limit, offset=offset)

    async def get_plan(self, run_id: UUID, plan_id: UUID) -> DirectorMasterRunPlan:
        return await self._catalog.get_plan(run_id, plan_id)

    async def current_plan(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        return await self._catalog.current_plan(run)

    async def plan_by_id(self, plan_id: UUID) -> DirectorMasterRunPlan | None:
        return await self._catalog.plan_by_id(plan_id)

    async def read_confirmed_film_plan(
        self, run_id: UUID, *, thread_id: UUID, model_resolution: dict[str, object],
        content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        return await self._catalog.read_confirmed_film_plan(
            run_id, thread_id=thread_id, model_resolution=model_resolution,
            content_bytes=content_bytes,
        )

    async def read_confirmed_film_plan_section(
        self, run_id: UUID, *, thread_id: UUID, request: FilmPlanSectionInput,
        model_resolution: dict[str, object], content_bytes: int = 4096,
    ) -> ConfirmedFilmPlanRead:
        return await self._catalog.read_confirmed_film_plan_section(
            run_id, thread_id=thread_id, request=request, model_resolution=model_resolution,
            content_bytes=content_bytes,
        )

    async def film_revision_bases(self, run: DirectorMasterRun) -> list[FilmRevisionBase]:
        return await self._catalog.film_revision_bases(run)

    async def freeze_delivered_film(
        self, base: DeliveredFilmBase, *, thread_id: UUID,
    ) -> DeliveredFilmEvidence:
        return await self._catalog.freeze_delivered_film(base, thread_id=thread_id)

    async def delivered_revision_content(
        self, evidence: DeliveredFilmEvidence, plan: DirectorMasterRunPlan,
    ) -> tuple[
        CompleteFilmPlanInput, dict[int, dict[str, DeliveredMediaBinding]],
        tuple[DeliveredFirstFrameBinding, ...],
    ]:
        return await self._catalog.delivered_revision_content(evidence, plan)

    async def draft_voice_timing(
        self, turn: DirectorTurn, read: GoalExecutionRead,
    ) -> FilmTimingAdvice | None:
        return await self._catalog.draft_voice_timing(turn, read)

    async def revision_film_base(
        self, turn: DirectorTurn, base: FilmRevisionBase, *, lock: bool = True,
    ) -> DirectorMasterRunPlan:
        return await self._catalog.revision_film_base(turn, base, lock=lock)

    async def confirmed_complete_film(self, run: DirectorMasterRun) -> DirectorMasterRunPlan | None:
        return await self._catalog.confirmed_complete_film(run)

    async def complete_film_preview(
        self, plan: DirectorMasterRunPlan,
    ) -> CompleteFilmPreview | None:
        return await self._catalog.complete_film_preview(plan)

    async def append_plan(
        self,
        *,
        run_id: UUID,
        proposal_id: UUID,
        plan_data: dict[str, object],
        created_by_turn_id: UUID | None = None,
        schema_version: str = PLAN_SCHEMA_VERSION,
    ) -> DirectorMasterRunPlan:
        return await self._plans.append_plan(
            run_id=run_id, proposal_id=proposal_id, plan_data=plan_data,
            created_by_turn_id=created_by_turn_id, schema_version=schema_version,
        )

    async def apply_plan(
        self, *, run_id: UUID, plan_id: UUID, expected_revision: int,
        expected_control_epoch: int, decision_ref: UUID, expected_plan_hash: str,
        continue_after_apply: bool = False,
    ) -> DirectorMasterRunPlan:
        return await self._plans.apply_plan(
            run_id=run_id, plan_id=plan_id, expected_revision=expected_revision,
            expected_control_epoch=expected_control_epoch, decision_ref=decision_ref,
            expected_plan_hash=expected_plan_hash, continue_after_apply=continue_after_apply,
        )

    async def propose_shot_batch(
        self, turn: DirectorTurn, *, selection: ShotBatchProposalInput,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        if turn.master_run_id is None:
            raise ValueError("batch proposals require a goal-bound turn")
        run = await self._locked(turn.master_run_id)
        data = await prepare_shot_batch_plan(
            self._session, actor=self._actor, project=self._project, run=run,
            turn=turn, selection=selection,
        )
        return await self._plans.propose_delivery_plan(
            run, data, turn_id=turn.id, schema_version=SHOT_BATCH_SCHEMA,
        )

    async def propose_complete_film(
        self, turn: DirectorTurn, *, film: CompleteFilmPlanInput | None = None,
        revision: FilmRevisionInput | None = None,
        max_provider_calls: int | None = None,
        source_basis: AgentSourceBasis,
    ) -> tuple[DirectorMasterRunPlan, UUID]:
        return await self._film.propose_complete_film(
            turn, film=film, revision=revision, max_provider_calls=max_provider_calls,
            source_basis=source_basis,
        )

    async def propose_complete_film_for_run(
        self, *, run_id: UUID, expected_run_revision: int, film: CompleteFilmPlanInput,
        base: FilmRevisionBase | None = None,
    ) -> DirectorMasterRunPlan:
        return await self._film.propose_complete_film_for_run(
            run_id=run_id, expected_run_revision=expected_run_revision, film=film, base=base,
        )

    async def propose_model_choice(
        self, *, run_id: UUID, expected_run_revision: int, base: FilmRevisionBase,
        model_choice: FilmModelChoice,
    ) -> DirectorMasterRunPlan:
        return await self._film.propose_model_choice(
            run_id=run_id, expected_run_revision=expected_run_revision, base=base,
            model_choice=model_choice,
        )

    async def require_revisable_film_plan(self, plan: DirectorMasterRunPlan) -> None:
        return await self._film.require_revisable_film_plan(plan)

    async def control(
        self, *, run_id: UUID, operation: str, expected_revision: int, reason: str = "",
    ) -> dict[str, object]:
        return await self._control.control(
            run_id=run_id, operation=operation, expected_revision=expected_revision, reason=reason,
        )

    async def archive(
        self, *, run_id: UUID, expected_revision: int, archived: bool,
    ) -> DirectorMasterRun:
        return await self._control.archive(
            run_id=run_id, expected_revision=expected_revision, archived=archived,
        )

    async def retry_complete_film_step(
        self, *, run_id: UUID, expected_revision: int, instance_id: UUID, step_key: str,
    ) -> DirectorMasterRun:
        return await self._control.retry_complete_film_step(
            run_id=run_id, expected_revision=expected_revision, instance_id=instance_id,
            step_key=step_key,
        )


__all__ = [
    "ALLOWED_EDGES",
    "CONTROL_OPERATIONS",
    "ConfirmedFilmPlanRead",
    "MasterRunService",
    "PLAN_COMMAND",
    "PLAN_SCHEMA_VERSION",
    "PlanConfirmation",
    "can_revise_film_plan",
    "is_unconfirmed_film_planning",
    "latest_pending_film_plan",
    "pending_film_basis",
    "pending_film_basis_matches",
    "plan_hash",
]
