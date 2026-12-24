"""Proposal-only Director Assistant endpoints.

The retired controlled workflow, budget, trial, batch, repair, and export
commands intentionally have no HTTP compatibility layer. Media execution is
owned by the canonical Scene/Shot Workbench APIs; this router exposes bounded
proposal-only text turns and never mutates Shot design or Formal media.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, ValidationError
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.access.models import Project
from app.access.projects import ProjectService
from app.api.deps import (
    CsrfDep,
    CurrentUser,
    SelectedWorkspace,
    SessionDep,
    SettingsDep,
    require_selected_workspace,
)
from app.api.public_metadata import public_source_metadata
from app.config import get_settings
from app.contracts.agent import DirectorQuestion
from app.contracts.director_runtime import ResumeSignal, RuntimeScope, StopRequest
from app.contracts.production_commands import ExecutionBody
from app.director.agent_contracts import (
    AgentAcceptance,
    AgentRequest,
    AgentRequestState,
    AgentSkillProductReceipt,
    AgentThreadCreate,
    AgentTurnResult,
    AgentUIContext,
)
from app.director.agent_memory import DirectorMemoryRead
from app.director.agent_proposals import KeptShotPromptRead
from app.director.agent_service import DirectorAgentService
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.interjections import DirectorInterjectionBody, DirectorInterjectionRead
from app.director.invocations import InvocationService
from app.director.library_citations import LibraryCitation, visible_citations
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import PLAN_COMMAND
from app.director.personal_skill import DirectorPersonalSkillRead, DirectorPersonalSkillSave
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, PartialApplyResult, ProposalService
from app.director.research_discussion import (
    KnowledgeDiscussionRef,
    ResearchDiscussionRef,
    ResearchExcerptPreviewInput,
    preview_research_excerpts,
)
from app.director.research_excerpts import ResearchExcerptPreview
from app.director.runtime.capabilities import (
    DirectorCapabilitiesRead,
    build_director_capabilities,
    require_director_runtime_available,
)
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.delegation import DirectorRuntimeDelegationService
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.runtime.routing import DirectorEngineRouter
from app.director.runtime.start import DirectorRuntimeStartService
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.story_cast_setup import STORY_CAST_EVENT, STORY_CAST_FIELD, StoryCastReceipt
from app.director.stream_emitter import TurnStreamScope, notify_turn_changed
from app.director.stream_read import TurnStreamSnapshot, read_turn_stream_snapshot
from app.director.suggestion import (
    ShotDirectorSuggestion,
    ShotDirectorSuggestionRequest,
    ShotDirectorSuggestionService,
)
from app.director.text_transport import resolve_agent_text_model
from app.director.turn_advisory import TurnAdvisory
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.events.models import EventLog
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.production.model_tools import DirectorModelTools
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from app.shared.vision import SourceMediaInput

router = APIRouter(tags=["director"], dependencies=[Depends(require_selected_workspace)])


@router.post(
    "/projects/{project_id}/director/research-excerpt-preview",
    response_model=ResearchExcerptPreview,
)
async def preview_director_research_excerpts(
    project_id: UUID,
    body: ResearchExcerptPreviewInput,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ResearchExcerptPreview:
    """No writes or calls; resolve the exact passages and delivery destination before consent."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    model = await resolve_agent_text_model(session, project=project)
    return await preview_research_excerpts(
        session, project=project, actor_id=user.id, request=body, resolution=model.resolution,
    )


