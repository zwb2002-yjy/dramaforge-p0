"""Run Director tools and adapt typed film proposals to the production ports."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from time import perf_counter
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import (
    ValidationError,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.config import get_settings
from app.contracts.agent import AgentToolCall
from app.contracts.director_model_tools import ModelToolsPort
from app.contracts.director_shot_batch import SHOT_BATCH_TOOL, ShotBatchProposalInput
from app.contracts.production_facts import (
    DiagnosticScope,
    ExecutionDiagnosticsInput,
    ExecutionDiagnosticsRead,
)
from app.director.agent_audit import AgentToolAudit, result_fingerprint
from app.director.agent_facts import GoalExecutionRead, master_run_basis
from app.director.agent_harness import (
    AgentHalt,
    AgentLimits,
)
from app.director.agent_history import AgentHistory, HistorySearchInput, HistorySearchRead
from app.director.agent_leases import AgentLease
from app.director.agent_memory import include_memory_hits
from app.director.agent_paging import PageFits
from app.director.agent_proposals import ShotPromptProposalInput, ShotPromptReadEvidence
from app.director.agent_sessions import AgentSessions
from app.director.agent_source_basis import MaterialRead
from app.director.agent_sources import (
    AgentSourceBasis,
    formal_story_source_basis,
    merge_source_bases,
    read_source_basis,
    require_formal_story_refs,
)
from app.director.agent_tools import (
    GoalDirectoryEntry,
    GoalFilmPlanInput,
    GoalFilmPlanRead,
    ToolContext,
    ToolError,
    ToolExecutor,
    ToolRegistry,
    ToolResult,
)
from app.director.asset_sources import asset_reads
from app.director.assistant_models import DirectorToolCall
from app.director.complete_film_plan import CompleteFilmPlanInput
from app.director.delivered_film import (
    delivered_film_input,
    delivered_film_stale,
)
from app.director.dialogue_casting import SHOT_SPEAKER_TOOL
from app.director.director_telemetry import observe_director_tool_denial
from app.director.film_materials import require_film_materials_page
from app.director.film_plan_bridge import FilmPlanBridge
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmPlanSectionRead,
    FilmRevisionBase,
    read_film_plan_section,
)
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.journal_parts import JournalEvidenceUnavailable, load_tool_contracts
from app.director.library_citations import select_citations
from app.director.library_tools import (
    KnowledgeSearchInput,
    LibraryRead,
    LibraryRequest,
    SearchWindow,
    read_library,
)
from app.director.master_run_state import state_conflict
from app.director.master_runs import (
    MasterRunService,
    is_unconfirmed_film_planning,
    latest_pending_film_plan,
    pending_film_basis,
)
from app.director.natural_goal import NATURAL_BINDING, is_natural_turn, target_run_id
from app.director.story_cast_setup import STORY_CAST_TOOL
from app.director.text_admission import director_egress_decision
from app.director.tool_input_diagnostics import validation_locations
from app.director.turn_models import DirectorTurn
from app.director.turn_sources import TurnSources
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from app.shared.observability import (
    DIRECTOR_HISTORY_SEARCH_HITS_TOTAL,
    DIRECTOR_HISTORY_SEARCHES_TOTAL,
)
from app.shared.production_source_evidence import SOURCE_ADMISSION_FAILURES
from app.shared.story_provenance import StorySourceReadRef

if TYPE_CHECKING:
    from app.director.context_assembler import ContextAssembler


class ProposalBridge:
    def __init__(
        self,
        sessions: AgentSessions,
        sources: TurnSources,
        context: ContextAssembler,
        film: FilmPlanBridge,
        registry: ToolRegistry,
        model_tools: ModelToolsPort | None,
    ) -> None:
        self._sessions = sessions
        self._sources = sources
        self._context = context
        self._film = film
        self._registry = registry
        self._model_tools = model_tools

    @asynccontextmanager
    async def _tool_transaction(self) -> AsyncIterator[tuple[AsyncSession, AgentToolAudit]]:
        async with self._sessions.transaction() as session:
            audit = AgentToolAudit(session)
            yield session, audit
        if audit.new_denial_risk is not None:
            observe_director_tool_denial(audit.new_denial_risk)

    async def _bind_natural_plan(
        self, session: AsyncSession, *, turn: DirectorTurn, planner: MasterRunService,
        revision_base: FilmRevisionBase | None,
    ) -> None:
        """Called only inside the proposal savepoint, after typed syntax/source checks."""
        if turn.master_run_id is not None or NATURAL_BINDING in turn.response_summary:
            raise ValidationAppError("本轮已有待确认方案，请基于该方案继续对话。")
        run_id = target_run_id(turn)
        run = None
        if revision_base is not None:
            verified = await planner.revision_film_base(turn, revision_base)
            run = await planner._locked(verified.master_run_id)
        elif run_id is not None and not turn.intent_snapshot.get("film_revision_bases"):
            # A preceding story/cast decision or an explicitly selected unfinished
            # goal can now propose its first film plan without spawning another run.
            run = await planner._locked(run_id)
            pending = await latest_pending_film_plan(session, run)
            if (
                not is_unconfirmed_film_planning(run) or pending is not None
                or run.archived_at is not None or run.actor_id != turn.actor_id
                or run.source_thread_id != turn.thread_id or run.workspace_id != turn.workspace_id
                or turn.intent_snapshot.get("master_run_basis") != master_run_basis(run)
                or turn.intent_snapshot.get("pending_film_basis")
                != pending_film_basis(run, pending)
            ):
                raise state_conflict("MASTER_RUN_PLAN_STALE", "目标已变化，请重新读取方案。")
        if run is None:
            message = await self._sessions.user_message(session, turn)
            run = await planner.create_for_origin_turn(turn_id=turn.id, goal=message.content)
        else:
            current = await planner.current_plan(run)
            if current is not None:
                await planner.require_revisable_film_plan(current)
                if run.desired_state != "pause":
                    # Same control receipt/epoch fence used by explicit revise_goal.
                    # If creating the pending proposal fails, the pause also rolls back.
                    await planner.control(
                        operation="pause", run_id=run.id, expected_revision=run.revision,
                        reason=f"Director revision draft from turn {turn.id}.",
                    )
                turn.plan_revision = current.revision
        turn.master_run_id = run.id
        turn.response_summary = {
            **turn.response_summary,
            NATURAL_BINDING: {
                "master_run_basis": master_run_basis(run),
                "pending_film_basis": pending_film_basis(
                    run, await latest_pending_film_plan(session, run),
                ),
            },
        }

    async def _shot_prompt_read_evidence(
        self, session: AsyncSession, *, turn: DirectorTurn, inputs: ShotPromptProposalInput,
    ) -> list[ShotPromptReadEvidence]:
        required_fields = {edit.shot_id: edit.field for edit in inputs.shots}
        # A read emitted alongside the proposal, or omitted by context fitting,
        # cannot have informed the model's decision.
        invocation = await session.scalar(
            select(DirectorInvocation).where(
                DirectorInvocation.project_id == turn.project_id,
                DirectorInvocation.turn_id == turn.id,
                DirectorInvocation.invocation_key == f"agent:model:{turn.step_count}",
                DirectorInvocation.status == "completed",
            )
        )
        if invocation is None:
            return []
        messages = (await InvocationService(session).read_request(invocation)).get("messages")
        sent: dict[str, object] = {}
        for message in messages if isinstance(messages, list) else ():
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            call_id, content = message.get("tool_call_id"), message.get("content")
            if isinstance(call_id, str) and isinstance(content, str):
                try:
                    sent[call_id] = json.loads(content)
                except ValueError:
                    continue
        if not sent:
            return []
        rows = await session.scalars(
            select(DirectorToolCall).where(
                DirectorToolCall.project_id == self._sessions.project_id,
                DirectorToolCall.turn_id == turn.id,
                DirectorToolCall.tool_name.in_(("shot_get", "shots_list")),
                DirectorToolCall.status == "completed",
                DirectorToolCall.call_id.in_(sent),
            ).order_by(DirectorToolCall.step.desc())
        )
        found: dict[UUID, ShotPromptReadEvidence] = {}
        for row in rows:
            result = row.result
            data, observed = result.get("data"), result.get("observed_versions")
            if (
                result.get("ok") is not True or result.get("truncated") is not False
                or not isinstance(data, dict) or not isinstance(observed, dict)
                or result.get("call_id") != row.call_id
                or result.get("result_hash") != result_fingerprint(result)
                or sent.get(row.call_id) != result
            ):
                continue
            raw_items = [data] if row.tool_name == "shot_get" else data.get("items")
            if not isinstance(raw_items, list):
                continue
            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    continue
                raw_id = raw_item.get("id")
                version = raw_item.get("version")
                try:
                    shot_id = UUID(raw_id) if isinstance(raw_id, str) else None
                except ValueError:
                    continue
                if (
                    shot_id is None or shot_id not in required_fields or type(version) is not int
                    or version < 1 or observed.get(f"shot:{shot_id}") != version
                    or not isinstance(raw_item.get(required_fields[shot_id]), str)
                    or shot_id in found
                ):
                    continue
                found[shot_id] = ShotPromptReadEvidence(
                    shot_id=shot_id,
                    version=version,
                    field=required_fields[shot_id],
                    read_call_id=row.call_id,
                )
            if len(found) == len(required_fields):
                break
        return list(found.values())

    async def tool_step(
        self,
        context: ToolContext,
        lease: AgentLease,
        call: AgentToolCall,
        step: int,
    ) -> dict[str, Any]:
        started_at = perf_counter()
        async with self._tool_transaction() as (session, audit):
            turn = await self._context.guard(session, context.turn_id, lease)
            try:
                specs = self._registry.frozen_specs(
                    context, await load_tool_contracts(
                        session, project_id=turn.project_id,
                        grants=turn.intent_snapshot.get("tools"),
                    ),
                )
            except (JournalEvidenceUnavailable, ValueError) as exc:
                raise AgentHalt("tool_contract_changed") from exc
            spec = next((item for item in specs if item.name == call.name), None)
            skill_snapshot = turn.intent_snapshot.get("skills")
            if call.name == "film_materials_list" and spec is not None:
                decision = await director_egress_decision(
                    session, project=await self._sessions.reader(session).project(),
                    resolution=dict(turn.model_resolution),
                )
                if not decision.allowed:
                    raise AgentHalt("context_stale")
                context = context.model_copy(update={
                    "external_materials": decision.processing_location != "local",
                })
            if (
                lease.runtime is not None
                and turn.master_run_id is not None
                and turn.intent_snapshot.get("intent") not in {"revise_goal", "director"}
                and turn.intent_snapshot.get("purpose") != "discussion"
            ):
                from app.director.goal_limits import require_agent_goal_capacity

                existing = await session.scalar(
                    select(DirectorToolCall.id).where(
                        DirectorToolCall.project_id == self._sessions.project_id,
                        DirectorToolCall.turn_id == turn.id,
                        DirectorToolCall.call_id == call.call_id,
                    )
                )
                if existing is None:
                    try:
                        await require_agent_goal_capacity(session, turn, category="tool")
                    except ConflictError as exc:
                        raise AgentHalt("master_run_call_limit") from exc
            try:
                admission = await audit.prepare(
                    project_id=self._sessions.project_id,
                    turn_id=turn.id,
                    call=call,
                    step=step,
                    spec=spec,
                )
            except ConflictError as exc:
                raise AgentHalt("tool_call_identity_conflict") from exc
            call_count = await session.scalar(
                select(func.count(DirectorToolCall.id)).where(
                    DirectorToolCall.project_id == self._sessions.project_id,
                    DirectorToolCall.turn_id == turn.id,
                )
            )
            previous_step = turn.response_summary.get("tool_requests")
            turn.response_summary = {
                **turn.response_summary,
                "tool_requests": max(step, previous_step if type(previous_step) is int else 0),
                "tool_calls": call_count or 0,
            }
            if not admission.should_execute:
                assert admission.result is not None
                receipt = dict(admission.result)
                if receipt.get("ok") is True:
                    try:
                        project = await self._sessions.reader(session).project()
                        await self._sources.check_turn_sources(
                            session, turn=turn, project=project,
                            basis=await self._sources.checked_tool_sources(
                                session, project=project, turn=turn, name=call.name,
                                call_id=call.call_id, receipt=receipt,
                            ),
                        )
                    except AppError as exc:
                        raise AgentHalt("context_stale") from exc
                return receipt
            if spec is None:
                unavailable = ToolResult(
                    call_id=call.call_id, ok=False,
                    error=ToolError(
                        code="ToolNotFound", message="Tool is not available in this scope.",
                        recoverable=True, retry_class="correct_input",
                    ),
                )
                return dict(await audit.complete(
                    project_id=self._sessions.project_id, turn_id=turn.id, call_id=call.call_id,
                    result=unavailable.model_dump(mode="json"),
                    admitted_reads=tuple(item.name for item in specs if item.risk == "READ"),
                    latency_ms=int((perf_counter() - started_at) * 1000),
                ))
            if spec is not None and call.name in {
                "shot_prompt_propose", "project_delivery_plan_propose", SHOT_BATCH_TOOL,
                SHOT_SPEAKER_TOOL,
                STORY_CAST_TOOL,
            }:
                from app.director.agent_proposals import (
                    AgentProposalRead,
                    DeliveryPlanProposalInput,
                    DeliveryPlanProposalRead,
                    ShotPromptProposalRead,
                    StoryCastProposalRead,
                    create_agent_shot_proposal,
                    create_agent_speaker_proposal,
                    create_agent_story_cast_proposal,
                )

                natural = is_natural_turn(turn)
                try:
                    proposal: (
                        AgentProposalRead | ShotPromptProposalRead
                        | DeliveryPlanProposalRead | StoryCastProposalRead
                    )
                    sources = read_source_basis(turn.response_summary.get("source_basis"))
                    project = await self._sessions.reader(session).project()
                    if call.name != "shot_prompt_propose":
                        await self._sources.check_turn_sources(
                            session, turn=turn, project=project, basis=sources,
                        )
                    if call.name == "project_delivery_plan_propose":
                        plan_input = DeliveryPlanProposalInput.model_validate(call.arguments)
                        await self._sources.check_timing_before_proposal(
                            session, project=project, turn=turn,
                        )
                        planner = await self._film.planner(session, project)
                        async with session.begin_nested():
                            if natural:
                                await self._bind_natural_plan(
                                    session, turn=turn, planner=planner,
                                    revision_base=(
                                        plan_input.revision.base
                                        if plan_input.revision is not None else None
                                    ),
                                )
                            if turn.master_run_id is None:
                                raise ValidationAppError("当前轮次没有已绑定的成片目标")
                            run = await planner.get(turn.master_run_id)
                            current = await planner.current_plan(run)
                            base = (
                                await planner.revision_film_base(turn, plan_input.revision.base)
                                if plan_input.revision is not None else None
                            )
                            inherited = {
                                plan.id: plan for plan in (current, base) if plan is not None
                            }
                            for prior in inherited.values():
                                sources = merge_source_bases(
                                    sources,
                                    await self._film.plan_sources(
                                        session, turn=turn, project=project, plan=prior,
                                    ),
                                )
                            inherit_cap = (
                                base is not None
                                and "max_provider_calls" not in plan_input.model_fields_set
                            )
                            max_calls = None if inherit_cap else plan_input.max_provider_calls
                            film = plan_input.complete_film
                            if plan_input.saved_film is not None:
                                from app.director.saved_film_plan import compile_saved_film

                                owner = await session.get(User, self._sessions.actor_id)
                                if owner is None:
                                    raise NotFoundError("Director goal owner not found")
                                film = await compile_saved_film(
                                    session, project=project, actor=owner,
                                    run=run, turn=turn, selection=plan_input.saved_film,
                                    max_provider_calls=plan_input.max_provider_calls,
                                )
                            plan, proposal_id = await planner.propose_complete_film(
                                turn, film=film,
                                revision=plan_input.revision, max_provider_calls=max_calls,
                                source_basis=sources,
                            )
                        proposal = DeliveryPlanProposalRead(
                            proposal_ids=[proposal_id],
                            proposal_item_ids=[plan.decision_ref],
                            master_run_id=plan.master_run_id,
                            plan_id=plan.id,
                            observed_versions=dict(context.expected_versions),
                        )
                    elif call.name == SHOT_BATCH_TOOL:
                        selection = ShotBatchProposalInput.model_validate(call.arguments)
                        if turn.master_run_id is None:
                            raise ValidationAppError("当前轮次没有已绑定的制作目标")
                        planner = await self._film.planner(session, project)
                        async with session.begin_nested():
                            plan, proposal_id = await planner.propose_shot_batch(
                                turn, selection=selection,
                            )
                        proposal = DeliveryPlanProposalRead(
                            proposal_ids=[proposal_id],
                            proposal_item_ids=[plan.decision_ref],
                            master_run_id=plan.master_run_id,
                            plan_id=plan.id,
                            observed_versions=dict(context.expected_versions),
                        )
                    elif call.name == STORY_CAST_TOOL:
                        async with session.begin_nested():
                            if natural:
                                planner = await self._film.planner(session, project)
                                await self._bind_natural_plan(
                                    session, turn=turn, planner=planner, revision_base=None,
                                )
                            proposal = await create_agent_story_cast_proposal(
                                session, turn=turn, context=context, arguments=dict(call.arguments),
                                call_id=call.call_id, sources=sources,
                            )
                    elif call.name == SHOT_SPEAKER_TOOL:
                        async with session.begin_nested():
                            proposal = await create_agent_speaker_proposal(
                                session, turn=turn, context=context, arguments=dict(call.arguments),
                            )
                    else:
                        prompt_input = ShotPromptProposalInput.model_validate(call.arguments)
                        read_evidence = await self._shot_prompt_read_evidence(
                            session, turn=turn, inputs=prompt_input,
                        )
                        async with session.begin_nested():
                            proposal = await create_agent_shot_proposal(
                                session,
                                context=context,
                                arguments=dict(call.arguments),
                                call_id=call.call_id,
                                read_evidence=read_evidence,
                            )
                            await self._sources.check_turn_sources(
                                session, turn=turn, project=project, basis=sources,
                            )
                    result = ToolResult(
                        call_id=call.call_id,
                        ok=True,
                        data=proposal.model_dump(mode="json"),
                        observed_versions=proposal.observed_versions,
                    ).model_dump(mode="json")
                except (ValidationError, ValidationAppError, ConflictError, NotFoundError) as exc:
                    if natural:
                        # SQLAlchemy expires any Turn fields modified by the rolled-back draft.
                        await session.refresh(turn)
                    detail = exc.details.get("code") if isinstance(exc, AppError) else None
                    diagnostics: list[dict[str, object]] = []
                    if detail == "PROPOSAL_TARGET_CHANGED":
                        code = "ProposalTargetChanged"
                    elif isinstance(exc, ConflictError) or detail in (
                        "CONTEXT_STALE", "ContextStale", "SOURCE_USE_CONTEXT_CHANGED",
                    ):
                        # A lost source proof must stop the turn instead of being
                        # passed back to the model as a generic proposal failure.
                        code = "ContextStale"
                    elif isinstance(exc, NotFoundError) or (
                        isinstance(detail, str)
                        and detail in SOURCE_ADMISSION_FAILURES | {"ToolPermissionDenied"}
                    ):
                        code = "ToolPermissionDenied"
                    elif isinstance(exc, ValidationError):
                        code = "PROPOSAL_INPUT_INVALID"
                        diagnostics = validation_locations(exc)
                    elif detail == "SHOT_PROMPT_READ_BASIS_MISSING":
                        code = "ShotPromptReadRequired"
                    elif detail == "SHOT_PROMPT_COVERAGE_REQUIRED":
                        code = "ShotPromptCoverageRequired"
                    elif detail == "FLOW_PRODUCTION_LIMIT":
                        code = "PROPOSAL_INPUT_INVALID"
                        diagnostics.append({"location": ["max_provider_calls"], "reason": "limit"})
                    else:
                        code = "PROPOSAL_PRECONDITION_FAILED"
                    result = {
                        "call_id": call.call_id,
                        "ok": False,
                        "data": None,
                        "error": {
                            "code": code,
                            "details": {"input_issues": diagnostics},
                        },
                    }
                receipt = await audit.complete(
                    project_id=self._sessions.project_id,
                    turn_id=turn.id,
                    call_id=call.call_id,
                    result=result,
                    spec=spec,
                    latency_ms=int((perf_counter() - started_at) * 1000),
                )
                if receipt.get("ok"):
                    self._sources.remember_tool_sources(
                        turn, call_id=call.call_id, receipt=receipt, basis=sources,
                    )
                    data = receipt["data"]
                    assert isinstance(data, dict)
                    ids = data["proposal_ids"]
                    turn.proposal_id = UUID(ids[0])
                    citations = await select_citations(
                        session, actor_id=context.actor_id, workspace_id=context.workspace_id,
                        project_id=context.project_id, refs=sources.library_refs,
                    )
                    turn.output_snapshot = {
                        **turn.output_snapshot, "proposal_ids": ids,
                        "proposal_item_ids": data.get("proposal_item_ids", []),
                        **({"proposal_citations": citations} if citations else {}),
                        **{
                            key: data[key]
                            for key in ("plan_id", "master_run_id", "kept_shots") if key in data
                        },
                    }
                return dict(receipt)
        # Reads can observe current project context during the turn; explicit proposal
        # writes above continue to validate the frozen version of their own target.
        context = context.model_copy(update={"expected_versions": {}})
        lease.check_heartbeat()

        async def recheck() -> None:
            async with self._sessions.transaction() as session:
                await self._context.guard(session, context.turn_id, lease)

        read_sources = AgentSourceBasis()
        story_refs: tuple[StorySourceReadRef, ...] | None = None

        async def read_story(
            session: AsyncSession, scope: ToolContext, project: Project,
            refs: tuple[StorySourceReadRef, ...],
        ) -> None:
            nonlocal story_refs, read_sources
            # The receipt transaction rechecks source and turn state under locks.
            turn = await self._sessions.turn(session, scope.turn_id, lock=False)
            read_sources = await formal_story_source_basis(
                session, project=project, actor_id=self._sessions.actor_id, refs=refs,
            )
            await self._sources.check_turn_sources(
                session, turn=turn, project=project, basis=read_sources,
            )
            story_refs = refs

        async def read_film(
            session: AsyncSession, scope: ToolContext, request: FilmPlanSectionInput,
        ) -> FilmPlanSectionRead:
            nonlocal read_sources
            turn = await self._sessions.turn(session, scope.turn_id)
            project = await self._sessions.reader(session).project()
            planner = await self._film.planner(session, project)
            plan = await planner.revision_film_base(turn, request.base, lock=False)
            read_sources = await self._film.plan_sources(
                session, turn=turn, project=project, plan=plan,
            )
            limit = AgentLimits.from_stored(turn.request_summary["limits"]).context_bytes
            film = CompleteFilmPlanInput.model_validate(plan.plan_data.get("complete_film"))
            first_frames = []
            if request.base.kind == "delivered":
                original = delivered_film_input(turn.intent_snapshot)
                if original is None:
                    raise delivered_film_stale()
                film, _, frames = await planner.delivered_revision_content(original, plan)
                first_frames = [
                    frame.choice for frame in frames
                    if request.episode_number in (None, frame.choice.episode_number)
                ]
            result = read_film_plan_section(
                film, request=request, content_bytes=min(4096, limit // 8),
            )
            return result.model_copy(update={"delivered_first_frames": first_frames})

        async def advise_goal_execution(
            session: AsyncSession, scope: ToolContext, execution: GoalExecutionRead, fits: PageFits,
        ) -> GoalExecutionRead:
            nonlocal read_sources
            turn = await self._sessions.turn(session, scope.turn_id, lock=False)
            if turn.master_run_id != execution.master_run_id:
                return execution
            project = await self._sessions.reader(session).project()
            planner = await self._film.planner(session, project)
            advice = await planner.draft_voice_timing(turn, execution)
            if advice is None or not fits(advice.read):
                return execution
            try:
                # The draft includes the original clip text and identities, just like
                # an explicit frozen plan section read. Keep its existing source fence.
                read_sources = await self._film.plan_sources(
                    session, turn=turn, project=project, plan=advice.plan,
                )
            except AppError:
                return execution
            return advice.read

        async def read_history(
            session: AsyncSession,
            context: ToolContext,
            *,
            max_turn_groups: int,
            offset_groups: int,
            search: HistorySearchInput | None = None,
            collect_sources: bool = True,
        ) -> AgentHistory:
            nonlocal read_sources
            turn = await self._sessions.turn(session, context.turn_id)
            project = await self._sessions.reader(session).project()
            suppressed_messages: frozenset[UUID] = frozenset()
            memory = await self._context.selected_memory(session, turn=turn, project=project)
            if search is not None:
                if memory.history_closed or memory.invalidated_reasons.get("record"):
                    raise ValidationAppError(
                        "Historical recall is unavailable for this conversation",
                        details={"code": "ToolPermissionDenied"},
                    )
                suppressed_messages = memory.suppressed_message_ids
            history = await self._context.model_history(
                session, project=project, thread_id=context.thread_id,
                model_resolution=dict(turn.model_resolution),
                max_turn_groups=max_turn_groups, offset_groups=offset_groups, search=search,
                suppressed_messages=suppressed_messages, memory=memory,
            )
            if search is not None:
                history = await include_memory_hits(
                    session, history=history, memory=memory, search=search,
                )
            if collect_sources:
                read_sources = history.source_basis
                if search is not None:
                    read_sources = merge_source_bases(read_sources, memory.sources)
            return history

        async def read_execution_diagnostics(
            session: AsyncSession, scope: ToolContext, request: ExecutionDiagnosticsInput,
        ) -> ExecutionDiagnosticsRead:
            if self._film.run_production_factory is None:
                raise ValidationAppError(
                    "Execution diagnostics are unavailable",
                    details={"code": "ToolPermissionDenied"},
                )
            return await self._film.run_production_factory(session).diagnostics(
                scope=DiagnosticScope(
                    actor_id=scope.actor_id, workspace_id=scope.workspace_id,
                    project_id=scope.project_id, scope_type=scope.scope_type,
                    scope_entity_id=scope.scope_entity_id,
                    expected_versions=scope.expected_versions,
                ),
                request=request,
            )

        async def read_goal_film_plan(
            session: AsyncSession, scope: ToolContext, request: GoalFilmPlanInput,
        ) -> GoalFilmPlanRead:
            nonlocal read_sources
            turn = await self._sessions.turn(session, scope.turn_id)
            project = await self._sessions.reader(session).project()
            planner = await self._film.planner(session, project)
            if request.master_run_id is None:
                rows = await planner.list_readable_goals(
                    thread_id=scope.thread_id, limit=request.limit + 1, offset=request.offset,
                )
                return GoalFilmPlanRead(
                    goals=[GoalDirectoryEntry(
                        master_run_id=row.id, current_plan_id=row.current_plan_id,
                        revision=row.revision, status=row.status, desired_state=row.desired_state,
                    ) for row in rows[:request.limit]],
                    next_offset=(request.offset + request.limit)
                    if len(rows) > request.limit else None,
                )
            limit = AgentLimits.from_stored(turn.request_summary["limits"]).context_bytes
            if request.request is None:
                result = await planner.read_confirmed_film_plan(
                    request.master_run_id, thread_id=scope.thread_id,
                    model_resolution=dict(turn.model_resolution),
                    content_bytes=min(4096, limit // 8),
                )
            else:
                result = await planner.read_confirmed_film_plan_section(
                    request.master_run_id, thread_id=scope.thread_id, request=request.request,
                    model_resolution=dict(turn.model_resolution),
                    content_bytes=min(4096, limit // 8),
                )
            read_sources = result.source_basis
            return GoalFilmPlanRead(master_run_id=result.master_run_id, page=result.page)

        search_window = SearchWindow()

        async def library_reader(
            session: AsyncSession, scope: ToolContext, request: LibraryRequest,
            binding: str, fits: PageFits,
        ) -> LibraryRead:
            nonlocal read_sources
            query_sources = None
            if isinstance(request, KnowledgeSearchInput) and request.cursor:
                turn = await self._sessions.turn(session, scope.turn_id, lock=False)
                search_window.restore(turn, request.cursor)
            elif (
                isinstance(request, KnowledgeSearchInput) and request.scope != "institution"
                and get_settings().litellm_embedding_location == "external"
            ):
                turn = await self._sessions.turn(session, scope.turn_id)
                with suppress(AppError):
                    query_sources = read_source_basis(turn.response_summary.get("source_basis"))
            result, refs = await read_library(
                session, actor_id=scope.actor_id, workspace_id=scope.workspace_id,
                project_id=scope.project_id, request=request,
                query_sources=query_sources, scope=binding, fits=fits, search_window=search_window,
            )
            read_sources = merge_source_bases(
                *(AgentSourceBasis(library_refs=(
                    ref.model_copy(update={"origin_turn_id": scope.turn_id}),
                )) for ref in refs),
            )
            return result

        read_result = await ToolExecutor(
            self._sessions.factory,
            self._registry,
            model_tools=self._model_tools,
            run_production_factory=self._film.run_production_factory,
            film_production_factory=self._film.film_production_factory,
            film_plan_reader=read_film,
            history_reader=read_history,
            formal_story_reader=read_story,
            execution_diagnostics_reader=read_execution_diagnostics,
            goal_film_plan_reader=read_goal_film_plan,
            goal_execution_advisor=advise_goal_execution,
            library_reader=library_reader,
            skill_snapshot=skill_snapshot,
            allowed_tools=frozenset(item.name for item in specs),
        ).execute(
            name=call.name,
            arguments=dict(call.arguments),
            call_id=call.call_id,
            context=context,
            recheck=recheck,
        )
        async with self._tool_transaction() as (session, audit):
            # Stop, admission and receipt publication share Project -> Turn lock order.
            await self._sessions.lock_project(session)
            late_turn = await self._sessions.turn(session, context.turn_id)
            if late_turn.stop_requested_at is not None or late_turn.status == "cancelled":
                # A tool that returns after the stop is acknowledged must still
                # leave its outcome on the audit row: the guard below would
                # raise first and drop the evidence entirely.
                await audit.complete(
                    project_id=self._sessions.project_id,
                    turn_id=context.turn_id,
                    call_id=call.call_id,
                    result=read_result.model_dump(mode="json"),
                    latency_ms=int((perf_counter() - started_at) * 1000),
                )
                # _db() only commits on normal exit, and the halt below unwinds
                # through it, so the evidence is committed explicitly first.
                await session.commit()
                raise AgentHalt("cancelled")
            turn = await self._context.guard(session, context.turn_id, lease)
            if read_result.ok:
                try:
                    read_sources = merge_source_bases(
                        read_source_basis(turn.response_summary.get("source_basis")), read_sources,
                        AgentSourceBasis(asset_reads=asset_reads(
                            call.name, read_result.model_dump(mode="json"), turn_id=turn.id,
                        )),
                    )
                    project = await self._sessions.reader(session).project()
                    if call.name == "film_materials_list":
                        await require_film_materials_page(
                            session, project=project, actor_id=context.actor_id,
                            data=read_result.data, external=context.external_materials,
                        )
                    if story_refs is not None:
                        await require_formal_story_refs(
                            session, project=project, actor_id=self._sessions.actor_id,
                            refs=story_refs,
                        )
                    await self._sources.check_turn_sources(
                        session, turn=turn, project=project, basis=read_sources,
                    )
                except AppError as exc:
                    raise AgentHalt("context_stale") from exc
            receipt = await audit.complete(
                project_id=self._sessions.project_id,
                turn_id=context.turn_id,
                call_id=call.call_id,
                result=read_result.model_dump(mode="json"),
                spec=spec,
                latency_ms=int((perf_counter() - started_at) * 1000),
            )
            if call.name == "film_materials_list" and receipt.get("ok") is True:
                read_sources = merge_source_bases(read_sources, AgentSourceBasis(material_reads=(
                    MaterialRead(origin_turn_id=turn.id, call_id=call.call_id,
                                 result_hash=str(receipt["result_hash"])),
                )))
            self._sources.remember_tool_sources(
                turn, call_id=call.call_id, receipt=receipt, basis=read_sources,
                story_refs=story_refs,
            )
            if call.name == "knowledge_search" and receipt.get("ok") is True:
                search_window.remember(turn, call.call_id, receipt)
        if call.name == "history_search" and read_result.ok:
            count = len(HistorySearchRead.model_validate(read_result.data).hits)
            DIRECTOR_HISTORY_SEARCHES_TOTAL.labels(result="hit" if count else "empty").inc()
            DIRECTOR_HISTORY_SEARCH_HITS_TOTAL.inc(count)
        return dict(receipt)
