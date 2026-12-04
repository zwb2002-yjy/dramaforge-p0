"""Read confirmed goals and record the owner's explicit, revision-bound controls."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.public_metadata import public_film_plan_data, public_source_metadata
from app.contracts.delivered_film import DeliveredFilmBase
from app.contracts.delivery_verification import (
    AppliedEpisodeReceipt,
    DeliveryPackage,
)
from app.director.complete_film_plan import (
    CompleteFilmPlanInput,
    CompleteFilmPreview,
    CompleteFilmStepPreview,
    FilmStepKey,
)
from app.director.delivered_film import delivered_film_input
from app.director.film_revision import FilmRevisionBase, FilmRevisionDiff
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.plan_retirement import is_retired_film_plan
from app.director.promo_review import PromoCultureReviewRead
from app.director.proposal_models import DirectorProposalItem
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction

router = APIRouter(
    prefix="/projects/{project_id}/director/master-runs",
    tags=["master-runs"],
    dependencies=[Depends(require_selected_workspace)],
)


class CompletionCheck(BaseModel):
    model_config = ConfigDict(extra="allow")
    rule_id: str
    satisfied: bool
    reason_code: str | None = None
    missing_episode_ranges: list[tuple[int, int]] = Field(default_factory=list)
    affected_episode_numbers: list[int] = Field(default_factory=list)
    story_receipts: list[AppliedEpisodeReceipt] = Field(default_factory=list)
    evidence_refs: list[DeliveryPackage] = Field(default_factory=list)


class VerificationRead(BaseModel):
    model_config = ConfigDict(extra="allow")
    source: Literal["system", "historical"]
    satisfied: bool
    checks: list[CompletionCheck]
    culture_review: PromoCultureReviewRead | None = None


class CompleteFilmRetryTarget(BaseModel):
    instance_id: UUID
    step_key: FilmStepKey


class RunRead(BaseModel):
    id: UUID
    project_id: UUID
    source_thread_id: UUID
    origin_turn_id: UUID
    goal: str
    status: str
    desired_state: str
    revision: int
    control_epoch: int
    current_plan_id: UUID | None
    current_plan_revision: int | None
    wait_reason: str | None
    deadline_at: datetime | None
    finished_at: datetime | None
    archived_at: datetime | None
    progress: dict[str, int]
    unresolved_external_count: int
    production_stop: dict[str, int] | None = None
    available_actions: list[str]
    last_verification: VerificationRead | None = None
    retryable_steps: list[CompleteFilmRetryTarget] = Field(default_factory=list)


class PlanRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, protected_namespaces=())
    id: UUID
    master_run_id: UUID
    revision: int
    schema_version: str
    plan_hash: str
    decision_ref: UUID
    created_at: datetime
    plan_data: dict[str, object]
    proposal_id: UUID
    decision_status: str
    complete_film: CompleteFilmPreview | None = None
    film_revision: FilmRevisionDiff | None = None
    delivered_film_base: DeliveredFilmBase | None = None
    source_evidence_redacted: bool = False


def _public_film_step(step: CompleteFilmStepPreview) -> tuple[CompleteFilmStepPreview, bool]:
    if step.receipt is None:
        return step, False
    receipt = public_source_metadata(step.receipt, paths=(("technical_selection",),))
    return step.model_copy(update={"receipt": receipt.values}), receipt.source_evidence_redacted


def _public_film_preview(
    preview: CompleteFilmPreview | None,
) -> tuple[CompleteFilmPreview | None, bool]:
    if preview is None:
        return None, False
    story_step, redacted = _public_film_step(preview.story_step)
    episodes = []
    for episode in preview.episodes:
        redacted |= any(fact.source_revisions for fact in episode.source_facts)
        source_facts = [
            fact.model_copy(update={"source_revisions": {}}) for fact in episode.source_facts
        ]
        steps = []
        for step in episode.steps:
            copied, changed = _public_film_step(step)
            steps.append(copied)
            redacted |= changed
        changes = {}
        for field, prior in (
            ("prior_story", episode.changes.prior_story),
            ("prior_edit", episode.changes.prior_edit),
        ):
            if prior is not None:
                projected = public_source_metadata(prior)
                changes[field] = projected.values
                redacted |= projected.source_evidence_redacted
        episodes.append(episode.model_copy(update={
            "source_facts": source_facts, "steps": steps,
            "changes": episode.changes.model_copy(update=changes),
        }))
    return preview.model_copy(update={"episodes": episodes, "story_step": story_step}), redacted


async def _plan_read(
    plan: DirectorMasterRunPlan, session: SessionDep, service: MasterRunService,
) -> PlanRead:
    item = await session.get(DirectorProposalItem, plan.decision_ref)
    assert item is not None
    data = public_film_plan_data(plan.plan_data)
    preview, preview_redacted = _public_film_preview(await service.complete_film_preview(plan))
    original = delivered_film_input(plan.plan_data)
    return PlanRead.model_validate(
        {
            **{
                key: getattr(plan, key)
                for key in PlanRead.model_fields
                if key not in {
                    "proposal_id", "decision_status", "complete_film", "film_revision",
                    "plan_data", "source_evidence_redacted", "delivered_film_base",
                }
            },
            "proposal_id": item.proposal_id,
            "decision_status": item.status,
            "plan_data": data.values,
            "complete_film": preview,
            "film_revision": plan.plan_data.get("film_revision"),
            "delivered_film_base": original.base if original is not None else None,
            "source_evidence_redacted": data.source_evidence_redacted or preview_redacted,
        }
    )


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    reason: str = Field(default="", max_length=1000)


class CompleteFilmPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_run_revision: int = Field(strict=True, ge=1)
    film: CompleteFilmPlanInput
    base: FilmRevisionBase | None = None


class CompleteFilmRetryRequest(CompleteFilmRetryTarget):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)


class ControlReceipt(BaseModel):
    master_run_id: UUID
    operation: str
    expected_revision: int
    result_revision: int
    status: str
    desired_state: str
    control_epoch: int
    unresolved_external_count: int | None
    production_stop: dict[str, int] | None = None
    reason: str | None = None


async def _service(project_id: UUID, user: CurrentUser, session: SessionDep) -> MasterRunService:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return MasterRunService(
        session, actor=user, project=project, run_production=ProductionRunFacts(session),
        film_production=FilmProduction(session),
    )


Service = Annotated[MasterRunService, Depends(_service)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


async def _run_read(service: MasterRunService, run: DirectorMasterRun) -> RunRead:
    plan = await service.current_plan(run)
    film = await service.complete_film_preview(plan) if plan else None
    actions = {
        "planning": ["pause", "cancel"],
        "waiting": ["pause", "cancel"],
        "running": ["pause", "cancel"],
        "paused": ["resume", "cancel"],
    }.get(run.status, [])
    if is_retired_film_plan(plan) and "resume" in actions:
        actions.remove("resume")
    if run.status in {"waiting", "running", "paused"} and film is not None:
        actions.append("replan")
    retryable_steps = []
    if film and run.desired_state == "run" and run.status in {"waiting", "running"}:
        steps = [film.story_step, *(item for episode in film.episodes for item in episode.steps)]
        retryable_steps = [
            CompleteFilmRetryTarget(instance_id=step.instance_id, step_key=step.key)
            for step in steps
            if step.retryable and step.instance_id is not None
        ]
        if retryable_steps:
            actions.append("retry")
    return RunRead.model_validate(
        {
            **{
                key: getattr(run, key)
                for key in (
                    "id",
                    "project_id",
                    "source_thread_id",
                    "origin_turn_id",
                    "goal",
                    "desired_state",
                    "revision",
                    "control_epoch",
                    "current_plan_id",
                    "deadline_at",
                    "finished_at",
                    "archived_at",
                )
            },
            **await service.summary(run, plan=plan, film_preview=film),
            "current_plan_revision": plan.revision if plan else None,
            "available_actions": actions,
            "last_verification": await service.last_verification(run),
            "retryable_steps": retryable_steps,
        }
    )


class RunPage(BaseModel):
    items: list[RunRead]
    next_offset: int | None


@router.get("", response_model=RunPage)
async def list_goals(
    service: Service,
    status: str | None = None,
    include_archived: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> RunPage:
    rows = await service.list_runs(
        status=status, include_archived=include_archived, limit=limit, offset=offset
    )
    more = len(rows) == limit and bool(
        await service.list_runs(
            status=status,
            include_archived=include_archived,
            limit=1,
            offset=offset + limit,
        )
    )
    return RunPage(
        items=[await _run_read(service, row) for row in rows],
        next_offset=offset + limit if more else None,
    )


@router.get("/{run_id}", response_model=RunRead)
async def read_goal(run_id: UUID, service: Service) -> RunRead:
    return await _run_read(service, await service.get(run_id))


@router.get("/{run_id}/plans", response_model=list[PlanRead])
async def list_plans(
    run_id: UUID, service: Service, session: SessionDep, limit: Limit = 50, offset: Offset = 0
) -> list[PlanRead]:
    return [
        await _plan_read(p, session, service)
        for p in await service.list_plans(
            run_id,
            limit=limit,
            offset=offset,
        )
    ]


@router.get("/{run_id}/plans/{plan_id}", response_model=PlanRead)
async def read_plan(run_id: UUID, plan_id: UUID, service: Service, session: SessionDep) -> PlanRead:
    return await _plan_read(await service.get_plan(run_id, plan_id), session, service)


@router.post("/{run_id}/plans/complete-film", response_model=PlanRead, status_code=201)
async def propose_complete_film_plan(
    run_id: UUID, body: CompleteFilmPlanRequest, service: Service, session: SessionDep, _: CsrfDep,
) -> PlanRead:
    plan = await service.propose_complete_film_for_run(
        run_id=run_id, expected_run_revision=body.expected_run_revision, film=body.film,
        base=body.base,
    )
    result = await _plan_read(plan, session, service)
    await session.commit()
    return result


@router.post("/{run_id}/retry-step", response_model=RunRead)
async def retry_complete_film_step(
    run_id: UUID, body: CompleteFilmRetryRequest, service: Service, session: SessionDep, _: CsrfDep,
) -> RunRead:
    run = await service.retry_complete_film_step(
        run_id=run_id, expected_revision=body.expected_revision,
        instance_id=body.instance_id, step_key=body.step_key,
    )
    result = await _run_read(service, run)
    await session.commit()
    return result


async def _control(
    operation: Literal["pause", "resume", "cancel"],
    run_id: UUID,
    body: ControlRequest,
    service: MasterRunService,
    session: SessionDep,
) -> ControlReceipt:
    result = await service.control(
        run_id=run_id,
        operation=operation,
        expected_revision=body.expected_revision,
        reason=body.reason,
    )
    receipt = ControlReceipt.model_validate(result)
    await session.commit()
    return receipt


@router.post("/{run_id}/pause")
async def pause(
    run_id: UUID, body: ControlRequest, service: Service, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("pause", run_id, body, service, session)


@router.post("/{run_id}/resume")
async def resume(
    run_id: UUID, body: ControlRequest, service: Service, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("resume", run_id, body, service, session)


@router.post("/{run_id}/cancel")
async def cancel(
    run_id: UUID, body: ControlRequest, service: Service, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("cancel", run_id, body, service, session)


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    archived: bool = Field(strict=True)


@router.patch("/{run_id}")
async def archive(
    run_id: UUID, body: ArchiveRequest, service: Service, session: SessionDep, _: CsrfDep
) -> RunRead:
    run = await service.archive(
        run_id=run_id, expected_revision=body.expected_revision, archived=body.archived
    )
    result = await _run_read(service, run)
    await session.commit()
    return result