class DirectorTurnRead(BaseModel):
    """Secret-free durable Director coordination state."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    workspace_id: UUID
    actor_id: UUID
    thread_id: UUID | None
    turn_kind: Literal["agent", "workflow"]
    origin_agent_turn_id: UUID | None
    scope_type: str
    scope_entity_id: UUID
    request_key: str
    context_hash: str
    input_versions: dict[str, object]
    intent_snapshot: dict[str, object]
    model_resolution: dict[str, object]
    transport_record_id: str | None
    transport_status: str
    engine_version: str | None
    state_schema_version: str | None
    runtime_execution_id: UUID | None
    runtime_revision: int | None
    request_summary: dict[str, object]
    response_summary: dict[str, object]
    source_evidence_redacted: bool = False
    token_usage: dict[str, object]
    reported_cost: str | None
    cost_status: str
    currency: str
    schema_repair_count: int
    output_hash: str | None
    output_snapshot: dict[str, object]
    status: str
    wait_reason: str | None
    revision: int
    proposal_id: UUID | None
    dispatched_command_key: str | None
    node_run_ids: list[object]
    step_count: int
    deadline: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, turn: DirectorTurn) -> DirectorTurnRead:
        intent_metadata = public_source_metadata(turn.intent_snapshot, paths=(("scope",),))
        model_metadata = public_source_metadata(turn.model_resolution)
        request = public_source_metadata(turn.request_summary)
        response = public_source_metadata({
            key: value for key, value in turn.response_summary.items()
            if key not in {"read_continuation", "automatic_resume_checkpoint"}
        })
        output = public_source_metadata({
            key: value for key, value in turn.output_snapshot.items() if key != "proposal_citations"
        })
        intent, resolution = intent_metadata.values, model_metadata.values
        redacted = any(item.source_evidence_redacted for item in (
            intent_metadata, model_metadata, request, response, output,
        ))
        if turn.turn_kind == "agent":
            redacted |= any(key in intent for key in ("vision", "research"))
            raw_skills = intent.get("skills")
            skills = raw_skills if isinstance(raw_skills, dict) else {}
            raw_tools = intent.get("tools")
            tools = raw_tools if isinstance(raw_tools, list) else []
            intent = {
                "scope": intent.get("scope"),
                "skills": {key: skills.get(key) for key in (
                    "profile_version", "selected_skill_ids", "requested_skill_ids", "context_hash",
                )},
                "tools": [{key: spec.get(key) for key in ("name", "version", "schema_hash")}
                          for spec in tools if isinstance(spec, dict)],
            }
            resolution = {key: value for key, value in resolution.items()
                          if key != "native_options"}
        return cls(
            id=turn.id,
            project_id=turn.project_id,
            workspace_id=turn.workspace_id,
            actor_id=turn.actor_id,
            thread_id=turn.thread_id,
            turn_kind=cast(Literal["agent", "workflow"], turn.turn_kind),
            origin_agent_turn_id=turn.origin_agent_turn_id,
            scope_type=turn.scope_type,
            scope_entity_id=turn.scope_entity_id,
            request_key=turn.request_key,
            context_hash=turn.context_hash,
            input_versions=dict(turn.input_versions or {}),
            intent_snapshot=intent,
            model_resolution=resolution,
            transport_record_id=turn.transport_record_id,
            transport_status=turn.transport_status,
            engine_version=turn.engine_version,
            state_schema_version=turn.state_schema_version,
            runtime_execution_id=turn.runtime_execution_id,
            runtime_revision=turn.runtime_revision,
            request_summary=request.values,
            response_summary=response.values,
            source_evidence_redacted=redacted,
            token_usage=dict(turn.token_usage or {}),
            reported_cost=(str(turn.provider_cost) if turn.provider_cost is not None else None),
            cost_status=turn.cost_status,
            currency=turn.currency,
            schema_repair_count=turn.schema_repair_count,
            output_hash=turn.output_hash,
            output_snapshot=output.values,
            status=turn.status,
            wait_reason=turn.wait_reason,
            revision=turn.revision,
            proposal_id=turn.proposal_id,
            dispatched_command_key=turn.dispatched_command_key,
            node_run_ids=list(turn.node_run_ids or []),
            step_count=turn.step_count,
            deadline=turn.deadline,
            last_error=turn.last_error,
            created_at=turn.created_at,
            updated_at=turn.updated_at,
        )


class DirectorRuntimeStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    authorization_ref: UUID | None = None
    request_key: str = Field(min_length=1, max_length=200)
    max_steps: int = Field(default=6, ge=1, le=8)


class DirectorRuntimeResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal_id: UUID
    reference_id: UUID
    expected_runtime_revision: int = Field(ge=1)


class DirectorRuntimeDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal_id: UUID
    expected_revision: int = Field(ge=1)
    expected_runtime_revision: int = Field(ge=1)
    decision: Literal["accept", "reject", "discard_draft"]
    accepted_operation_indices: list[StrictInt] = Field(default_factory=list, max_length=20)


class DirectorRuntimeStopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    expected_runtime_revision: int | None = Field(default=None, ge=1)
    expected_turn_revision: int = Field(ge=1)


class DirectorRuntimeDelegationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: UUID
    execution: ExecutionBody
    authorization_expires_at: datetime
    max_steps: int = Field(default=6, ge=3, le=8)


class DirectorAgentThreadRef(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    scope_type: Literal["project", "scene", "shot"]
    scope_entity_id: UUID


class DirectorAgentMessageRead(BaseModel):
    research_ref: ResearchDiscussionRef | None = None
    knowledge_ref: KnowledgeDiscussionRef | None = None
    context: AgentUIContext | None = None
    media_parts: list[SourceMediaInput] = Field(default_factory=list)
    frame_review: bool | None = None
    citations: list[LibraryCitation] = Field(default_factory=list)
    advisory: TurnAdvisory | None = None
    interjection_status: Literal["pending", "consumed", "unused"] | None = None
    question: DirectorQuestion | None = None
    model_config = ConfigDict(extra="forbid")

    id: UUID
    turn_id: UUID | None
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime


class DirectorAgentThreadRead(DirectorAgentThreadRef):
    messages: list[DirectorAgentMessageRead]
    pending_proposal_ids: list[UUID] = Field(default_factory=list)
    memory: DirectorMemoryRead | None = None
    personal_creative_skill: DirectorPersonalSkillRead | None = None
    offset: int
    limit: int
    total: int
    has_more: bool
    has_previous: bool


class DirectorAgentStopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    request_key: str = Field(min_length=1, max_length=160, pattern=r"\S")


class DirectorAgentRetryBody(DirectorAgentStopBody):
    confirm_unknown_submission: bool = False


class DirectorAgentProposalItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    command: str
    payload: dict[str, object]
    expected_target_version: int | None
    status: str
    rationale: str
    benefit: str
    cost: str
    risk: str
    impact: str


class DirectorAgentProposalRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    project_id: UUID
    thread_id: UUID
    scope_type: str
    scope_entity_id: UUID
    status: str
    items: list[DirectorAgentProposalItemRead]
    citations: list[LibraryCitation] = Field(default_factory=list)
    kept_shots: list[KeptShotPromptRead] = Field(default_factory=list)


_KEPT_SHOTS = TypeAdapter(list[KeptShotPromptRead])


async def _director_proposal(
    session: SessionDep,
    *,
    project_id: UUID,
    proposal_id: UUID,
) -> DirectorProposal:
    from_agent = (
        select(DirectorTurn.id)
        .where(
            DirectorTurn.proposal_id == DirectorProposal.id,
            DirectorTurn.project_id == project_id,
            DirectorTurn.thread_id == DirectorProposal.thread_id,
            DirectorTurn.turn_kind == "agent",
        )
        .exists()
    )
    from_plan = (
        select(DirectorMasterRunPlan.id)
        .join(DirectorProposalItem, DirectorProposalItem.id == DirectorMasterRunPlan.decision_ref)
        .join(DirectorMasterRun, DirectorMasterRun.id == DirectorMasterRunPlan.master_run_id)
        .where(
            DirectorMasterRunPlan.project_id == project_id,
            # Any plan-backed proposal of this thread/actor may reach Apply:
            # revised plans (created outside a turn), historical plans whose
            # pre-N13 turn never pointed back, and current plans whose turn
            # does. Which of these may proceed is decided by the service,
            # which refuses retired plans by name instead of a lookup miss.
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.source_thread_id == DirectorProposal.thread_id,
            DirectorMasterRun.actor_id == DirectorProposal.created_by,
            DirectorProposalItem.project_id == project_id,
            DirectorProposalItem.proposal_id == DirectorProposal.id,
            DirectorProposalItem.command == PLAN_COMMAND,
        )
        .exists()
    )
    from_story_flow = (
        select(DirectorBusinessFlowStepAttempt.id)
        .join(
            DirectorMasterRun,
            DirectorMasterRun.id == DirectorBusinessFlowStepAttempt.supervisor_run_id,
        )
        .where(
            DirectorBusinessFlowStepAttempt.project_id == project_id,
            DirectorBusinessFlowStepAttempt.action_key == "create_story_proposal",
            DirectorBusinessFlowStepAttempt.status == "succeeded",
            func.replace(
                DirectorBusinessFlowStepAttempt.receipt_ref["proposal_id"].as_string(),
                "-",
                "",
            )
            == func.replace(sql_cast(DirectorProposal.id, String), "-", ""),
            DirectorMasterRun.project_id == project_id,
            DirectorMasterRun.source_thread_id == DirectorProposal.thread_id,
            DirectorMasterRun.actor_id == DirectorProposal.created_by,
        )
        .exists()
    )
    proposal = await session.scalar(
        select(DirectorProposal).where(
            DirectorProposal.id == proposal_id,
            DirectorProposal.project_id == project_id,
            or_(from_agent, from_plan, from_story_flow),
        )
    )
    if proposal is None:
        raise NotFoundError("Director proposal not found")
    return proposal


@router.get(
    "/projects/{project_id}/director/proposals/{proposal_id}",
    response_model=DirectorAgentProposalRead,
)
async def read_director_agent_proposal(
    project_id: UUID, proposal_id: UUID, user: CurrentUser, session: SessionDep,
) -> DirectorAgentProposalRead:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = await _director_proposal(session, project_id=project_id, proposal_id=proposal_id)
    items = list(await session.scalars(select(DirectorProposalItem).where(
        DirectorProposalItem.proposal_id == proposal.id,
        DirectorProposalItem.project_id == project_id,
    ).order_by(DirectorProposalItem.created_at, DirectorProposalItem.id)))
    origin = (await session.execute(select(
        DirectorTurn.output_snapshot["proposal_citations"],
        DirectorTurn.output_snapshot["kept_shots"],
    ).where(
        DirectorTurn.project_id == project.id,
        DirectorTurn.thread_id == proposal.thread_id,
        DirectorTurn.proposal_id == proposal.id,
    ).order_by(DirectorTurn.created_at.desc()).limit(1))).one_or_none()
    citations = await visible_citations(
        session, actor_id=user.id, workspace_id=project.workspace_id, project_id=project.id,
        stored=origin[0] if origin is not None else None,
    )
    try:
        kept_shots = _KEPT_SHOTS.validate_python(origin[1] or []) if origin is not None else []
    except ValidationError:
        kept_shots = []  # An unverifiable review note is not a confirmed unchanged shot.
    rows = [DirectorAgentProposalItemRead.model_validate(item) for item in items]
    cast_document = next(
        (item for item in rows if STORY_CAST_FIELD in item.payload and item.status == "accepted"),
        None,
    )
    if cast_document is not None and proposal.status == "applied":
        receipts = list(await session.scalars(select(EventLog).where(
            EventLog.project_id == project.id, EventLog.actor_id == user.id,
            EventLog.aggregate_type == "proposal", EventLog.aggregate_id == proposal.id,
            EventLog.event_type == STORY_CAST_EVENT, EventLog.schema_version == 1,
        ).limit(2)))
        if len(receipts) == 1:
            receipt = StoryCastReceipt.model_validate(receipts[0].payload)
            rows = [
                item.model_copy(update={"payload": {
                    **item.payload, "story_cast_receipt": receipt.model_dump(mode="json"),
                }}) if item.id == cast_document.id else item
                for item in rows
            ]
    return DirectorAgentProposalRead(
        id=proposal.id, project_id=project_id, thread_id=proposal.thread_id,
        scope_type=proposal.scope_type, scope_entity_id=proposal.scope_entity_id,
        status=proposal.status,
        items=rows,
        citations=[LibraryCitation.model_validate(item) for item in citations],
        kept_shots=kept_shots,
    )


@router.post(
    "/projects/{project_id}/director/proposals/{proposal_id}/apply",
    response_model=PartialApplyResult,
)
async def apply_director_agent_proposal(
    project_id: UUID, proposal_id: UUID, body: PartialApplyInput,
    user: CurrentUser, session: SessionDep, _csrf: CsrfDep,
) -> PartialApplyResult:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    proposal = await _director_proposal(session, project_id=project_id, proposal_id=proposal_id)
    service = ProposalService(
        session, actor=user, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    )
    result = await service.partial_apply(
        project=project, proposal_id=proposal.id, apply_input=body,
    )
    await session.commit()
    return result


async def _agent_service(
    project_id: UUID, user: CurrentUser, session: SessionDep,
) -> DirectorAgentService:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    factory = async_sessionmaker(bind=session.bind, expire_on_commit=False)
    service = DirectorAgentService(
        factory,
        actor_id=user.id, workspace_id=project.workspace_id, project_id=project.id,
        model_tools=DirectorModelTools(factory),
        film_production_factory=FilmProduction,
        run_production_factory=ProductionRunFacts,
    )
    # The Agent uses short, scoped transactions from its own factory. Release
    # the inbound auth/project read transaction before any model network call.
    await session.commit()
    return service


@router.get(
    "/projects/{project_id}/director/threads",
    response_model=DirectorAgentThreadRef | None,
)
async def find_director_thread(
    project_id: UUID,
    scope_type: Literal["project", "scene", "shot"],
    scope_entity_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> DirectorAgentThreadRef | None:
    service = await _agent_service(project_id, user, session)
    thread = await service.find_thread(
        AgentThreadCreate(scope_type=scope_type, scope_entity_id=scope_entity_id)
    )
    return DirectorAgentThreadRef.model_validate(thread) if thread else None


@router.post(
    "/projects/{project_id}/director/threads",
    response_model=DirectorAgentThreadRef,
    status_code=status.HTTP_201_CREATED,
)
async def open_director_thread(
    project_id: UUID,
    body: AgentThreadCreate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorAgentThreadRef:
    service = await _agent_service(project_id, user, session)
    return DirectorAgentThreadRef.model_validate(await service.open_thread(body))


@router.get(
    "/projects/{project_id}/director/threads/{thread_id}",
    response_model=DirectorAgentThreadRead,
)
async def read_director_thread(
    project_id: UUID,
    thread_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int | None = Query(default=None, ge=0),
) -> DirectorAgentThreadRead:
    service = await _agent_service(project_id, user, session)
    return DirectorAgentThreadRead.model_validate(
        await service.read_thread(thread_id, limit=limit, offset=offset)
    )


@router.post(
    "/projects/{project_id}/director/threads/{thread_id}/memory/{item_id}/promote",
    response_model=DirectorMemoryRead,
)
async def promote_director_thread_memory(
    project_id: UUID,
    thread_id: UUID,
    item_id: str,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorMemoryRead:
    service = await _agent_service(project_id, user, session)
    return await service.promote_thread_memory(thread_id, item_id)


@router.delete(
    "/projects/{project_id}/director/threads/{thread_id}/memory/{item_id}/promote",
    response_model=DirectorMemoryRead,
)
async def withdraw_director_thread_memory_promotion(
    project_id: UUID,
    thread_id: UUID,
    item_id: str,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorMemoryRead:
    service = await _agent_service(project_id, user, session)
    return await service.withdraw_thread_memory_promotion(thread_id, item_id)


@router.put(
    "/projects/{project_id}/director/personal-creative-skill",
    response_model=DirectorPersonalSkillRead,
)
async def save_director_personal_creative_skill(
    project_id: UUID, body: DirectorPersonalSkillSave, user: CurrentUser,
    session: SessionDep, _csrf: CsrfDep,
) -> DirectorPersonalSkillRead:
    service = await _agent_service(project_id, user, session)
    return await service.update_personal_creative_skill(
        expected_version=body.expected_version, source=body,
    )


@router.delete(
    "/projects/{project_id}/director/personal-creative-skill",
    response_model=DirectorPersonalSkillRead,
)
async def remove_director_personal_creative_skill(
    project_id: UUID, user: CurrentUser, session: SessionDep, _csrf: CsrfDep,
    expected_version: int = Query(ge=0),
) -> DirectorPersonalSkillRead:
    service = await _agent_service(project_id, user, session)
    return await service.update_personal_creative_skill(expected_version=expected_version)


@router.get(
    "/projects/{project_id}/director/threads/{thread_id}/requests",
    response_model=AgentRequestState,
)
async def read_director_agent_request(
    project_id: UUID, thread_id: UUID, user: CurrentUser, session: SessionDep,
    request_key: str = Query(min_length=1, max_length=160),
) -> AgentRequestState:
    service = await _agent_service(project_id, user, session)
    return await service.read_request(thread_id, request_key)


@router.post(
    "/projects/{project_id}/director/threads/{thread_id}/messages",
    response_model=AgentAcceptance,
    status_code=status.HTTP_202_ACCEPTED,
)
async def accept_director_agent_turn(
    project_id: UUID,
    thread_id: UUID,
    body: AgentRequest,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> AgentAcceptance:
    """Durably accept one Agent request; execution belongs to the Director worker.

    A repeat of the same normalized request returns the original acceptance with
    HTTP 200. This handler never opens a checkpoint, calls a model, or leaves an
    in-memory background task: an HTTP disconnect cannot cancel accepted work.
    """
    service = await _agent_service(project_id, user, session)
    replay = await service.replay(thread_id, body)
    if replay is not None:
        response.status_code = status.HTTP_200_OK
        return replay
    settings = get_settings()
    try:
        require_director_runtime_available(settings)
    except AppError as exc:
        exc.details = {**exc.details, "request_accepted": False}
        raise
    acceptance, created = await service.accept(thread_id, body)
    if created:
        await notify_turn_changed(
            TurnStreamScope(service.workspace_id, project_id, user.id, acceptance.turn_id),
            get_settings(),
        )
    return acceptance


@router.post(
    "/projects/{project_id}/director/agent/turns/{turn_id}/interjections",
    response_model=DirectorInterjectionRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def enqueue_director_interjection(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorInterjectionBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorInterjectionRead:
    service = await _agent_service(project_id, user, session)
    result = await service.interject(turn_id, body)
    await notify_turn_changed(
        TurnStreamScope(service.workspace_id, project_id, user.id, turn_id), get_settings(),
    )
    return result


@router.post(
    "/projects/{project_id}/director/agent/turns/{turn_id}/stop",
    response_model=AgentTurnResult,
)
async def stop_director_agent_turn(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorAgentStopBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AgentTurnResult:
    service = await _agent_service(project_id, user, session)
    result = await service.stop(
        turn_id, expected_revision=body.expected_revision, request_key=body.request_key,
    )
    await notify_turn_changed(
        TurnStreamScope(service.workspace_id, project_id, user.id, turn_id), get_settings(),
    )
    return result


@router.post(
    "/projects/{project_id}/director/agent/turns/{turn_id}/retry",
    response_model=AgentAcceptance,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_director_agent_turn(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorAgentRetryBody,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> AgentAcceptance:
    """Accept a distinct request from the recorded intent and observed turn revision."""
    require_director_runtime_available(get_settings())
    service = await _agent_service(project_id, user, session)
    acceptance, created = await service.retry_failed(
        turn_id, expected_revision=body.expected_revision, request_key=body.request_key,
        confirm_unknown_submission=body.confirm_unknown_submission,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return acceptance


@router.get(
    "/projects/{project_id}/director/turns/{turn_id}/tools",
    response_model=dict[str, object],
)
async def read_director_agent_tools(
    project_id: UUID,
    turn_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    service = await _agent_service(project_id, user, session)
    return await service.read_tools(turn_id, limit=limit, offset=offset)


@router.get(
    "/projects/{project_id}/director/turns/{turn_id}/skill-product",
    response_model=AgentSkillProductReceipt,
)
async def read_director_skill_product(
    project_id: UUID,
    turn_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    call_id: str = Query(min_length=1, max_length=160),
) -> AgentSkillProductReceipt:
    service = await _agent_service(project_id, user, session)
    return await service.read_skill_product(turn_id, call_id)


@router.post(
    "/projects/{project_id}/director/shots/{shot_id}/suggestion",
    response_model=ShotDirectorSuggestion,
)
async def suggest_shot_design(
    project_id: UUID,
    shot_id: UUID,
    body: ShotDirectorSuggestionRequest,
    user: CurrentUser,
    session: SessionDep,
    _: CsrfDep,
) -> ShotDirectorSuggestion:
    """Return one validated suggestion with durable text-call evidence."""

    if body.shot_id != shot_id:
        raise ValidationAppError(
            "shot id in the request body does not match the route",
            details={"code": "SHOT_SUGGESTION_SCOPE_MISMATCH"},
        )
    return await ShotDirectorSuggestionService(session).suggest(
        project_id=project_id,
        actor=user,
        request=body,
    )


@router.get(
    "/projects/{project_id}/director/turns",
    response_model=list[DirectorTurnRead],
)
async def list_director_turns(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    scope_type: str | None = Query(default=None, max_length=24),
    scope_entity_id: UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[DirectorTurnRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    turns = await DirectorTurnService(session).list(
        project_id=project_id,
        scope_type=scope_type,
        scope_entity_id=scope_entity_id,
        limit=limit,
    )
    return [DirectorTurnRead.from_model(turn) for turn in turns]


@router.get(
    "/projects/{project_id}/director/capabilities",
    response_model=DirectorCapabilitiesRead,
)
async def read_director_capabilities(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> DirectorCapabilitiesRead:
    """Report the effective engine and why a new runtime turn may be blocked.

    A read-only surface: the runtime still re-validates on every write, so a
    disabled button is never the only guard.
    """
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return build_director_capabilities(get_settings())


@router.post(
    "/projects/{project_id}/director/runtime/turns",
    response_model=DirectorTurnRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_director_runtime_turn(
    project_id: UUID,
    body: DirectorRuntimeStartBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorTurnRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    turn, _wakeup = await DirectorRuntimeStartService(
        session, settings=get_settings(),
    ).accept(
        project=project,
        actor=user,
        proposal_id=body.proposal_id,
        authorization_ref=body.authorization_ref,
        request_key=body.request_key,
        max_steps=body.max_steps,
    )
    await session.refresh(turn)
    result = DirectorTurnRead.from_model(turn)
    await session.commit()
    return result


@router.post(
    "/projects/{project_id}/director/runtime/shots/{shot_id}/executions",
    response_model=DirectorTurnRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def delegate_shot_execution_to_director(
    project_id: UUID,
    shot_id: UUID,
    body: DirectorRuntimeDelegationBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorTurnRead:
    """Authorize one frozen plan; the Director stops again at the next gate."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    turn, _wakeup = await DirectorRuntimeDelegationService(
        session, settings=get_settings(),
    ).accept(
        project=project,
        actor=user,
        shot_id=shot_id,
        decision_id=body.decision_id,
        execution=body.execution,
        authorization_expires_at=body.authorization_expires_at,
        max_steps=body.max_steps,
    )
    await session.refresh(turn)
    result = DirectorTurnRead.from_model(turn)
    await session.commit()
    return result


