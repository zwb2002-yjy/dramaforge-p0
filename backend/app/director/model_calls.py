"""Admit, journal and finish each model invocation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from time import monotonic_ns
from typing import TYPE_CHECKING, TypedDict
from uuid import UUID

from pydantic import (
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.assets.vision_media import VisionFrame, resolve_visual_source
from app.contracts.agent import AgentMessage, AgentModelResponse
from app.director import research_discussion
from app.director.agent_budget import estimated_input_limit, frozen_input_limit
from app.director.agent_context import (
    AgentContext,
    AgentContextInvalid,
    AgentContextOverflow,
    fit_agent_context,
)
from app.director.agent_harness import (
    AgentHalt,
    AgentLimits,
)
from app.director.agent_sessions import AgentSessions
from app.director.agent_sources import (
    AgentSourceBasis,
    direct_source_basis,
    merge_source_bases,
    read_source_basis,
)
from app.director.context_metrics import (
    DirectorUsageRead,
    context_with_usage,
    measure_context,
    turn_context_metrics,
)
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.research_discussion import (
    KnowledgeDiscussionRef,
    ResearchDiscussionRef,
    discussion_messages,
)
from app.director.text_transport import (
    PreparedAgentTextRequest,
    ResolvedAgentTextModel,
    agent_chat_messages,
    director_egress_decision,
)
from app.director.turn_lifecycle import AgentLease, owns_agent_lease
from app.director.turn_models import DirectorTurn
from app.director.turn_sources import TurnSources
from app.providers.errors import ProviderErrorCode
from app.shared.errors import AppError, ConflictError, NotFoundError, ValidationAppError
from app.shared.vision import (
    SourceMediaInput,
)

if TYPE_CHECKING:
    from app.director.context_assembler import ContextAssembler
    from app.director.stream_emitter import TurnStreamEmitter
    from app.providers.contracts.common import TextDelta


class _AgentModelKwargs(TypedDict, total=False):
    images: tuple[bytes, ...]
    prepared_request: PreparedAgentTextRequest
    on_answer_delta: TextDelta


# One guarded pass decides whether a strict window may be submitted. Counting runs
# between passes, so a turn costs at most this many rebuilds; the fitter's omittable
# history groups bound the real number well below it.
_MAX_CONTEXT_PREFLIGHTS = 16
_PROVIDER_HALT_REASONS: dict[str, str] = {
    ProviderErrorCode.INSUFFICIENT_BALANCE: "insufficient_balance",
    ProviderErrorCode.QUOTA_EXHAUSTED: "quota_exhausted",
    ProviderErrorCode.AUTH_FAILED: "invalid_credentials",
    ProviderErrorCode.CONTENT_POLICY: "model_output_blocked",
    ProviderErrorCode.CONTEXT_LENGTH_EXCEEDED: "provider_context_limit",
    ProviderErrorCode.RATE_LIMITED: "rate_limited",
}


def _next_omission_after_limit(
    projected: AgentContext,
    *,
    counted_tokens: int | None,
    allowed_input_tokens: int | None,
    fallback: int,
) -> int:
    """Pick the next history omission after an exact token-window rejection.

    ``fit_agent_context`` budgets bytes while the pinned proxy counts tokens,
    so the number of groups to drop cannot be computed exactly. A counted
    rejection measures the whole request, though: scaling the byte target by
    the allowed-token fraction and re-fitting once lands directly near the
    fitting omission instead of spending one full re-count per dropped
    group. Without a measured count the single-group step remains, and the
    bounded pass loop still re-counts and corrects any estimate error.
    """
    if counted_tokens is None or counted_tokens <= 0:
        return fallback
    if (
        allowed_input_tokens is None
        or allowed_input_tokens <= 0
        or counted_tokens <= allowed_input_tokens
    ):
        return fallback
    target_bytes = max(1, projected.request_bytes * allowed_input_tokens // counted_tokens)
    try:
        refit = fit_agent_context(
            messages=projected.original_messages,
            tools=projected.tools,
            max_bytes=target_bytes,
            required_user_groups=projected.required_user_groups,
        )
    except AgentContextOverflow as exc:
        # Even dropping every history group cannot reach the target; the next
        # exact count decides, and the loop halts when nothing is retained.
        return exc.omitted_history_groups
    except AgentContextInvalid:
        return fallback
    return max(fallback, refit.omitted_history_groups)


@dataclass(frozen=True)
class _PreflightRequested:
    """The exact request a strict window count must approve before submission."""

    prepared_request: PreparedAgentTextRequest
    # The projection the request was built from: byte cost, omission counts and
    # the original transcript needed to re-fit after a counted rejection.
    projected: AgentContext


@dataclass(frozen=True)
class _Replay:
    """A pass found the invocation already completed, so the stored answer stands."""

    response: AgentModelResponse


@dataclass(frozen=True)
class _Submission:
    """A durable invocation that may now call the provider outside any transaction."""

    invocation_id: UUID
    messages: list[AgentMessage]
    prepared_request: PreparedAgentTextRequest | None


def _record_first_answer(invocation: DirectorInvocation, ttfb_ms: float | None) -> None:
    measured = invocation.response_summary.get("context_metrics")
    if isinstance(measured, dict) and ttfb_ms is not None and "ttfb_ms" not in measured:
        invocation.response_summary = {
            **invocation.response_summary,
            "context_metrics": {**measured, "ttfb_ms": ttfb_ms},
        }


class AgentModelCalls:
    def __init__(
        self,
        sessions: AgentSessions,
        sources: TurnSources,
        context: ContextAssembler,
    ) -> None:
        self._sessions = sessions
        self._sources = sources
        self._context = context

    async def model_step(
        self,
        turn_id: UUID,
        lease: AgentLease,
        model: ResolvedAgentTextModel,
        messages: list[AgentMessage],
        tools: list[dict[str, object]],
        step: int,
        *,
        context_evidence: AgentContext | None = None,
        prepared: list[tuple[SourceMediaInput, VisionFrame]] | None = None,
        initial_sources: AgentSourceBasis,
        on_answer_delta: TextDelta | None = None,
        stream: TurnStreamEmitter | None = None,
    ) -> AgentModelResponse:
        original_messages = (
            list(context_evidence.original_messages) if context_evidence else messages
        )
        # Counting a strict window goes through the external proxy, which must not
        # run inside the guarded transaction. Each pass therefore rebuilds every
        # pre-submission check from durable facts, and the counted request has to
        # equal the rebuilt one before it is submitted. This bounded loop replaces
        # a self-recursive retry that carried its state in private keywords.
        checked: PreparedAgentTextRequest | None = None
        minimum_omitted_history_groups = 0
        for _attempt in range(_MAX_CONTEXT_PREFLIGHTS):
            outcome = await self._model_call_pass(
                turn_id, lease, model, original_messages, tools, step,
                context_evidence=context_evidence, prepared=prepared,
                initial_sources=initial_sources, checked=checked,
                minimum_omitted_history_groups=minimum_omitted_history_groups,
            )
            if isinstance(outcome, _Replay):
                return outcome.response
            if isinstance(outcome, _Submission):
                return await self._generate(
                    outcome, model=model, prepared=prepared, lease=lease,
                    turn_id=turn_id, tools=tools, on_answer_delta=on_answer_delta, stream=stream,
                )
            try:
                outcome.prepared_request.context_budget_receipt = (
                    await model.preflight_context(outcome.prepared_request)
                )
            except ValidationAppError as exc:
                preflight_code = str(
                    exc.details.get("code", "DIRECTOR_TOKEN_COUNT_UNAVAILABLE"),
                )
                if (
                    preflight_code == "DIRECTOR_TOKEN_CONTEXT_LIMIT"
                    and exc.details.get("generation_submitted") is False
                    and outcome.projected.retained_history_groups > 0
                ):
                    # The rejection measures the over-budget request; use that
                    # measurement to jump near a fitting omission instead of
                    # stepping one group per full re-count.
                    counted = exc.details.get("input_tokens")
                    budget = (
                        model.context_budget
                        if isinstance(model, ResolvedAgentTextModel)
                        else None
                    )
                    allowed: int | None = None
                    if (
                        budget is not None
                        and budget.mode == "strict"
                        and budget.context_window_tokens is not None
                    ):
                        allowed = budget.context_window_tokens - budget.reserved_output_tokens
                        if budget.max_input_tokens is not None:
                            allowed = min(allowed, budget.max_input_tokens)
                    minimum_omitted_history_groups = _next_omission_after_limit(
                        outcome.projected,
                        counted_tokens=counted if type(counted) is int else None,
                        allowed_input_tokens=allowed,
                        fallback=outcome.projected.omitted_history_groups + 1,
                    )
                    checked = None
                    continue
                raise AgentHalt(
                    "context_limit"
                    if preflight_code == "DIRECTOR_TOKEN_CONTEXT_LIMIT"
                    else preflight_code
                ) from exc
            checked = outcome.prepared_request
        raise AgentHalt("context_limit")

    async def _model_call_pass(
        self,
        turn_id: UUID,
        lease: AgentLease,
        model: ResolvedAgentTextModel,
        original_messages: list[AgentMessage],
        tools: list[dict[str, object]],
        step: int,
        *,
        context_evidence: AgentContext | None,
        prepared: list[tuple[SourceMediaInput, VisionFrame]] | None,
        initial_sources: AgentSourceBasis,
        checked: PreparedAgentTextRequest | None,
        minimum_omitted_history_groups: int,
    ) -> _PreflightRequested | _Replay | _Submission:
        """Rebuild every pre-submission check and either submit or ask for counting.

        The checked argument carries the request whose window was already counted:
        this pass must then reproduce the identical request and reuse that receipt.
        """
        async with self._sessions.transaction() as session:
            turn = await self._context.guard(session, turn_id, lease)
            ordinary_chat = not prepared and (
                turn.intent_snapshot.get("purpose") == "discussion"
                or (
                    turn.master_run_id is None
                    and turn.intent_snapshot.get("intent") in {"conversation", "supplement"}
                )
            )
            input_limit = frozen_input_limit(turn.intent_snapshot)
            if input_limit is None and ordinary_chat and isinstance(model, ResolvedAgentTextModel):
                input_limit = estimated_input_limit(model.context_budget)
            if (
                lease.runtime is not None
                and turn.master_run_id is not None
                and turn.intent_snapshot.get("intent") != "revise_goal"
                and turn.intent_snapshot.get("purpose") != "discussion"
            ):
                from app.director.goal_limits import require_agent_goal_capacity

                try:
                    await require_agent_goal_capacity(session, turn, category="model")
                except ConflictError as exc:
                    raise AgentHalt("master_run_call_limit") from exc
            projected = (
                context_evidence
                if context_evidence is not None
                and minimum_omitted_history_groups <= context_evidence.omitted_history_groups
                and (input_limit is None or context_evidence.estimated_input_tokens <= input_limit)
                else fit_agent_context(
                    messages=original_messages, tools=tools,
                    max_bytes=AgentLimits.model_validate(
                        turn.request_summary["limits"],
                    ).context_bytes,
                    max_input_tokens=input_limit,
                    minimum_omitted_history_groups=minimum_omitted_history_groups,
                    required_user_groups=(
                        context_evidence.required_user_groups if context_evidence is not None else 1
                    ),
                )
            )
            messages = list(projected.messages)
            project = await self._sessions.reader(session).project()
            if isinstance(model, ResolvedAgentTextModel):
                try:
                    await model.validate_current(session, project=project)
                except (ConflictError, ValidationAppError) as exc:
                    raise AgentHalt("context_stale") from exc
            attachment_evidence: dict[str, object] = {}
            try:
                previous = turn.response_summary.get("source_basis")
                if previous is None and step == 1:
                    previous_basis = AgentSourceBasis()
                else:
                    previous_basis = read_source_basis(previous)
                sources = merge_source_bases(
                    initial_sources, previous_basis,
                    await self._sources.message_tool_sources(
                        session, project=project, turn=turn, messages=messages,
                    ),
                )
                # Maintain the same Project lock and authorization transaction through start().
                inherited = AgentSourceBasis(
                    origins=tuple(
                        origin for origin in sources.origins if origin.turn_id != turn.id
                    ),
                    library_refs=sources.library_refs,
                    asset_reads=sources.asset_reads,
                )
                source_admissions: list[dict[str, object]] = []
                attached = AgentSourceBasis()
                frozen_research = turn.intent_snapshot.get("research")
                if isinstance(frozen_research, dict):
                    raw_ref = frozen_research["ref"]
                    ref = (
                        KnowledgeDiscussionRef.model_validate(raw_ref)
                        if "reference_id" in raw_ref
                        else ResearchDiscussionRef.model_validate(raw_ref)
                    )
                    (
                        research_basis, admission, evidence,
                    ) = await research_discussion.read_discussion(
                        session,
                        project,
                        ref,
                        dict(turn.model_resolution),
                        expected=frozen_research,
                        actor_id=self._sessions.actor_id,
                    )
                    if not evidence:
                        raise AgentHalt("research_permission_changed")
                    projected = fit_agent_context(
                        messages=[*original_messages, *discussion_messages(turn.id, ref, evidence)],
                        tools=tools,
                        max_bytes=AgentLimits.model_validate(
                            turn.request_summary["limits"]
                        ).context_bytes,
                        max_input_tokens=input_limit,
                        minimum_omitted_history_groups=minimum_omitted_history_groups,
                        required_user_groups=projected.required_user_groups,
                    )
                    messages = list(projected.messages)
                    attachment_evidence[
                        "knowledge_ref"
                        if isinstance(ref, KnowledgeDiscussionRef)
                        else "research_ref"
                    ] = ref.model_dump(mode="json")
                    attached = direct_source_basis(turn, "research")
                    source_admissions.append({
                        "origin": attached.origins[0].model_dump(mode="json"),
                        "source_grants": research_basis["source_grants"],
                        "egress": admission.evidence(),
                    })
                else:
                    admission = await director_egress_decision(
                        session,
                        project=project,
                        resolution=dict(turn.model_resolution),
                        vision=bool(prepared),
                    )
                if not admission.allowed:
                    raise AgentHalt(admission.reason_code)
                source_admissions[:0] = await self._sources.check_turn_sources(
                    session, turn=turn, project=project, basis=inherited,
                    external_processing=admission.processing_location != "local",
                )
                if prepared:
                    for part, _frame in prepared:
                        await resolve_visual_source(
                            session, self._sessions.project_id, part, lock=True,
                        )
                    frozen = turn.intent_snapshot.get("vision")
                    if not isinstance(frozen, dict):
                        raise AgentHalt("VISION_PERMISSION_CHANGED")
                    revisions = await self._sources.check_vision(
                        session, [part for part, _ in prepared], frozen, admission.evidence()
                    )
                    attachment_evidence = {
                        "media_parts": [frame.evidence(part) for part, frame in prepared],
                        "source_revisions": revisions,
                    }
                    vision_basis = direct_source_basis(turn, "vision")
                    source_admissions.append({
                        "origin": vision_basis.origins[0].model_dump(mode="json"),
                        "source_revisions": revisions,
                        "egress": admission.evidence(),
                    })
                    attached = merge_source_bases(attached, vision_basis)
                if any(
                    origin.turn_id == turn.id and origin not in attached.origins
                    for origin in sources.origins
                ):
                    raise AgentHalt("context_stale")
                sources = merge_source_bases(sources, attached)
            except (AppError, ValueError) as exc:
                raise AgentHalt("context_stale") from exc
            prepared_request = None
            budget_evidence = None
            images = tuple(frame.png for _, frame in prepared) if prepared else ()
            if isinstance(model, ResolvedAgentTextModel):
                prepared_request = model.prepare_request(
                    messages=messages, tools=tools, images=images,
                    estimate_context=ordinary_chat and model.context_budget.mode == "strict",
                )
                if model.context_budget.mode == "strict":
                    previous_call = await session.scalar(select(DirectorInvocation).where(
                        DirectorInvocation.project_id == self._sessions.project_id,
                        DirectorInvocation.turn_id == turn_id,
                        DirectorInvocation.invocation_key == f"agent:model:{step}",
                    ))
                    if previous_call is not None and previous_call.status != "prepared":
                        # Keep the original identity/receipt path; an unknown or completed
                        # generation is never re-counted into permission for another call.
                        budget_evidence = previous_call.request_snapshot.get("context_budget")
                        previous_projection = previous_call.request_snapshot.get(
                            "context_projection",
                        )
                        if not isinstance(previous_projection, dict):
                            raise AgentHalt("context_stale")
                        recorded_omission = previous_projection.get("omitted_history_groups")
                        if type(recorded_omission) is not int:
                            raise AgentHalt("context_stale")
                        try:
                            projected = fit_agent_context(
                                messages=projected.original_messages, tools=tools,
                                max_bytes=AgentLimits.model_validate(
                                    turn.request_summary["limits"],
                                ).context_bytes,
                                minimum_omitted_history_groups=recorded_omission,
                                required_user_groups=projected.required_user_groups,
                            )
                        except (AgentContextInvalid, AgentContextOverflow) as exc:
                            raise AgentHalt("context_stale") from exc
                        messages = list(projected.messages)
                        prepared_request = model.prepare_request(
                            messages=messages, tools=tools, images=images,
                            estimate_context=(
                                isinstance(budget_evidence, dict)
                                and budget_evidence.get("counting_mode") == "estimated"
                            ),
                        )
                    elif checked is None:
                        # Hand the exact request to the caller for counting; nothing
                        # is persisted and no generation is submitted from here.
                        return _PreflightRequested(
                            prepared_request=prepared_request,
                            projected=projected,
                        )
                    else:
                        if prepared_request.wire_identity() != checked.wire_identity():
                            raise AgentHalt("context_stale")
                        prepared_request = checked
                        receipt = prepared_request.context_budget_receipt
                        if receipt is None:
                            raise AgentHalt("context_stale")
                        budget_evidence = receipt.model_dump(mode="json")
            context_summary = {
                "request_bytes": projected.request_bytes,
                "estimated_input_tokens": projected.estimated_input_tokens,
                "context_hash": projected.context_hash,
                "omitted_history_groups": projected.omitted_history_groups,
                "retained_history_groups": projected.retained_history_groups,
                # The declared identity of the wire request that was counted
                # and submitted, so the invariant is observable in durable
                # facts rather than only inside one turn's memory.
                **(
                    {"wire_request_identity": prepared_request.wire_identity()}
                    if prepared_request is not None
                    else {}
                ),
            }
            journal = InvocationService(session)
            invocation = await journal.prepare(
                project_id=self._sessions.project_id,
                turn_id=turn_id,
                invocation_key=f"agent:model:{step}",
                step_key=f"agent:model:{step}",
                attempt=1,
                model_resolution=turn.model_resolution,
                request_snapshot={
                    "messages": [m.model_dump(mode="json") for m in messages],
                    "tools": tools,
                    "context_projection": context_summary,
                    "egress_admission": admission.evidence(),
                    "source_basis": sources.model_dump(mode="json"),
                    "source_admissions": source_admissions,
                    **({"context_budget": budget_evidence} if budget_evidence is not None else {}),
                    **attachment_evidence,
                },
                output_schema=AgentModelResponse.model_json_schema(),
                intent_version=turn.context_hash,
            )
            if invocation.status == "completed":
                await self._project_model_evidence(session, turn, update_transport=False)
                return _Replay(response=AgentModelResponse.model_validate(
                    invocation.validated_output,
                ))
            if not await journal.start(
                project_id=self._sessions.project_id, invocation_id=invocation.id,
            ):
                raise AgentHalt("unknown_submission")
            uncompressed = None
            if projected.omitted_history_groups:
                original = list(projected.original_messages)
                if isinstance(model, ResolvedAgentTextModel):
                    uncompressed = model.prepare_request(
                        messages=original, tools=tools, images=images,
                    ).payload.messages
                else:
                    uncompressed = agent_chat_messages(original)
            payload = prepared_request.payload if prepared_request is not None else None
            history = turn.intent_snapshot.get("history_selection")
            window_omissions = (
                history.get("window_omitted_groups") if isinstance(history, dict) else None
            )
            measured = measure_context(
                step=step,
                messages=payload.messages if payload is not None else agent_chat_messages(messages),
                tools=(payload.tools or ()) if payload is not None else tools,
                budget=model.context_budget if isinstance(model, ResolvedAgentTextModel) else None,
                receipt=payload.context_budget_receipt if payload is not None else None,
                original_messages=uncompressed,
                omitted_history_groups=projected.omitted_history_groups,
                window_omitted_groups=window_omissions if type(window_omissions) is int else None,
            )
            invocation.response_summary = {
                **invocation.response_summary, "context_metrics": measured,
            }
            invocation_id = invocation.id
            turn.transport_status = "submission_started"
            turn.provider_cost = None
            turn.cost_status = "unknown"
            turn.step_count = step
            previous_context = turn.response_summary.get("context")
            passes = previous_context.get("passes") if isinstance(previous_context, dict) else None
            projected_passes = list(passes) if isinstance(passes, list) else []
            projected_passes.append(context_with_usage(measured, {}))
            turn.response_summary = {
                **turn.response_summary,
                "model_calls": step,
                "context": {
                    **context_summary,
                    **turn_context_metrics(projected_passes, turn.token_usage),
                },
                "source_basis": sources.model_dump(mode="json"),
            }
            turn.revision += 1
            return _Submission(
                invocation_id=invocation_id,
                messages=messages,
                prepared_request=prepared_request,
            )

    async def _generate(
        self,
        submission: _Submission,
        *,
        model: ResolvedAgentTextModel,
        prepared: list[tuple[SourceMediaInput, VisionFrame]] | None,
        lease: AgentLease,
        turn_id: UUID,
        tools: list[dict[str, object]],
        on_answer_delta: TextDelta | None = None,
        stream: TurnStreamEmitter | None = None,
    ) -> AgentModelResponse:
        """Call the provider for an already durable invocation; no open transaction."""
        invocation_id = submission.invocation_id
        messages = submission.messages
        prepared_request = submission.prepared_request
        ttfb_ms: float | None = None
        started: int

        async def receive(text: str) -> None:
            nonlocal ttfb_ms
            if text and ttfb_ms is None:
                ttfb_ms = (monotonic_ns() - started) / 1_000_000
            if on_answer_delta is not None:
                await on_answer_delta(text)

        # There is no open application transaction while awaiting the network.
        try:
            lease.check_heartbeat()
            model_kwargs: _AgentModelKwargs = {}
            if prepared:
                model_kwargs["images"] = tuple(frame.png for _, frame in prepared)
            if prepared_request is not None:
                model_kwargs["prepared_request"] = prepared_request
            if on_answer_delta is not None:
                model_kwargs["on_answer_delta"] = receive
            started = monotonic_ns()
            response = await model.generate(
                messages=messages,
                tools=tools,
                project_id=self._sessions.project_id,
                workspace_id=self._sessions.workspace_id,
                actor_id=self._sessions.actor_id,
                turn_id=turn_id,
                invocation_id=invocation_id,
                **model_kwargs,
            )
        except (Exception, asyncio.CancelledError) as exc:
            code = exc.details.get("code") if isinstance(exc, ValidationAppError) else None
            known = (
                code == "DIRECTOR_AGENT_MODEL_FAILED" or isinstance(exc, ValidationError)
                or (
                    isinstance(exc, ValidationAppError)
                    and exc.details.get("generation_submitted") is False
                )
            )
            provider_code = (
                exc.details.get("provider_code")
                if code == "DIRECTOR_AGENT_MODEL_FAILED" and isinstance(exc, ValidationAppError)
                else None
            )
            classified = (
                _PROVIDER_HALT_REASONS.get(provider_code)
                if isinstance(provider_code, str) else None
            )
            failure_metrics = None
            async with self._sessions.transaction() as session:
                failed_turn = await self._sessions.turn(session, turn_id)
                journal = InvocationService(session)
                if known:
                    await journal.record_failure(
                        project_id=self._sessions.project_id,
                        invocation_id=invocation_id,
                        error_code="MODEL_RESPONSE_INVALID"
                        if isinstance(exc, ValidationError)
                        else classified or "MODEL_CALL_FAILED",
                    )
                else:
                    await journal.mark_unknown(
                        project_id=self._sessions.project_id, invocation_id=invocation_id
                    )
                if ttfb_ms is not None:
                    invocation = await journal.get(
                        project_id=self._sessions.project_id, invocation_id=invocation_id,
                    )
                    _record_first_answer(invocation, ttfb_ms)
                if lease.runtime is None or await owns_agent_lease(session, failed_turn, lease):
                    failed_turn.transport_status = "failed" if known else "unknown_submission"
                    await session.flush()
                    failure_metrics = await self._project_model_evidence(
                        session, failed_turn, update_transport=False,
                    )
            if isinstance(exc, asyncio.CancelledError):
                raise
            if stream is not None and failure_metrics is not None:
                await stream.context_metrics(failure_metrics)
            raise AgentHalt(
                (classified or "model_failed") if known else "unknown_submission",
            ) from exc
        # The only retry here persists the exact response already received.
        # An ambiguous database commit must never repeat the external call.
        for delay in (0.0, 0.25, 1.0, 2.0):
            if delay:
                await asyncio.sleep(delay)
            try:
                metrics = await self._record_model_response(
                    turn_id, invocation_id, lease, response, ttfb_ms=ttfb_ms,
                )
            except DBAPIError as exc:
                if (not isinstance(exc, OperationalError) and not exc.connection_invalidated
                        or delay == 2.0):
                    raise
            except (OSError, TimeoutError):
                if delay == 2.0:
                    raise
            else:
                if stream is not None and metrics is not None:
                    await stream.context_metrics(metrics)
                return response
        raise AssertionError("unreachable invocation response retry")

    async def _record_model_response(
        self, turn_id: UUID, invocation_id: UUID, lease: AgentLease, response: AgentModelResponse,
        *, ttfb_ms: float | None,
    ) -> dict[str, object] | None:
        async with self._sessions.factory() as session:
            await select_access_scope(
                session, user_id=self._sessions.actor_id, workspace_id=self._sessions.workspace_id,
                project_id=self._sessions.project_id,
            )
            # Recovery also takes Turn before Invocation. Original evidence
            # must not acquire a Project lock or wait for the new-work fence.
            await self._sessions.turn(session, turn_id)
            invocation = await InvocationService(session).complete(
                project_id=self._sessions.project_id,
                invocation_id=invocation_id,
                output=response,
                token_usage=dict(response.usage),
                reported_cost=response.reported_cost,
            )
            _record_first_answer(invocation, ttfb_ms)
            await session.commit()
        try:
            async with self._sessions.transaction() as session:
                if lease.runtime is not None:
                    turn = await self._context.guard(session, turn_id, lease)
                else:
                    turn = await self._sessions.turn(session, turn_id)
                return await self._project_model_evidence(session, turn)
        except (AgentHalt, NotFoundError):
            # Fenced results remain on the original invocation only.
            if lease.runtime is None:
                raise
        return None

    async def _project_model_evidence(
        self, session: AsyncSession, turn: DirectorTurn, *, update_transport: bool = True,
    ) -> dict[str, object] | None:
        invocations = await InvocationService(session).list_for_turn(
            project_id=self._sessions.project_id,
            turn_id=turn.id,
        )
        costs = [item.reported_cost for item in invocations]
        if costs and all(value is not None for value in costs):
            turn.provider_cost = sum((value for value in costs if value is not None), Decimal(0))
            turn.cost_status = "reported"
        else:
            turn.provider_cost = None
            turn.cost_status = "unknown"
        usage: dict[str, int] = {}
        passes: list[tuple[int, dict[str, object]]] = []
        for invocation in invocations:
            for key, value in invocation.token_usage.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    usage[key] = usage.get(key, 0) + value
            measures = invocation.response_summary.get("context_metrics")
            if isinstance(measures, dict):
                step = measures.get("step")
                if type(step) is int:
                    passes.append((step, context_with_usage(measures, invocation.token_usage)))
        turn.token_usage = {key: value for key, value in usage.items()}
        if update_transport:
            turn.transport_status = "succeeded"
        if not passes:
            return None
        passes.sort(key=lambda item: item[0])
        metrics = {
            **turn_context_metrics([row for _, row in passes], usage),
            "usage": DirectorUsageRead.from_turn(turn).model_dump(mode="json"),
        }
        projection = turn.response_summary.get("context")
        turn.response_summary = {
            **turn.response_summary,
            "context": {**(projection if isinstance(projection, dict) else {}), **metrics},
        }
        return metrics
