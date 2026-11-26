"""Read confirmed goals and record the owner's explicit, revision-bound controls."""

from contextlib import suppress
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.contracts.delivery_verification import (
    AppliedEpisodeReceipt,
    DeliveryPackage,
    ProjectDeliveryGoal,
)
from app.director.business_flows import series_flow
from app.director.complete_film_plan import CompleteFilmPlanInput, CompleteFilmPreview, FilmStepKey
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService, valid_delivery_limits
from app.director.promo_review import PromoCultureReviewRead
from app.director.proposal_models import DirectorProposalItem
from app.director.work_delivery_flows import matches_work_delivery_flow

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
    delivery_check: ProjectDeliveryGoal | None = None
    complete_film: CompleteFilmPreview | None = None


async def _plan_read(
    plan: DirectorMasterRunPlan, session: SessionDep, service: MasterRunService,
) -> PlanRead:
    item = await session.get(DirectorProposalItem, plan.decision_ref)
    assert item is not None
    data = plan.plan_data
    rules = data.get("completion")
    check = None
    if (
        isinstance(rules, list)
        and len(rules) == 1
        and isinstance(rules[0], dict)
        and rules[0].get("rule_id") == "project_delivery_ready_v1"
        and valid_delivery_limits(data.get("limits"))
    ):
        with suppress(ValidationError):
            candidate = ProjectDeliveryGoal.model_validate(rules[0])
            expected_flows = (
                [
                    series_flow(
                        plan.project_id, candidate.planned_episode_count, candidate.output_slot
                    )
                ]
                if candidate.output_slot and candidate.planned_episode_count
                else []
            )
            flows = data.get("flows")
            if flows == expected_flows or (
                isinstance(flows, list) and len(flows) == len(expected_flows) + 1
                and flows[:-1] == expected_flows
                and matches_work_delivery_flow(
                    flows[-1], project_id=plan.project_id, goal=candidate,
                )
            ):
                check = candidate
    return PlanRead.model_validate(
        {
            **{
                key: getattr(plan, key)
                for key in PlanRead.model_fields
                if key not in {"proposal_id", "decision_status", "delivery_check", "complete_film"}
            },
            "proposal_id": item.proposal_id,
            "decision_status": item.status,
            "delivery_check": check,
            "complete_film": await service.complete_film_preview(plan),
        }
    )


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    reason: str = Field(default="", max_length=1000)


class DeliveryReplacementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    current_plan_id: UUID
    goal: str = Field(min_length=1, max_length=16000)
    change_reason: str = Field(default="", max_length=1000)
    scope: Literal["keep", "current_delivery"]


class CompleteFilmPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_run_revision: int = Field(strict=True, ge=1)
    film: CompleteFilmPlanInput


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
    return MasterRunService(session, actor=user, project=project)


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
    if run.status == "paused" and service.replaceable_delivery_scope(plan) is not None:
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
            **await service.summary(run, plan=plan),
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


@router.post("/{run_id}/plans", response_model=PlanRead, status_code=201)
async def propose_replacement_plan(
    run_id: UUID, body: DeliveryReplacementRequest, service: Service, session: SessionDep,
    _: CsrfDep,
) -> PlanRead:
    plan = await service.propose_delivery_replacement(
        run_id=run_id,
        expected_revision=body.expected_revision,
        current_plan_id=body.current_plan_id,
        goal=body.goal,
        change_reason=body.change_reason,
        scope=body.scope,
    )
    result = await _plan_read(plan, session, service)
    await session.commit()
    return result


@router.post("/{run_id}/plans/complete-film", response_model=PlanRead, status_code=201)
async def propose_complete_film_plan(
    run_id: UUID, body: CompleteFilmPlanRequest, service: Service, session: SessionDep, _: CsrfDep,
) -> PlanRead:
    plan = await service.propose_complete_film_for_run(
        run_id=run_id, expected_run_revision=body.expected_run_revision, film=body.film,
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