@router.get(
    "/projects/{project_id}/director/turns/{turn_id}",
    response_model=DirectorTurnRead,
)
async def get_director_turn(
    project_id: UUID,
    turn_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> DirectorTurnRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    turn = await DirectorTurnService(session).get(project_id=project_id, turn_id=turn_id)
    if turn.turn_kind == "agent":
        service = await _agent_service(project_id, user, session)
        turn = await service.read_turn(turn_id)
    result = DirectorTurnRead.from_model(turn)
    if turn.turn_kind == "agent":
        context = await InvocationService(session).context_evidence(turn)
        if context is not None:
            result.response_summary["context"] = context
    return result


@router.get(
    "/projects/{project_id}/director/turns/{turn_id}/live",
    response_model=TurnStreamSnapshot,
)
async def get_director_turn_live(
    project_id: UUID,
    turn_id: UUID,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    settings: SettingsDep,
    response: Response,
) -> TurnStreamSnapshot:
    response.headers["Cache-Control"] = "no-store"
    return await read_turn_stream_snapshot(
        session, scope=TurnStreamScope(workspace.id, project_id, user.id, turn_id),
        settings=settings,
    )


class RuntimeResumeRead(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal_id: UUID
    reference_id: UUID
    expected_runtime_revision: int
    attempt_count: int
    created_at: datetime


@router.get(
    "/projects/{project_id}/director/runtime/turns/{turn_id}/resume",
    response_model=RuntimeResumeRead,
)
async def read_director_runtime_resume(
    project_id: UUID,
    turn_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> RuntimeResumeRead:
    """Read the pending resume signal so the user can retry it explicitly."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    turn = await DirectorTurnService(session).get(project_id=project_id, turn_id=turn_id)
    if turn.runtime_execution_id is None:
        raise NotFoundError(
            "no pending resume signal",
            details={"code": "DIRECTOR_RESUME_NOT_PENDING"},
        )
    wakeup = await session.scalar(
        select(DirectorRuntimeWakeup)
        .where(
            DirectorRuntimeWakeup.project_id == project.id,
            DirectorRuntimeWakeup.runtime_execution_id == turn.runtime_execution_id,
            DirectorRuntimeWakeup.kind == "resume",
            DirectorRuntimeWakeup.completed_at.is_(None),
            DirectorRuntimeWakeup.dead_letter_at.is_(None),
        )
        .order_by(DirectorRuntimeWakeup.created_at.desc())
        .limit(1)
    )
    if wakeup is None:
        raise NotFoundError(
            "no pending resume signal",
            details={"code": "DIRECTOR_RESUME_NOT_PENDING"},
        )
    payload = wakeup.payload or {}
    return RuntimeResumeRead(
        signal_id=UUID(str(payload["signal_id"])),
        reference_id=UUID(str(payload["reference_id"])),
        expected_runtime_revision=int(str(payload["expected_revision"])),
        attempt_count=wakeup.attempt_count,
        created_at=wakeup.created_at,
    )

@router.post(
    "/projects/{project_id}/director/runtime/turns/{turn_id}/resume",
    response_model=DirectorTurnRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def resume_director_runtime_turn(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorRuntimeResumeBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorTurnRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    turn = await DirectorTurnService(session).get(
        project_id=project_id, turn_id=turn_id,
    )
    DirectorEngineRouter.engine_for(turn)
    if turn.runtime_execution_id is None or turn.runtime_revision is None:
        raise ConflictError(
            "Director runtime has not reached a resumable checkpoint",
            details={"code": "DIRECTOR_RUNTIME_NOT_RESUMABLE"},
        )
    runtime_execution_id = turn.runtime_execution_id
    if turn.runtime_revision != body.expected_runtime_revision:
        raise ConflictError(
            "Director runtime revision changed",
            details={
                "code": "DIRECTOR_RUNTIME_REVISION_CONFLICT",
                "revision": turn.runtime_revision,
            },
        )
    signal = ResumeSignal(
        scope=RuntimeScope(
            workspace_id=project.workspace_id,
            project_id=project.id,
            actor_id=user.id,
        ),
        turn_id=turn.id,
        signal_id=body.signal_id,
        reason="user_decision",
        reference_id=body.reference_id,
        expected_revision=body.expected_runtime_revision,
    )
    await DirectorRuntimeWakeupService(session).enqueue_resume(
        signal, runtime_execution_id=runtime_execution_id,
    )
    await session.commit()
    return DirectorTurnRead.from_model(turn)


@router.post(
    "/projects/{project_id}/director/runtime/turns/{turn_id}/decision",
    response_model=DirectorTurnRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def decide_director_runtime_turn(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorRuntimeDecisionBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorTurnRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    turns = DirectorTurnService(session)
    turn = await turns.get(project_id=project_id, turn_id=turn_id)
    if turn.actor_id != user.id:
        raise NotFoundError("Director turn not found")
    DirectorEngineRouter.engine_for(turn)
    if turn.proposal_id is not None:
        raise ConflictError(
            "Use the canonical Proposal decision API for this turn",
            details={"code": "DIRECTOR_PROPOSAL_DECISION_REQUIRED"},
        )
    if turn.runtime_execution_id is None or turn.runtime_revision is None:
        raise ConflictError(
            "Director runtime has not reached a decision checkpoint",
            details={"code": "DIRECTOR_RUNTIME_NOT_RESUMABLE"},
        )
    runtime_execution_id = turn.runtime_execution_id
    if turn.runtime_revision != body.expected_runtime_revision:
        raise ConflictError(
            "Director runtime revision changed",
            details={
                "code": "DIRECTOR_RUNTIME_REVISION_CONFLICT",
                "revision": turn.runtime_revision,
            },
        )
    if body.decision == "discard_draft":
        if body.accepted_operation_indices:
            raise ValidationAppError(
                "Discarding a selected draft does not accept operations",
                details={"code": "DIRECTOR_DECISION_INVALID"},
            )
        turn = await turns.discard_selected_shot_suggestion(
            project_id=project.id, turn_id=turn.id, actor_id=user.id,
            expected_revision=body.expected_revision,
        )
        await session.commit()
        return DirectorTurnRead.from_model(turn)
    turn = await turns.record_user_decision(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=body.expected_revision,
        decision=body.decision,
        accepted_operation_indices=body.accepted_operation_indices,
    )
    signal = ResumeSignal(
        scope=RuntimeScope(
            workspace_id=project.workspace_id,
            project_id=project.id,
            actor_id=user.id,
        ),
        turn_id=turn.id,
        signal_id=body.signal_id,
        reason="user_decision",
        reference_id=turn.id,
        expected_revision=body.expected_runtime_revision,
    )
    await DirectorRuntimeWakeupService(session).enqueue_resume(
        signal, runtime_execution_id=runtime_execution_id,
    )
    await session.commit()
    return DirectorTurnRead.from_model(turn)


@router.post(
    "/projects/{project_id}/director/runtime/turns/{turn_id}/stop",
    response_model=DirectorTurnRead,
    status_code=status.HTTP_202_ACCEPTED,
)
async def stop_director_runtime_turn(
    project_id: UUID,
    turn_id: UUID,
    body: DirectorRuntimeStopBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> DirectorTurnRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user,
    )
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    turns = DirectorTurnService(session)
    turn = await session.scalar(select(DirectorTurn).where(
        DirectorTurn.id == turn_id, DirectorTurn.project_id == project_id,
    ).with_for_update().execution_options(populate_existing=True))
    if turn is None:
        raise NotFoundError("Director turn not found")
    DirectorEngineRouter.engine_for(turn)
    if turn.runtime_execution_id is None:
        raise ConflictError(
            "Director runtime is not bound",
            details={"code": "DIRECTOR_RUNTIME_NOT_BOUND"},
        )
    if turn.runtime_revision != body.expected_runtime_revision:
        raise ConflictError(
            "Director runtime revision changed",
            details={
                "code": "DIRECTOR_RUNTIME_REVISION_CONFLICT",
                "revision": turn.runtime_revision,
            },
        )
    request = StopRequest(
        scope=RuntimeScope(
            workspace_id=project.workspace_id,
            project_id=project.id,
            actor_id=user.id,
        ),
        turn_id=turn.id,
        request_id=body.request_id,
        # A newly accepted Turn is stoppable before its first checkpoint.
        # Revision 1 is the graph's initial state if the start wakeup won the race.
        expected_revision=body.expected_runtime_revision or 1,
    )
    await DirectorRuntimeControlService(session).request_stop(
        project_id=project.id,
        runtime_execution_id=turn.runtime_execution_id,
    )
    await DirectorRuntimeWakeupService(session).enqueue_stop(
        request, runtime_execution_id=turn.runtime_execution_id,
    )
    turn = await turns.stop(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=body.expected_turn_revision,
    )
    await session.commit()
    return DirectorTurnRead.from_model(turn)




__all__ = ["router", "suggest_shot_design"]
