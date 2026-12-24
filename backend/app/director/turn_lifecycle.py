"""Adopt, execute, settle and recover Director turns under durable leases."""

from __future__ import annotations

import asyncio
import os
import socket
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import (
    TypeAdapter,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.vision_media import VisionFrame, prepare_vision_frame, resolve_visual_source
from app.config import Settings, get_settings
from app.contracts.agent import AgentHaltReceipt, AgentMessage, AgentModelResponse, AgentToolCall
from app.contracts.director_runtime import RuntimeScope
from app.director.agent_budget import frozen_tokens_per_byte
from app.director.agent_contracts import AgentTurnResult, fingerprint, turn_result
from app.director.agent_harness import (
    INDEPENDENT_READS,
    AgentHalt,
    AgentLimits,
    DirectorAgentHarness,
    make_halt_receipt,
)
from app.director.agent_history import AgentHistoryInvalid, frozen_history_scan
from app.director.agent_leases import (
    AgentLease,
    fail_expired_agent_turn,
    finish_failed_agent_turn,
    owns_agent_lease,
    recover_expired,
    release_agent_v1,
    settle_interrupted_calls,
    utc,
)
from app.director.agent_memory import (
    MEMORY_KEY,
    MemoryUpdateResult,
    complete_memory,
    invalid_memory_audit,
    memory_update_observation,
)
from app.director.agent_queue import (
    READY_DEFERRED,
    WAITING_PREDECESSOR,
    release_agent_successor,
)
from app.director.agent_sessions import AgentSessions
from app.director.agent_sources import merge_source_bases, read_source_basis
from app.director.agent_tools import (
    ToolRegistry,
    openai_tools_from_specs,
)
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.checkpoint_resume import (
    AUTOMATIC_CONTINUATION_REASONS,
    can_continue_checkpoint,
    resume_context,
)
from app.director.director_telemetry import observe_director_settlement
from app.director.effect_metrics import requires_tools, runtime_effect_verdict
from app.director.frame_review import frame_review_answer
from app.director.interjections import consume_interjections
from app.director.invocations import InvocationService
from app.director.journal_parts import JournalEvidenceUnavailable, load_tool_contracts
from app.director.library_citations import select_citations, visible_citations
from app.director.research_discussion import is_excerpt_discussion
from app.director.runtime.checkpoint_refs import CheckpointRef, epoch_key
from app.director.runtime.control import DirectorRuntimeControlService, database_time
from app.director.runtime.heartbeat import LeaseHeartbeat
from app.director.runtime.versions import AGENT_V1, AGENT_V2, bound_state
from app.director.text_transport import (
    ResolvedAgentTextModel,
    director_egress_decision,
    resolve_agent_text_model,
)
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES
from app.director.turn_sources import TurnSources
from app.events.service import EventService
from app.shared.errors import AppError, ConflictError
from app.shared.vision import (
    MAX_VISION_BYTES,
    ArtifactVisionInput,
    SourceMediaInput,
)
from app.storage.minio_store import get_object_store

if TYPE_CHECKING:
    from app.director.agent_admission import AgentAdmission
    from app.director.context_assembler import ContextAssembler
    from app.director.model_calls import AgentModelCalls
    from app.director.proposal_bridge import ProposalBridge
    from app.director.stream_emitter import TurnStreamEmitter


class TurnLifecycle:
    def __init__(
        self,
        sessions: AgentSessions,
        admission: AgentAdmission,
        sources: TurnSources,
        context: ContextAssembler,
        model_calls: AgentModelCalls,
        proposals: ProposalBridge,
        registry: ToolRegistry,
    ) -> None:
        self._sessions = sessions
        self._admission = admission
        self._sources = sources
        self._context = context
        self._model_calls = model_calls
        self._proposals = proposals
        self._registry = registry

    async def execute_queued(
        self,
        turn_id: UUID,
        *,
        checkpointer: Any,
        model: ResolvedAgentTextModel | None = None,
        settings: Settings | None = None,
        stream: TurnStreamEmitter | None = None,
    ) -> AgentTurnResult:
        """Adopt one queued Turn atomically, then execute it as its only owner.

        The claim is a single compare-and-set that advances the control epoch and
        installs this worker's lease. A second worker therefore observes either
        ``thinking`` (no execution) or a terminal Turn, never a duplicate model
        submission. Execution never resumes a ``thinking`` Turn: a crashed owner
        is failed by recovery instead of replaying a possibly billed request.
        """
        worker_settings = settings or get_settings()
        async with self._sessions.transaction() as session:
            project = await self._sessions.lock_project(session)
            turn = await self._sessions.turn(session, turn_id)
            if turn.status == "queued":
                if turn.wait_reason == WAITING_PREDECESSOR:
                    return turn_result(turn)
                if turn.wait_reason == READY_DEFERRED:
                    try:
                        async with session.begin_nested():
                            model = await self._admission.activate_deferred(
                                session,
                                project=project,
                                turn=turn,
                                model=model,
                            )
                    except Exception as exc:
                        await session.refresh(turn)
                        reason = (
                            exc.reason
                            if isinstance(exc, AgentHalt)
                            else str(exc.details.get("code", exc.code))
                            if isinstance(exc, AppError)
                            else "runtime_failed"
                        )
                        turn.status = "stale" if reason == "context_stale" else "failed"
                        turn.wait_reason = reason
                        turn.revision += 1
                        await release_agent_successor(session, turn)
                        return turn_result(turn)
                if await fail_expired_agent_turn(
                    session, project_id=self._sessions.project_id, turn=turn,
                ):
                    return turn_result(turn)
                limits = AgentLimits.from_stored(turn.request_summary.get("limits"))
                execution_started_at = await database_time(session)
                if turn.deadline is None:
                    turn.deadline = execution_started_at + timedelta(
                        seconds=limits.deadline_seconds,
                    )
                    turn.response_summary = {
                        **turn.response_summary,
                        "execution_started_at": execution_started_at.isoformat(),
                        "queue_wait_seconds": max(
                            0.0, (execution_started_at - utc(turn.created_at)).total_seconds(),
                        ),
                    }
                binding = bound_state(turn)
                if binding == AGENT_V1:
                    old_token = uuid4()
                    turn.agent_lease_token = old_token
                    turn.agent_lease_expires_at = turn.deadline
                    turn.agent_control_epoch += 1
                    lease = AgentLease(token=old_token)
                else:
                    controls = DirectorRuntimeControlService(session)
                    control = await controls.for_turn(turn)
                    runtime_lease = await controls.claim(
                        project_id=self._sessions.project_id,
                        runtime_execution_id=control.runtime_execution_id,
                        worker_id=f"{socket.gethostname()[:75]}:{os.getpid()}:{uuid4()}",
                        ttl=timedelta(seconds=worker_settings.director_runtime_lease_seconds),
                    )
                    lease = AgentLease(
                        runtime=runtime_lease,
                        heartbeat=LeaseHeartbeat(
                            self._sessions.factory,
                            scope=RuntimeScope(
                                project_id=self._sessions.project_id,
                                workspace_id=self._sessions.workspace_id,
                                actor_id=self._sessions.actor_id,
                            ),
                            lease=runtime_lease,
                            settings=worker_settings,
                        ),
                    )
                turn.status = "thinking"
                turn.wait_reason = "director_analysis"
                turn.revision += 1
                turn.last_error = None
            else:
                # Another owner already holds this Turn; never join its execution.
                return turn_result(turn)
            try:
                context = self._context.execution_context(turn)
                try:
                    frozen_tools = self._registry.frozen_specs(
                        context, await load_tool_contracts(
                            session, project_id=turn.project_id,
                            grants=turn.intent_snapshot.get("tools"),
                        ),
                    )
                except (JournalEvidenceUnavailable, ValueError) as exc:
                    raise AgentHalt("tool_contract_changed") from exc
                messages, initial_sources = await self._context.execution_inputs(
                    session, turn=turn, context=context,
                )
                if model is None:
                    project = await self._sessions.reader(session).project()
                    model = await resolve_agent_text_model(session, project=project)
            except Exception as exc:
                await finish_failed_agent_turn(
                    session,
                    project_id=self._sessions.project_id,
                    turn=turn,
                    lease=lease,
                    reason=exc.reason if isinstance(exc, AgentHalt) else "runtime_failed",
                )
                return turn_result(turn)
            discussion = turn.intent_snapshot.get("research")
            automatic_resume = turn.intent_snapshot.get("resume_policy") == "auto_on_checkpoint"
            resume_checkpoint = turn.intent_snapshot.get("resume_checkpoint")
            names = frozenset(spec.name for spec in frozen_tools)
            tools = openai_tools_from_specs(frozen_tools)
            vision = turn.intent_snapshot.get("vision")
            frame_review = bool(turn.intent_snapshot.get("frame_review_shot_id"))
            read_only = frozenset(spec.name for spec in frozen_tools if spec.risk == "READ")
            parallel_reads: frozenset[str] = frozenset()
            if isinstance(model, ResolvedAgentTextModel):
                # Both decisions derive from the accepted snapshot. A connection change
                # still fails the model step's independent pre-submission identity check.
                candidates = read_only & INDEPENDENT_READS
                project_discussion = (
                    turn.intent_snapshot.get("purpose") == "discussion"
                    or (turn.master_run_id is None and turn.intent_snapshot.get("intent") in {
                        "conversation", "supplement",
                    })
                )
                allow_parallel = (
                    project_discussion and discussion is None and vision is None
                    and context.scope_type == "project"
                    and context.scope_entity_id == context.project_id
                    and not context.goal_planning and not context.goal_revision
                    and model.resolution == turn.model_resolution
                    and len(candidates) >= 2 and names == read_only
                    and all(spec.side_effect == "none" for spec in frozen_tools)
                )
                model = model.for_turn_tools(tools, allow_parallel=allow_parallel)
                if model.parallel_enabled:
                    parallel_reads = candidates
            tokens_per_byte = frozen_tokens_per_byte(turn.intent_snapshot)
        assert model is not None
        harness: DirectorAgentHarness

        async def guard() -> None:
            async with self._sessions.transaction() as session:
                turn = await self._context.guard(session, turn_id, lease)
                await self._context.guard_creative_sources(session, turn)

        async def interjections(after: int, close_if_empty: bool) -> tuple[int, list[AgentMessage]]:
            async with self._sessions.transaction() as session:
                turn = await self._context.guard(session, turn_id, lease)
                sequence, messages = await consume_interjections(
                    session, turn, after=after, close_if_empty=close_if_empty,
                )
            if messages and stream is not None:
                await stream.notify_changed()
            return sequence, messages

        prepared: list[tuple[SourceMediaInput, VisionFrame]] = []

        async def call_model(values: list[AgentMessage], step: int) -> AgentModelResponse:
            if isinstance(vision, dict) and not prepared:
                try:
                    parts: list[SourceMediaInput] = TypeAdapter(
                        list[SourceMediaInput]
                    ).validate_python(vision["parts"])
                    async with self._sessions.transaction() as session:
                        turn = await self._context.guard(session, turn_id, lease)
                        project = await self._sessions.reader(session).project()
                        decision = await director_egress_decision(
                            session,
                            project=project,
                            resolution=dict(turn.model_resolution),
                            vision=True,
                        )
                        await self._sources.check_vision(
                            session, parts, vision, decision.evidence(),
                        )
                        sources = [
                            await resolve_visual_source(session, self._sessions.project_id, part)
                            for part in parts
                        ]
                    total = 0
                    for source, part in zip(sources, parts, strict=True):
                        frame = await prepare_vision_frame(source, part, get_object_store())
                        total += len(frame.png)
                        if total > MAX_VISION_BYTES:
                            raise AgentHalt("VISION_SIZE_LIMIT")
                        prepared.append((part, frame))
                except AppError as exc:
                    raise AgentHalt(
                        str(exc.details.get("code", "VISION_ATTACHMENT_UNAVAILABLE"))
                    ) from exc
            review_frames = [
                part for part, frame in prepared
                if isinstance(part, ArtifactVisionInput) and frame.png
            ] if frame_review else []
            if frame_review and (not review_frames or len(review_frames) != len(prepared)):
                raise AgentHalt("VISION_ATTACHMENT_UNAVAILABLE")
            response = await self._model_calls.model_step(
                turn_id,
                lease,
                model,
                values,
                tools,
                step,
                context_evidence=harness.last_context,
                prepared=prepared,
                initial_sources=initial_sources,
                on_answer_delta=stream.answer_delta if stream and not frame_review else None,
                stream=stream,
            )
            if frame_review:
                if response.tool_calls:
                    raise AgentHalt("model_output_blocked")
                return response.model_copy(update={
                    "text": frame_review_answer(response.text, review_frames),
                })
            return response

        async def call_tool(call: AgentToolCall, step: int) -> dict[str, Any]:
            if (discussion is not None or automatic_resume) and call.name not in names:
                raise AgentHalt("research_discussion_read_only")
            return await self._proposals.tool_step(context, lease, call, step)

        harness = DirectorAgentHarness(
            checkpointer=checkpointer,
            limits=limits,
            model=call_model,
            tool=call_tool,
            guard=guard,
            interjections=interjections,
            tools=tools,
            stream=stream,
            read_only_tools=read_only,
            parallel_reads=parallel_reads,
            tokens_per_byte=tokens_per_byte,
        )
        checkpoint_ref = None
        receipt = None
        checkpoint_key = (epoch_key(
            project=self._sessions.project_id, turn=turn_id,
            execution=lease.runtime.runtime_execution_id,
            epoch=lease.runtime.epoch,
        ) if lease.runtime is not None else f"dramaforge:{self._sessions.project_id}:{turn_id}")
        memory_update = None
        memory_status = "missing"
        memory_step = 0
        citation_chunk_ids: tuple[UUID, ...] = ()
        question_options: tuple[str, ...] = ()
        try:
            async with lease.renewing():
                carried_user_groups = 0
                if resume_checkpoint is not None:
                    async with self._sessions.transaction() as session:
                        current = await self._context.guard(session, turn_id, lease)
                        recall, instructions, basis = await resume_context(
                            session, self._sessions, self._sources, harness,
                            current, resume_checkpoint,
                        )
                    messages = [recall, *messages, *instructions]
                    carried_user_groups = len(instructions)
                    initial_sources = merge_source_bases(initial_sources, basis)
                time_left = (
                    (context.deadline - datetime.now(UTC)).total_seconds()
                    if context.deadline is not None
                    else limits.deadline_seconds
                )
                state = await harness.run(
                    messages=messages,
                    checkpoint_key=checkpoint_key,
                    remaining_seconds=time_left,
                    carried_user_groups=carried_user_groups,
                )
                lease.check_heartbeat()
                if lease.runtime is not None:
                    checkpoint_ref = await harness.committed_candidate(
                        checkpoint_key=checkpoint_key, epoch=lease.runtime.epoch,
                    )
                if automatic_resume and checkpoint_ref is not None and state["halt_receipt"]:
                    halted = AgentHaltReceipt.model_validate(state["halt_receipt"])
                    if await self._record_automatic_resume(turn_id, lease, checkpoint_ref, halted):
                        state = await harness.continue_exploration(checkpoint_ref)
                        lease.check_heartbeat()
                        assert lease.runtime is not None
                        checkpoint_ref = await harness.committed_candidate(
                            checkpoint_key=checkpoint_key, epoch=lease.runtime.epoch,
                        )
            reason, answer = state["stop_reason"], state["answer"]
            if state["halt_receipt"] is not None:
                receipt = AgentHaltReceipt.model_validate(state["halt_receipt"])
            memory_update = state["memory_update"]
            memory_status = state["memory_status"]
            memory_step = state["memory_model_step"]
            citation_chunk_ids = tuple(UUID(value) for value in state.get("citation_chunk_ids", []))
            question_options = tuple(state.get("question_options", []))
        except AgentHalt as exc:
            reason, answer = exc.reason, ""
        except asyncio.CancelledError:
            await asyncio.shield(self.finish(turn_id, lease, "interrupted", ""))
            raise
        except Exception:
            # Public errors deliberately omit exception messages and tool/model payloads.
            reason, answer = "runtime_failed", ""
        return await self.finish(
            turn_id, lease, reason, answer, checkpoint_ref=checkpoint_ref,
            memory_update=memory_update, memory_status=memory_status, memory_step=memory_step,
            citation_chunk_ids=citation_chunk_ids, question_options=question_options,
            halt_receipt=receipt,
        )

    async def _record_automatic_resume(
        self, turn_id: UUID, lease: AgentLease, ref: CheckpointRef, receipt: AgentHaltReceipt,
    ) -> bool:
        if receipt.not_executed or receipt.reason not in AUTOMATIC_CONTINUATION_REASONS:
            return False
        async with self._sessions.transaction() as session:
            turn = await self._context.guard(session, turn_id, lease)
            if (
                turn.intent_snapshot.get("resume_policy") != "auto_on_checkpoint"
                or turn.response_summary.get("automatic_resume_checkpoint") is not None
                or not await can_continue_checkpoint(session, turn, receipt)
            ):
                return False
            turn.response_summary = {
                **turn.response_summary, "automatic_resume_checkpoint": ref.model_dump(mode="json"),
            }
            return True

    async def stop(
        self, turn_id: UUID, *, expected_revision: int, request_key: str
    ) -> AgentTurnResult:
        async with self._sessions.transaction() as session:
            await self._sessions.lock_project(session)
            turn = await self._sessions.turn(session, turn_id)
            if turn.response_summary.get("stop_request_key") == request_key:
                return turn_result(turn)
            if turn.revision != expected_revision:
                raise ConflictError("Director turn revision changed")
            if turn.status not in TERMINAL_TURN_STATUSES:
                if turn.wait_reason in {WAITING_PREDECESSOR, READY_DEFERRED}:
                    pass  # No worker or runtime grant exists until activation.
                elif bound_state(turn) == AGENT_V2:
                    controls = DirectorRuntimeControlService(session)
                    row = await controls.for_turn(turn)
                    await controls.request_stop(
                        project_id=self._sessions.project_id,
                        runtime_execution_id=row.runtime_execution_id,
                    )
                else:
                    release_agent_v1(turn)
                turn.stop_requested_at = await database_time(session)
                turn.status = "cancelled"
                turn.wait_reason = "user_stop"
                turn.revision += 1
                turn.response_summary = {**turn.response_summary, "stop_request_key": request_key}
                await settle_interrupted_calls(
                    session, project_id=self._sessions.project_id, turn=turn,
                )
                await release_agent_successor(session, turn)
            return turn_result(turn)

    async def _finalize_memory(
        self,
        session: AsyncSession,
        *,
        turn: DirectorTurn,
        message: DirectorMessage,
        reason: str,
        memory_update: object | None,
        memory_status: str,
        memory_step: int,
    ) -> tuple[MemoryUpdateResult, str]:
        """Attach advisory notes without letting them veto the produced answer.

        Only a genuine context change withholds the answer: the frozen note or
        history selection no longer matches, the Project changed, or a source
        permission was withdrawn. A note update that cannot be validated keeps
        the answer and records ``invalid`` with a bounded reason.
        """
        assert turn.thread_id is not None
        if is_excerpt_discussion(turn.intent_snapshot):
            return MemoryUpdateResult(None, {"status": "missing"}), reason
        try:
            project = await self._sessions.reader(session).project()
        except AppError:
            return MemoryUpdateResult(None, {"status": "not_completed"}), "context_stale"
        try:
            selected = await self._context.selected_memory(session, turn=turn, project=project)
        except AgentHalt:
            return MemoryUpdateResult(None, {"status": "not_completed"}), "context_stale"
        except AppError:
            # Advisory notes are unavailable; the already-produced answer stands.
            return invalid_memory_audit("selection_unavailable"), reason
        if memory_status == "invalid":
            return invalid_memory_audit("update_not_parsed", previous=selected.audit), reason
        if memory_status != "candidate":
            return MemoryUpdateResult(None, {
                "status": memory_status, **memory_update_observation(selected),
            }), reason
        try:
            history = await self._context.model_history(
                session, project=project, thread_id=turn.thread_id,
                memory=selected,
                model_resolution=dict(turn.model_resolution),
                max_turn_groups=frozen_history_scan(turn.intent_snapshot),
            )
        except AgentHistoryInvalid:
            # Note labels cannot be rebuilt; that is advisory, not a context change.
            return invalid_memory_audit("history_unavailable", previous=selected.audit), reason
        if turn.intent_snapshot.get("history_selection") != history.audit:
            return MemoryUpdateResult(None, {"status": "not_completed"}), "context_stale"
        try:
            result = await complete_memory(
                session, project=project, turn=turn, message=message, history=history,
                selected=selected, raw_update=memory_update,
                update_status=memory_status, model_step=memory_step,
            )
        except AppError:
            # complete_memory fences a withdrawn source permission or a changed
            # Project version; both are genuine context changes, not bad notes.
            return MemoryUpdateResult(None, {"status": "not_completed"}), "context_stale"
        return result, reason

    async def finish(
        self,
        turn_id: UUID,
        lease: AgentLease,
        reason: str,
        answer: str,
        *,
        checkpoint_ref: CheckpointRef | None = None,
        memory_update: object | None = None,
        memory_status: str = "missing",
        memory_step: int = 0,
        citation_chunk_ids: tuple[UUID, ...] = (),
        question_options: tuple[str, ...] = (),
        halt_receipt: AgentHaltReceipt | None = None,
    ) -> AgentTurnResult:
        async with self._sessions.transaction() as session:
            await self._sessions.lock_project(session)
            if reason == "completed":
                try:
                    turn = await self._context.guard(session, turn_id, lease)
                except AgentHalt as exc:
                    turn = await self._sessions.turn(session, turn_id)
                    reason = exc.reason
            else:
                turn = await self._sessions.turn(session, turn_id)
            if turn.status in TERMINAL_TURN_STATUSES:
                await settle_interrupted_calls(
                    session, project_id=self._sessions.project_id, turn=turn
                )
                await release_agent_successor(session, turn)
                return turn_result(turn)
            if not await owns_agent_lease(session, turn, lease):
                await recover_expired(session, project_id=self._sessions.project_id, turn=turn)
                return turn_result(turn)
            message = None
            memory_result = MemoryUpdateResult(None, {"status": "not_completed"})
            if answer and reason == "completed":
                message = DirectorMessage(
                    id=uuid4(), thread_id=turn.thread_id, project_id=self._sessions.project_id,
                    turn_id=turn.id, ordinal=1, role="assistant", content=answer,
                    created_at=datetime.now(UTC),
                )
                if reason == "completed":
                    memory_result, reason = await self._finalize_memory(
                        session, turn=turn, message=message, reason=reason,
                        memory_update=memory_update, memory_status=memory_status,
                        memory_step=memory_step,
                    )
            turn.status = (
                "completed"
                if reason == "completed"
                else "stale"
                if reason in {"context_stale", "proposal_target_changed"}
                else "failed"
            )
            turn.wait_reason = reason
            if lease.runtime is not None:
                promoted = checkpoint_ref if (
                    turn.status == "completed"
                    or (halt_receipt is not None and halt_receipt.reason == reason)
                ) else None
                await DirectorRuntimeControlService(session).settle(
                    lease.runtime, runtime_status=turn.status, checkpoint_ref=promoted,
                )
                if promoted is not None:
                    turn.runtime_revision = promoted.runtime_revision
            else:
                release_agent_v1(turn)
            turn.revision += 1
            await settle_interrupted_calls(session, project_id=self._sessions.project_id, turn=turn)
            if message is not None and turn.status == "completed":
                if citation_chunk_ids:
                    candidates = read_source_basis(
                        turn.response_summary.get("source_basis"),
                    ).library_refs
                    citations = await select_citations(
                        session, actor_id=turn.actor_id, workspace_id=turn.workspace_id,
                        project_id=turn.project_id, refs=candidates, requested=citation_chunk_ids,
                    )
                else:
                    citations = await visible_citations(
                        session, actor_id=turn.actor_id, workspace_id=turn.workspace_id,
                        project_id=turn.project_id,
                        stored=turn.output_snapshot.get("proposal_citations"),
                    )
                if memory_result.record is not None:
                    message.metadata_json = {MEMORY_KEY: memory_result.record}
                if citations:
                    message.metadata_json = {
                        **(message.metadata_json or {}), "citations": citations,
                    }
                if question_options:
                    message.metadata_json = {
                        **(message.metadata_json or {}), "question": {
                            "options": list(question_options),
                        },
                    }
                turn.response_summary = {
                    **turn.response_summary, "memory_update": memory_result.audit,
                }
                session.add(message)
                if memory_result.audit.get("status") == "invalid":
                    await EventService(session).append_with_outbox(
                        project_id=turn.project_id, actor_id=turn.actor_id,
                        aggregate_type="director_turn", aggregate_id=turn.id,
                        event_type="director.memory_audit", topic="director.memory_audit",
                        payload={
                            "turn_id": str(turn.id), "status": "invalid",
                            "reasons": memory_result.audit.get("reasons", []),
                        },
                    )
                turn.output_snapshot = {
                    **turn.output_snapshot,
                    "assistant_message_id": str(message.id),
                }
            if turn.status != "completed":
                receipt = (
                    halt_receipt if halt_receipt is not None and halt_receipt.reason == reason
                    else make_halt_receipt(reason, "preparation")
                )
                if turn.transport_status == "unknown_submission":
                    guidance = make_halt_receipt("unknown_submission", receipt.phase)
                    receipt = receipt.model_copy(update={
                        "next_step": guidance.next_step, "retry_class": "none",
                    })
                elif promoted is not None and await can_continue_checkpoint(session, turn, receipt):
                    receipt = receipt.model_copy(update={"can_resume": True})
                turn.output_snapshot = {
                    **turn.output_snapshot, "halt_receipt": receipt.model_dump(mode="json"),
                }
            if turn.status == "completed":
                tool_results: tuple[bool, ...] = ()
                if turn.response_summary.get("tool_calls") and requires_tools(turn.intent_snapshot):
                    receipts = await session.execute(
                        select(DirectorToolCall.status, DirectorToolCall.result["ok"].as_boolean())
                        .where(
                            DirectorToolCall.project_id == turn.project_id,
                            DirectorToolCall.turn_id == turn.id,
                        )
                    )
                    tool_results = tuple(
                        status == "completed" and ok is True for status, ok in receipts
                    )
                effect = runtime_effect_verdict(
                    turn_status=turn.status,
                    turn_kind=turn.turn_kind,
                    intent_snapshot=turn.intent_snapshot,
                    response_summary=turn.response_summary,
                    tool_results=tool_results,
                )
                turn.response_summary = {**turn.response_summary, "effect": effect}
            turn.output_hash = fingerprint(turn.output_snapshot)
            await release_agent_successor(session, turn)
            result = turn_result(turn)
            context = await InvocationService(session).context_evidence(turn)
            effect_summary = turn.response_summary.get("effect")
        observe_director_settlement(result, memory_result.audit, context, effect_summary)
        return result
