"""Director text runtime: the adapter that drives one structured text turn.

Admission and model resolution live in text_admission, invocation evidence and
parsing in text_evidence, and the persisted turn transitions in
text_turn_lifecycle; this module remains the public surface importers use.
"""

from __future__ import annotations

import asyncio
import json
from uuid import UUID

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.director.context_builder import DirectorContextBuilder
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.research_request import RESEARCH_SCOPE, ResearchRequest
from app.director.text_admission import (
    PreparedAgentTextRequest,
    ResolvedAgentTextModel,
    agent_binding_supports_images,
    agent_chat_messages,
    director_egress_decision,
    preflight_text_context,
    research_model_identity,
    resolve_agent_text_model,
)
from app.director.text_evidence import (
    DirectorInvocationEvidence,
    DirectorTextSourceAdmission,
    DirectorTextSourceCheck,
    StructuredDirectorTextResult,
    _aggregate_usage,
    _bounded_error,
    _error_code,
    _parse_output,
    _reported_cost,
    _response_format,
    _structured_text_resolution,
    canonical_json,
    content_hash,
)
from app.director.text_model import CapabilityTextModel, TextModelPort
from app.director.text_turn_lifecycle import TextTurnLifecycle
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.providers.capabilities import Capability
from app.providers.contracts.common import (
    ExecutionContext,
    GenerationStatus,
    ProviderCreateResult,
)
from app.providers.contracts.text import (
    TEXT_CONTEXT_BUDGET_ERRORS,
    TextContextContract,
    TextGenerateRequest,
    TextMessage,
)
from app.providers.model_profiles.resolver import (
    ModelBindingResolver,
    lock_text_profile,
)
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS


class DirectorTextRuntimeAdapter:
    """Transitional bounded runtime step around the session-free text port."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        registry: ModelRegistry | None = None,
        text_model: TextModelPort | None = None,
    ) -> None:
        self._session = session
        self._turns = DirectorTurnService(session)
        self._lifecycle = TextTurnLifecycle(session, self._turns)
        self._workspace_dynamic = registry is None and text_model is None
        if registry is None:
            from app.providers.model_profiles.service import default_model_registry

            registry = default_model_registry()
        self._registry = registry
        self._text_model = text_model if text_model is not None else CapabilityTextModel(registry)

    async def generate_structured[OutputT: BaseModel](
        self,
        *,
        project: Project,
        actor: User,
        scope_type: str,
        scope_entity_id: UUID,
        request_key: str,
        slot: ModelSlot,
        task_name: str,
        system_instruction: str,
        input_versions: dict[str, object],
        intent_snapshot: dict[str, object],
        context_payload: dict[str, object],
        output_type: type[OutputT],
        allow_rejected_context_retry: bool = False,
        claimed_research_turn_id: UUID | None = None,
        source_thread_id: UUID | None = None,
        check_sources: DirectorTextSourceCheck | None = None,
    ) -> StructuredDirectorTextResult[OutputT]:
        if (check_sources is None) != (source_thread_id is None):
            raise ValidationAppError(
                "A verified text source check requires the project's actual conversation",
                details={"code": "SOURCE_USE_CONTEXT_UNPROVEN"},
            )
        context_snapshot = DirectorContextBuilder.build(
            workspace_id=project.workspace_id,
            project_id=project.id,
            scope_type=scope_type,
            scope_entity_id=scope_entity_id,
            slot=slot,
            input_versions=input_versions,
            intent_snapshot=intent_snapshot,
            context_payload=context_payload,
        ).as_json()
        turn, created = await self._turns.create_or_get(
            project=project,
            actor=actor,
            scope_type=scope_type,
            scope_entity_id=scope_entity_id,
            request_key=request_key,
            context_snapshot=context_snapshot,
            input_versions=input_versions,
            intent_snapshot=intent_snapshot,
            max_steps=4,
            allow_rejected_context_retry=allow_rejected_context_retry,
        )
        if source_thread_id is not None:
            if turn.actor_id != actor.id or turn.thread_id not in {None, source_thread_id}:
                raise ConflictError(
                    "Director request belongs to a different conversation",
                    details={"code": "DIRECTOR_REQUEST_KEY_REUSED"},
                )
            if created:
                turn.thread_id = source_thread_id
        context_fingerprint = turn.context_hash
        first_worker_dispatch = (
            claimed_research_turn_id == turn.id
            and turn.scope_type == RESEARCH_SCOPE
            and turn.status == "thinking"
            and turn.transport_status == "created"
            and turn.wait_reason == "director_analysis"
            and turn.step_count == 1
            and not await InvocationService(self._session).list_for_turn(
                project_id=project.id, turn_id=turn.id
            )
        )
        if not created and not first_worker_dispatch:
            restored = await self._lifecycle._restore_existing(
                turn=turn,
                context_hash=context_fingerprint,
                output_type=output_type,
            )
            if restored is not None:
                return restored
        elif created:
            await self._turns.claim(
                project_id=project.id,
                turn_id=turn.id,
                expected_revision=turn.revision,
            )

        runtime_registry = self._registry
        runtime_text_model = self._text_model
        resolver = ModelBindingResolver(
            self._session,
            None if self._workspace_dynamic else runtime_registry,
        )
        try:
            resolved, runtime_registry = await resolver.resolve_with_registry(
                workspace_id=project.workspace_id,
                project_id=project.id,
                slot=slot,
                capability=Capability.TEXT_GENERATE,
            )
            if self._workspace_dynamic:
                runtime_text_model = CapabilityTextModel(runtime_registry)
            model_resolution = _structured_text_resolution(
                slot, resolved, runtime_registry.get(resolved.model_id),
            )
        except Exception as exc:  # noqa: BLE001 - persist explicit resolution failure
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=("thinking",),
                target_status="failed",
                updates={
                    "model_resolution": {"slot": str(slot), "error_code": _error_code(exc)},
                    "transport_status": "failed",
                    "request_summary": {
                        "task": task_name,
                        "context_hash": context_fingerprint,
                        "max_steps": 4,
                    },
                    "response_summary": {"error_code": _error_code(exc)},
                    "wait_reason": "model_unavailable",
                    "last_error": _bounded_error(exc),
                },
            )
            await self._lifecycle._commit_and_restore_scope(turn)
            raise ValidationAppError(
                "Director text model is not configured or unavailable",
                details={
                    "code": "DIRECTOR_TEXT_MODEL_UNAVAILABLE",
                    "model_error_code": _error_code(exc),
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                },
            ) from exc

        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=("thinking",),
            target_status="thinking",
            updates={
                "model_resolution": model_resolution,
                "transport_status": "prepared",
                "request_summary": {
                    "task": task_name,
                    "slot": str(slot),
                    "context_hash": context_fingerprint,
                    "schema": output_type.__name__,
                    "max_steps": 4,
                },
                "wait_reason": "text_model",
            },
        )
        await self._lifecycle._commit_and_restore_scope(turn)

        schema = output_type.model_json_schema(mode="validation")
        primary_request = TextGenerateRequest(
            messages=[
                TextMessage(
                    role="system",
                    content=(
                        f"{system_instruction}\nReturn exactly one JSON object matching the "
                        "supplied schema. Never include SQL, code, credentials, URLs, "
                        "provider/runtime fields, media execution commands, or prose outside "
                        "the JSON object."
                    ),
                ),
                *[
                    TextMessage(
                        role="user",
                        content=canonical_json(
                            {
                                "task": task_name,
                                "context": context_snapshot,
                                "required_output_schema": schema,
                            }
                        ),
                    )
                ],
            ],
            temperature=0.2,
            max_tokens=TextContextContract.model_validate(
                model_resolution.get("text_context_budget") or {}
            ).reserved_output_tokens,
            response_format=_response_format(output_type, task_name),
            native_options=dict(resolved.native_options),
        )
        attempts: list[dict[str, object]] = []
        schema_repair_count = 0
        try:
            first = await self._dispatch(
                request=primary_request,
                project=project,
                actor=actor,
                turn=turn,
                slot=slot,
                model_id=resolved.model_id,
                text_model=runtime_text_model,
                purpose="primary",
                output_type=output_type,
                check_sources=check_sources,
            )
            first_text = self._lifecycle._record_attempt(attempts, result=first, purpose="primary")
            self._lifecycle._require_success(first, turn=turn, attempts=attempts)
            try:
                value = _parse_output(first_text, output_type)
            except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as first_error:
                if turn.scope_type == RESEARCH_SCOPE:
                    raise ValidationAppError(
                        "研究分析已用完本次预览的一次调用",
                        details={"code": "INVALID_DIRECTOR_TEXT_OUTPUT"},
                    ) from first_error
                schema_repair_count = 1
                repair_request = TextGenerateRequest(
                    messages=[
                        TextMessage(
                            role="system",
                            content=(
                                "Repair the invalid model output once. Return exactly one JSON "
                                "object matching the supplied schema, with no prose and no "
                                "execution fields."
                            ),
                        ),
                        *[
                            TextMessage(
                                role="user",
                                content=canonical_json(
                                    {
                                        "task": task_name,
                                        "original_context": context_snapshot,
                                        "invalid_output": first_text[:20000],
                                        "validation_error": str(first_error)[:4000],
                                        "required_output_schema": schema,
                                    }
                                ),
                            )
                        ],
                    ],
                    temperature=0,
                    max_tokens=TextContextContract.model_validate(
                        model_resolution.get("text_context_budget") or {}
                    ).reserved_output_tokens,
                    response_format=_response_format(output_type, f"{task_name}_repair"),
                    native_options=dict(resolved.native_options),
                )
                repaired = await self._dispatch(
                    request=repair_request,
                    project=project,
                    actor=actor,
                    turn=turn,
                    slot=slot,
                    model_id=resolved.model_id,
                    text_model=runtime_text_model,
                    purpose="schema_repair",
                    output_type=output_type,
                    check_sources=check_sources,
                )
                repaired_text = self._lifecycle._record_attempt(
                    attempts, result=repaired, purpose="schema_repair"
                )
                self._lifecycle._require_success(repaired, turn=turn, attempts=attempts)
                try:
                    value = _parse_output(repaired_text, output_type)
                except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                    raise ValidationAppError(
                        "Director text output failed structured validation after one repair",
                        details={"code": "INVALID_DIRECTOR_TEXT_OUTPUT", "manual_ok": True},
                    ) from exc
        except Exception as exc:  # noqa: BLE001 - turn evidence must survive every failure
            await self._lifecycle._fail_turn(
                turn=turn,
                attempts=attempts,
                exc=exc,
                schema_repair_count=schema_repair_count,
            )
            code = _error_code(exc)
            if isinstance(exc, ValidationAppError) and (
                code in {
                    "DIRECTOR_TEXT_CALL_FAILED",
                    "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "INVALID_DIRECTOR_TEXT_OUTPUT",
                    "CONTEXT_SOURCE_UNPROVEN",
                }
                or (
                    code in TEXT_CONTEXT_BUDGET_ERRORS
                    and exc.details.get("generation_submitted") is False
                )
                or code.startswith(("EGRESS_", "SOURCE_USE_"))
            ):
                exc.details.setdefault("turn_id", str(turn.id))
                raise
            if code.startswith("MODEL_PROFILE_"):
                raise ValidationAppError(
                    "Director text model is not configured or unavailable",
                    details={
                        "code": "DIRECTOR_TEXT_MODEL_UNAVAILABLE",
                        "model_error_code": code,
                        "manual_ok": True,
                        "turn_id": str(turn.id),
                    },
                ) from exc
            raise ValidationAppError(
                "Director text generation failed",
                details={
                    "code": "DIRECTOR_TEXT_CALL_FAILED",
                    "transport_error_code": code,
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                },
            ) from exc

        return await self._lifecycle._persist_verified_result(
            turn=turn,
            value=value,
            attempts=attempts,
            schema_repair_count=schema_repair_count,
            turn_created=created,
        )


    async def _dispatch(
        self,
        *,
        request: TextGenerateRequest,
        project: Project,
        actor: User,
        turn: DirectorTurn,
        slot: ModelSlot,
        model_id: str,
        text_model: TextModelPort,
        purpose: str,
        output_type: type[BaseModel],
        check_sources: DirectorTextSourceCheck | None = None,
    ) -> ProviderCreateResult:
        # Admission happens before any journal start or provider call: a refused
        # policy must produce zero outbound requests, not a compensated failure.
        if check_sources is not None:
            await self._lock_source_checked_text(project=project, turn=turn, slot=slot)
        if turn.scope_type == RESEARCH_SCOPE:
            from app.director.business_flows import RESEARCH_IMPORT_V1
            from app.director.fixed_file_flows import confirmed_file_flow_for_request, lock_file_run

            research = ResearchRequest.from_turn(turn)
            # Use the actual resolved sender, never a purpose or route supplied by the client.
            await self._session.scalar(
                select(Project.id).where(Project.id == project.id).with_for_update()
            )
            flow = await confirmed_file_flow_for_request(
                self._session, project_id=project.id, definition=RESEARCH_IMPORT_V1,
                request_key=turn.request_key,
            )
            if flow is not None:
                from app.director.goal_limits import require_agent_goal_capacity

                run = await lock_file_run(self._session, flow)
                if run.desired_state != "run" or run.current_plan_id != flow.plan_id:
                    raise ValidationAppError(
                        "研究目标已暂停、取消或替换",
                        details={"code": "RESEARCH_GOAL_INACTIVE"},
                    )
                await require_agent_goal_capacity(self._session, turn, category="model")
            if profile_id := research.model_identity.get("profile_id"):
                await lock_text_profile(
                    self._session,
                    workspace_id=project.workspace_id,
                    profile_id=UUID(str(profile_id)),
                )
            actual = await research_model_identity(
                self._session, project.workspace_id, dict(turn.model_resolution)
            )
            current = await resolve_agent_text_model(self._session, project=project)
            selected = await research_model_identity(
                self._session, project.workspace_id, current.resolution
            )
            if selected != actual or actual != research.model_identity or purpose != "primary":
                raise ValidationAppError(
                    "研究模型或调用范围已改变", details={"code": "RESEARCH_SEND_BASIS_CHANGED"}
                )
            admission = await research.authorize(self._session, project, actor)
        else:
            decision = await director_egress_decision(
                self._session,
                project=project,
                resolution=dict(turn.model_resolution),
            )
            if not decision.allowed:
                raise ValidationAppError(
                    "项目外发策略不允许本次文本外发", details={"code": decision.reason_code}
                )
            admission = decision.evidence()
        journal = InvocationService(self._session)
        snapshot = {
            **request.model_dump(mode="json"),
            "egress_admission": admission,
        }
        proof = await check_sources(self._session, turn) if check_sources is not None else None
        source_history: dict[str, object] = {}
        if proof is not None:
            raw_history = turn.response_summary.get("source_admissions")
            source_history = dict(raw_history) if isinstance(raw_history, dict) else {}
            primary = source_history.get("primary")
            destination = {
                "revision_id": admission.get("destination_revision_id"),
                "processing_location": admission.get("processing_location"),
            }
            if purpose != "primary" and (
                not isinstance(primary, dict)
                or primary.get("formal_reads") != proof.formal_reads
                or primary.get("destination") != destination
                or turn.response_summary.get(PLAN_SOURCE_BASIS) != proof.basis
            ):
                raise ValidationAppError(
                    "The original Story sources or text destination changed before repair",
                    details={"code": "SOURCE_USE_CONTEXT_CHANGED"},
                )
            source_history[purpose] = {
                "formal_reads": proof.formal_reads, "admissions": proof.admissions,
                "destination": destination,
            }
            snapshot.update({
                PLAN_SOURCE_BASIS: proof.basis,
                "source_admissions": proof.admissions,
                "formal_source_reads": proof.formal_reads,
            })
        budget = TextContextContract.model_validate(
            turn.model_resolution.get("text_context_budget") or {},
        )
        if budget.mode == "strict":
            previous = await self._session.scalar(select(DirectorInvocation).where(
                DirectorInvocation.project_id == project.id,
                DirectorInvocation.turn_id == turn.id,
                DirectorInvocation.invocation_key == f"text:{purpose}:1",
            ))
            if previous is not None and previous.status != "prepared":
                if "context_budget" in previous.request_snapshot:
                    snapshot["context_budget"] = previous.request_snapshot["context_budget"]
            elif request.context_budget_receipt is None:
                # Source/destination admission above covers this read-only external
                # render too. Repeat it after counting, before generation start.
                await self._session.commit()
                try:
                    request.context_budget_receipt = await preflight_text_context(
                        text_model, request=request, model_id=model_id,
                    )
                finally:
                    await select_access_scope(
                        self._session, user_id=actor.id, workspace_id=project.workspace_id,
                        project_id=turn.project_id,
                    )
                return await self._dispatch(
                    request=request, project=project, actor=actor, turn=turn, slot=slot,
                    model_id=model_id, text_model=text_model, purpose=purpose,
                    output_type=output_type, check_sources=check_sources,
                )
            else:
                snapshot["context_budget"] = request.context_budget_receipt.model_dump(mode="json")
        invocation = await journal.prepare(
            project_id=project.id,
            turn_id=turn.id,
            invocation_key=f"text:{purpose}:1",
            step_key=f"text:{purpose}",
            attempt=1,
            model_resolution=dict(turn.model_resolution),
            request_snapshot=snapshot,
            output_schema=output_type.model_json_schema(mode="validation"),
            intent_version=content_hash(turn.intent_snapshot),
        )
        invocation_id = invocation.id
        started = await journal.start(project_id=project.id, invocation_id=invocation_id)
        if started and proof is not None:
            turn.response_summary = {
                **turn.response_summary,
                PLAN_SOURCE_BASIS: proof.basis,
                "source_admissions": source_history,
            }
        # Persist the submission marker and release admission locks before network I/O.
        await self._session.commit()
        if not started:
            await select_access_scope(
                self._session, user_id=turn.actor_id, workspace_id=turn.workspace_id,
                project_id=turn.project_id,
            )
            saved = await journal.get(project_id=project.id, invocation_id=invocation_id)
            if saved.status == "completed":
                metadata = dict(saved.response_summary)
                metadata["text"] = canonical_json(saved.validated_output)
                metadata["usage"] = saved.token_usage
                metadata["litellm_response_cost"] = (
                    str(saved.reported_cost) if saved.reported_cost is not None else None
                )
                await self._lifecycle._commit_and_restore_scope(turn)
                return ProviderCreateResult(
                    status=GenerationStatus.SUCCEEDED, provider_metadata=metadata
                )
            await self._lifecycle._commit_and_restore_scope(turn)
            return ProviderCreateResult(
                status=(
                    GenerationStatus.FAILED
                    if saved.status == "failed"
                    else GenerationStatus.SUBMIT_UNKNOWN
                ),
                provider_metadata={"error_code": saved.error_code},
            )
        try:
            try:
                result = await text_model.generate(
                    request=request,
                    model_id=model_id,
                    context=ExecutionContext(
                        trace_id=str(turn.id),
                        operation_id=f"director-invocation:{invocation_id}",
                        project_id=str(project.id),
                        workspace_id=str(project.workspace_id),
                        user_id=str(actor.id),
                        idempotency_key=f"director-invocation:{invocation_id}",
                    ),
                )
            finally:
                # If restoration itself fails, the committed start marker remains
                # recoverable; it must never be turned into permission to resend.
                await select_access_scope(
                    self._session, user_id=turn.actor_id, workspace_id=turn.workspace_id,
                    project_id=turn.project_id,
                )
        except asyncio.CancelledError:
            # The durable start marker predates the network call. Cancellation
            # cannot establish non-submission and must not make it replayable.
            await journal.mark_unknown(project_id=project.id, invocation_id=invocation_id)
            await self._session.commit()
            raise
        except ValidationAppError as exc:
            # Typed validation/configuration failures happen before a Provider
            # submission and are therefore safe, known failures.
            await journal.record_failure(
                project_id=project.id,
                invocation_id=invocation_id,
                error_code=_error_code(exc),
            )
            await self._lifecycle._commit_and_restore_scope(turn)
            raise
        except Exception as exc:
            # A thrown transport error cannot prove that the upstream saw no request.
            await journal.mark_unknown(project_id=project.id, invocation_id=invocation_id)
            await self._lifecycle._commit_and_restore_scope(turn)
            raise ValidationAppError(
                "Director text submission result is unknown; no automatic retry was made",
                details={
                    "code": "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "transport_error_code": _error_code(exc),
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                },
            ) from exc
        evidence: list[dict[str, object]] = []
        text = self._lifecycle._record_attempt(evidence, result=result, purpose=purpose)
        cost, cost_status = _reported_cost(evidence)
        if result.status == GenerationStatus.SUBMIT_UNKNOWN:
            await journal.mark_unknown(project_id=project.id, invocation_id=invocation_id)
        elif result.status != GenerationStatus.SUCCEEDED:
            await journal.record_failure(
                project_id=project.id,
                invocation_id=invocation_id,
                error_code=str(result.provider_metadata.get("error_code") or "MODEL_CALL_FAILED"),
            )
        else:
            try:
                value = _parse_output(text, output_type)
            except (json.JSONDecodeError, ValidationError, TypeError, ValueError):
                await journal.record_failure(
                    project_id=project.id,
                    invocation_id=invocation_id,
                    error_code="INVALID_DIRECTOR_TEXT_OUTPUT",
                )
            else:
                await journal.complete(
                    project_id=project.id,
                    invocation_id=invocation_id,
                    output=value,
                    token_usage=_aggregate_usage(evidence),
                    reported_cost=cost,
                )
        invocation = await journal.get(project_id=project.id, invocation_id=invocation_id)
        invocation.token_usage = _aggregate_usage(evidence)
        invocation.reported_cost = cost
        invocation.cost_status = cost_status
        invocation.response_summary = {
            "request_id": evidence[0]["provider_request_id"],
            "litellm_model_name": evidence[0]["actual_model"],
            "output_text_hash": evidence[0]["output_text_hash"],
            "df_proxy_transport_attempts": evidence[0].get("df_proxy_transport_attempts"),
            "df_proxy_failure_phase": evidence[0].get("df_proxy_failure_phase"),
        }
        await self._lifecycle._commit_and_restore_scope(turn)
        return result


    async def _lock_source_checked_text(
        self, *, project: Project, turn: DirectorTurn, slot: ModelSlot,
    ) -> None:
        # Hold the common write fence before locking the resolved sender and source records.
        current_project = await self._session.scalar(
            select(Project).where(Project.id == project.id).with_for_update()
            .execution_options(populate_existing=True)
        )
        await self._session.refresh(turn, with_for_update=True)
        if (
            current_project is None or current_project.deleted_at is not None
            or turn.status != "thinking"
        ):
            raise ValidationAppError(
                "The Story request is no longer active",
                details={"code": "SOURCE_USE_CONTEXT_CHANGED"},
            )
        if profile_id := turn.model_resolution.get("profile_id"):
            await lock_text_profile(
                self._session, workspace_id=project.workspace_id, profile_id=UUID(str(profile_id)),
            )
        resolver = ModelBindingResolver(
            self._session, None if self._workspace_dynamic else self._registry,
        )
        resolved, registry = await resolver.resolve_with_registry(
            workspace_id=project.workspace_id, project_id=project.id,
            slot=slot, capability=Capability.TEXT_GENERATE,
        )
        if _structured_text_resolution(slot, resolved, registry.get(resolved.model_id)) != (
            turn.model_resolution
        ):
            raise ValidationAppError(
                "The resolved Story model changed after the request began",
                details={"code": "SOURCE_USE_TEXT_BINDING_CHANGED"},
            )


    async def mark_awaiting_user(
        self,
        turn: DirectorTurn,
        *,
        proposal_id: UUID | None = None,
        allow_rejected_context_retry: bool = False,
    ) -> None:
        return await self._lifecycle.mark_awaiting_user(
            turn,
            proposal_id=proposal_id,
            allow_rejected_context_retry=allow_rejected_context_retry,
        )

    async def mark_stale(self, turn: DirectorTurn, *, reason: str) -> None:
        return await self._lifecycle.mark_stale(turn, reason=reason)

    async def mark_failed(
        self,
        turn: DirectorTurn,
        *,
        reason: str,
        wait_reason: str = "output_invalid",
    ) -> None:
        return await self._lifecycle.mark_failed(
            turn, reason=reason, wait_reason=wait_reason,
        )


__all__ = [
    "DirectorInvocationEvidence",
    "DirectorTextRuntimeAdapter",
    "DirectorTextSourceAdmission",
    "DirectorTextSourceCheck",
    "PreparedAgentTextRequest",
    "ResolvedAgentTextModel",
    "StructuredDirectorTextResult",
    "agent_binding_supports_images",
    "agent_chat_messages",
    "canonical_json",
    "content_hash",
    "director_egress_decision",
    "preflight_text_context",
    "research_model_identity",
    "resolve_agent_text_model",
]