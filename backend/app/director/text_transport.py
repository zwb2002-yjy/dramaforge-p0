"""Structured, auditable text-model bridge for bounded Director turns."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretBytes, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_admission import AdmissionDecision, EgressAdmission
from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.contracts.agent import AgentMessage, AgentModelResponse
from app.director.answer_stream import AnswerDeltaDecoder
from app.director.context_builder import DirectorContextBuilder
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.research_request import RESEARCH_SCOPE, ResearchRequest
from app.director.text_model import CapabilityTextModel, TextModelPort
from app.director.turn_models import DirectorTurn
from app.director.turn_service import ACTIVE_TURN_STATUSES, DirectorTurnService
from app.providers.capabilities import Capability
from app.providers.contracts.common import (
    ExecutionContext,
    GenerationStatus,
    ProviderCreateResult,
    TextDelta,
)
from app.providers.contracts.text import (
    TEXT_CONTEXT_BUDGET_ERRORS,
    TextContextBudgetReceipt,
    TextContextContract,
    TextGenerateRequest,
    TextMessage,
)
from app.providers.model_profiles.resolver import (
    ModelBindingResolver,
    lock_text_profile,
    resolve_text_destination,
)
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry, RegisteredModel
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import PLAN_SOURCE_BASIS


def agent_binding_supports_images(resolution: dict[str, object]) -> bool:
    capabilities = resolution.get("text_capabilities")
    return isinstance(capabilities, dict) and capabilities.get("image_input") is True


async def director_egress_decision(
    session: AsyncSession, *, project: Project, resolution: dict[str, object],
    vision: bool = False,
) -> AdmissionDecision:
    """Order the durable submission marker against policy writes, including the first one."""
    await session.scalar(
        select(Project.id).where(Project.id == project.id).with_for_update(read=True)
    )
    target = await resolve_text_destination(
        session, workspace_id=project.workspace_id, resolution=resolution
    )
    if vision and (
        target is None or target.processing_location not in {"local", "external"}
        or not {"director_text", "vision_input"}.issubset(target.purposes)
    ):
        raise ValidationAppError("此模型尚未登记可处理图片的目的地",
                                 details={"code": "VISION_DESTINATION_REQUIRED"})
    return await EgressAdmission(session).decide(
        project, purpose="director_text", destination_id=target.id if target else None,
        required_purposes=["director_text", "vision_input"] if vision else None,
        processing_location=target.processing_location if target else "unknown",
    )


async def preflight_text_context(
    text_model: TextModelPort, *, request: TextGenerateRequest, model_id: str,
) -> TextContextBudgetReceipt:
    check = getattr(text_model, "preflight_context", None)
    if not callable(check):
        raise ValidationAppError("模型未提供可核验的窗口预检", details={
            "code": "DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "generation_submitted": False,
        })
    return TextContextBudgetReceipt.model_validate(await check(request=request, model_id=model_id))


@dataclass
class PreparedAgentTextRequest:
    """Director-owned handle to the one provider request prepared by this bridge."""

    payload: TextGenerateRequest
    bind_media_identity: bool = False

    @property
    def context_budget_receipt(self) -> TextContextBudgetReceipt | None:
        return self.payload.context_budget_receipt

    @context_budget_receipt.setter
    def context_budget_receipt(self, receipt: TextContextBudgetReceipt) -> None:
        self.payload.context_budget_receipt = receipt

    def model_dump(self) -> dict[str, object]:
        return self.payload.model_dump()

    def wire_identity(self) -> str:
        """Canonical digest of the outgoing wire content; the receipt is excluded.

        A strict window counts one exact request, so a pass that rebuilds the
        request from durable facts must prove it rebuilt the *same* wire before
        reusing that counted receipt. This declared identity — not an ad-hoc
        whole-object comparison — is what equals, and it can be recorded in
        durable facts alongside the projection hash.
        """
        wire = self.payload.model_dump()
        if self.bind_media_identity:
            wire["media_parts"] = {
                str(index): [hashlib.sha256(part.get_secret_value()).hexdigest()
                             for part in message.media_parts]
                for index, message in enumerate(self.payload.messages) if message.media_parts
            }
        if self.payload.estimate_context:
            wire["estimate_context"] = True
        return hashlib.sha256(json.dumps(
            wire, sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False,
        ).encode()).hexdigest()


@dataclass(frozen=True)
class ResolvedAgentTextModel:
    """A frozen, session-free text binding; no media dispatch surface."""

    model_id: str
    resolution: dict[str, object]
    text_model: TextModelPort
    native_options: dict[str, object]

    @property
    def context_budget(self) -> TextContextContract:
        return TextContextContract.model_validate(self.resolution.get("text_context_budget") or {})

    async def validate_current(self, session: AsyncSession, *, project: Project) -> None:
        current = await resolve_agent_text_model(session, project=project)
        if current.resolution != self.resolution:
            raise ConflictError(
                "The selected text model or connection revision changed",
                details={"code": "DIRECTOR_AGENT_MODEL_STALE"},
            )

    def prepare_request(
        self, *, messages: list[AgentMessage], tools: list[dict[str, object]],
        images: tuple[bytes, ...] = (), estimate_context: bool = False,
        current_user_groups: int = 1,
        history_images: dict[UUID, tuple[bytes, ...]] | None = None,
    ) -> PreparedAgentTextRequest:
        wire = agent_chat_messages(messages)
        if images:
            users = [message for message in wire if message.role == "user"]
            if not 1 <= current_user_groups <= len(users):
                raise ValidationAppError("缺少本轮用户消息")
            users[-current_user_groups].media_parts = [SecretBytes(png) for png in images]
        replayed = False
        if history_images:
            for message, target in zip(messages, wire, strict=True):
                origin = message.history_vision_turn_id
                if origin is not None and origin in history_images:
                    target.media_parts = [SecretBytes(png) for png in history_images[origin]]
                    replayed = True
        return PreparedAgentTextRequest(TextGenerateRequest(
            messages=wire, tools=tools, tool_choice="auto" if tools else None,
            parallel_tool_calls=False if tools else None,
            max_tokens=self.context_budget.reserved_output_tokens,
            native_options=self.native_options,
            estimate_context=estimate_context,
        ), bind_media_identity=replayed)

    async def preflight_context(
        self, request: PreparedAgentTextRequest,
    ) -> TextContextBudgetReceipt:
        return await preflight_text_context(
            self.text_model, request=request.payload, model_id=self.model_id,
        )

    async def generate(
        self, *, messages: list[AgentMessage], tools: list[dict[str, object]],
        project_id: UUID, workspace_id: UUID, actor_id: UUID,
        turn_id: UUID, invocation_id: UUID, images: tuple[bytes, ...] = (),
        prepared_request: PreparedAgentTextRequest | None = None,
        on_answer_delta: TextDelta | None = None,
    ) -> AgentModelResponse:
        context = ExecutionContext(
            trace_id=str(turn_id), operation_id=f"director-invocation:{invocation_id}",
            project_id=str(project_id), workspace_id=str(workspace_id),
            user_id=str(actor_id), idempotency_key=f"director-invocation:{invocation_id}",
        )
        if on_answer_delta is not None:
            decoder = AnswerDeltaDecoder()

            async def receive(fragment: str) -> None:
                answer = decoder.feed(fragment)
                if answer:
                    await on_answer_delta(answer)

            context.with_text_delta(receive)
        result = await self.text_model.generate(
            request=(prepared_request or self.prepare_request(
                messages=messages, tools=tools, images=images,
            )).payload,
            model_id=self.model_id,
            context=context,
        )
        if result.status != GenerationStatus.SUCCEEDED:
            raise ValidationAppError(
                "Director Agent text request did not complete",
                details={"code": (
                    "DIRECTOR_AGENT_MODEL_UNKNOWN"
                    if result.status == GenerationStatus.SUBMIT_UNKNOWN
                    else "DIRECTOR_AGENT_MODEL_FAILED"
                ), "provider_code": result.provider_metadata.get("error_code")},
            )
        metadata = result.provider_metadata
        reported_cost, _ = _reported_cost([
            {"provider_cost": metadata.get("litellm_response_cost")},
        ])
        if reported_cost is not None and (not reported_cost.is_finite() or reported_cost < 0):
            reported_cost = None
        return AgentModelResponse.model_validate({
            "text": metadata.get("text") or "",
            "tool_calls": metadata.get("tool_calls") or [],
            "usage": metadata.get("usage") or {},
            "reported_cost": reported_cost,
            "stop_reason": metadata.get("stop_reason"),
        })


def agent_chat_messages(messages: list[AgentMessage]) -> list[TextMessage]:
    wire = []
    for message in messages:
        value = message.model_dump(
            exclude={"tool_calls", "history_vision_turn_id"}, exclude_none=True,
        )
        if message.tool_calls:
            value["tool_calls"] = [{
                "id": call.call_id, "type": "function",
                "function": {"name": call.name, "arguments": canonical_json(call.arguments)},
            } for call in message.tool_calls]
        wire.append(TextMessage.model_validate(value))
    return wire


async def resolve_agent_text_model(
    session: AsyncSession, *, project: Project,
) -> ResolvedAgentTextModel:
    """Require an explicitly selected tools contract, never infer from a model name."""
    resolved, registry = await ModelBindingResolver(session).resolve_with_registry(
        workspace_id=project.workspace_id, project_id=project.id,
        slot=ModelSlot.PLANNING_SCRIPT, capability=Capability.TEXT_GENERATE,
    )
    registered = registry.get(resolved.model_id)
    capabilities = registered.manifest.metadata.get("text_capabilities", {})
    if (registered.adapter is None or not isinstance(capabilities, dict)
            or capabilities.get("tool_calling") is not True
            or capabilities.get("tool_results") is not True):
        raise ValidationAppError(
            "Select a text connection with an explicit chat_tools_v1 contract",
            details={"code": "DIRECTOR_AGENT_TOOLS_UNAVAILABLE"},
        )
    resolution: dict[str, object] = {
        "model_id": resolved.model_id, "slot": str(ModelSlot.PLANNING_SCRIPT),
        "profile_id": str(resolved.profile_id) if resolved.profile_id else None,
        "profile_version": resolved.profile_version,
        "manifest_version": registered.manifest.manifest_version,
        "gateway_reference": registered.manifest.metadata.get("gateway_reference", {}),
        "connection_revision_id": registered.manifest.metadata.get("connection_revision_id"),
        "credential_revision_id": registered.manifest.metadata.get("credential_revision_id"),
        "text_capabilities": capabilities,
        **({"text_context_budget": registered.manifest.metadata["text_context_budget"]}
           if "text_context_budget" in registered.manifest.metadata else {}),
        "native_options": dict(resolved.native_options),
    }
    return ResolvedAgentTextModel(
        model_id=resolved.model_id, resolution=resolution,
        text_model=CapabilityTextModel(registry), native_options=dict(resolved.native_options),
    )


async def research_model_identity(
    session: AsyncSession,
    workspace_id: UUID,
    resolution: dict[str, object],
) -> dict[str, object]:
    """Fingerprint the resolved route without putting provider configuration in the public DTO."""
    destination = await resolve_text_destination(
        session, workspace_id=workspace_id, resolution=resolution
    )
    identity = {
        key: resolution.get(key)
        for key in (
            "model_id",
            "profile_id",
            "profile_version",
            "manifest_version",
            "connection_revision_id",
            "credential_revision_id",
        )
    }
    return {
        **identity,
        "destination_revision_id": str(destination.id) if destination else None,
        "processing_location": destination.processing_location if destination else "unknown",
        "execution_hash": content_hash(
            [resolution.get("gateway_reference") or {}, resolution.get("native_options") or {}]
        ),
    }


class DirectorInvocationEvidence(BaseModel):
    """Safe identity returned with a proposal; no credential or raw wire data."""

    model_config = ConfigDict(extra="forbid")

    turn_id: UUID
    request_key: str
    context_hash: str = Field(min_length=64, max_length=64)
    output_hash: str = Field(min_length=64, max_length=64)
    slot: ModelSlot
    model_id: str
    model_binding_ref: str
    actual_model: str | None = None
    transport_status: Literal["succeeded"] = "succeeded"
    token_usage: dict[str, object] = Field(default_factory=dict)
    reported_cost: str | None = None
    cost_status: Literal["unknown", "reported"]
    currency: str = "USD"
    schema_repair_count: int = Field(ge=0, le=1)


@dataclass(frozen=True)
class StructuredDirectorTextResult[OutputT: BaseModel]:
    value: OutputT
    turn: DirectorTurn
    evidence: DirectorInvocationEvidence
    turn_created: bool


@dataclass(frozen=True)
class DirectorTextSourceAdmission:
    basis: dict[str, object]
    admissions: list[dict[str, object]]
    formal_reads: list[dict[str, object]]


type DirectorTextSourceCheck = Callable[
    [AsyncSession, DirectorTurn], Awaitable[DirectorTextSourceAdmission]
]


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _safe_json(value: object) -> object:
    """Coerce allowlisted provider metadata into JSON values without secrets."""

    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _safe_json(nested) for key, nested in value.items()}
    if isinstance(value, list | tuple):
        return [_safe_json(nested) for nested in value]
    return str(value)


def _error_code(exc: Exception) -> str:
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details.get("code"):
        return str(details["code"])
    return type(exc).__name__


def _bounded_error(exc: Exception) -> str:
    return f"{_error_code(exc)}: {str(exc)}"[:2000]


def _model_binding_ref(*, slot: ModelSlot, resolved: object) -> str:
    profile_id = getattr(resolved, "profile_id", None)
    profile_version = getattr(resolved, "profile_version", None)
    model_id = str(getattr(resolved, "model_id", ""))
    if profile_id is not None:
        return f"production-model-profile:{profile_id}@{profile_version}:{slot}"
    return f"{getattr(resolved, 'source', 'unknown')}:{model_id}:{slot}"


class _TextBindingFacts(Protocol):
    @property
    def source(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def profile_id(self) -> UUID | None: ...

    @property
    def profile_version(self) -> int | None: ...

    @property
    def native_options(self) -> Mapping[str, object]: ...


def _structured_text_resolution(
    slot: ModelSlot, resolved: _TextBindingFacts, registered: RegisteredModel,
) -> dict[str, object]:
    if registered.adapter is None:
        raise ValidationAppError(
            "Selected text model is a read-only contract",
            details={"code": "DIRECTOR_TEXT_MODEL_UNAVAILABLE"},
        )
    metadata = registered.manifest.metadata
    backend = metadata.get("backend")
    return {
        "slot": str(slot),
        "source": resolved.source,
        "model_id": resolved.model_id,
        "profile_id": str(resolved.profile_id) if resolved.profile_id else None,
        "profile_version": resolved.profile_version,
        "model_binding_ref": _model_binding_ref(slot=slot, resolved=resolved),
        "connection_revision_id": metadata.get("connection_revision_id"),
        "credential_revision_id": metadata.get("credential_revision_id"),
        "provider_id": registered.adapter.provider_id,
        "manifest_version": registered.manifest.manifest_version,
        "backend": _safe_json(backend) if isinstance(backend, dict) else {},
        "gateway_reference": _safe_json(metadata.get("gateway_reference", {})),
        **({"text_context_budget": _safe_json(metadata["text_context_budget"])}
           if "text_context_budget" in metadata else {}),
        "native_options": _safe_json(resolved.native_options),
    }


def _turn_source_evidence(turn: DirectorTurn) -> dict[str, object]:
    return {
        field: turn.response_summary[field]
        for field in (PLAN_SOURCE_BASIS, "source_admissions")
        if field in turn.response_summary
    }


def _response_format(output_type: type[BaseModel], task_name: str) -> dict[str, object]:
    schema_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", task_name).strip("_")[:64]
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name or "director_result",
            "strict": True,
            "schema": output_type.model_json_schema(mode="validation"),
        },
    }


def _parse_output[OutputT: BaseModel](text: str, output_type: type[OutputT]) -> OutputT:
    value = json.loads(text)
    try:
        return output_type.model_validate(value)
    except ValidationError:
        # Some OpenAI-compatible structured-output bridges serialize the
        # schema value as the sole string argument of a synthetic tool call.
        # Normalize only that exact transport wrapper, then keep the business
        # model's strict validation as the authority. Extra wrapper fields are
        # deliberately rejected instead of being silently discarded.
        if (
            isinstance(value, dict)
            and set(value) == {"parameter"}
            and isinstance(value["parameter"], str)
        ):
            unwrapped = json.loads(value["parameter"])
            return output_type.model_validate(unwrapped)
        raise


def _aggregate_usage(attempts: list[dict[str, object]]) -> dict[str, object]:
    totals: dict[str, object] = {}
    for attempt in attempts:
        usage = attempt.get("usage")
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, int | float):
                continue
            current = totals.get(str(key), 0)
            totals[str(key)] = (current if isinstance(current, int | float) else 0) + value
    return totals


def _reported_cost(attempts: list[dict[str, object]]) -> tuple[Decimal | None, str]:
    if not attempts:
        return None, "unknown"
    costs: list[Decimal] = []
    for attempt in attempts:
        raw = attempt.get("provider_cost")
        if raw is None:
            return None, "unknown"
        try:
            costs.append(Decimal(str(raw)))
        except InvalidOperation:
            return None, "unknown"
    return sum(costs, start=Decimal("0")), "reported"


def _evidence_reported_cost(turn: DirectorTurn) -> str | None:
    raw_attempts = (turn.response_summary or {}).get("attempts")
    attempts = (
        [dict(item) for item in raw_attempts if isinstance(item, dict)]
        if isinstance(raw_attempts, list)
        else []
    )
    amount, status = _reported_cost(attempts)
    if status == "reported" and amount is not None:
        return str(amount)
    return str(turn.provider_cost) if turn.provider_cost is not None else None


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
            restored = await self._restore_existing(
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
            await self._commit_and_restore_scope(turn)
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
        await self._commit_and_restore_scope(turn)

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
            first_text = self._record_attempt(attempts, result=first, purpose="primary")
            self._require_success(first, turn=turn, attempts=attempts)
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
                repaired_text = self._record_attempt(
                    attempts, result=repaired, purpose="schema_repair"
                )
                self._require_success(repaired, turn=turn, attempts=attempts)
                try:
                    value = _parse_output(repaired_text, output_type)
                except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
                    raise ValidationAppError(
                        "Director text output failed structured validation after one repair",
                        details={"code": "INVALID_DIRECTOR_TEXT_OUTPUT", "manual_ok": True},
                    ) from exc
        except Exception as exc:  # noqa: BLE001 - turn evidence must survive every failure
            await self._fail_turn(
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

        return await self._persist_verified_result(
            turn=turn,
            value=value,
            attempts=attempts,
            schema_repair_count=schema_repair_count,
            turn_created=created,
        )

    async def _persist_verified_result[OutputT: BaseModel](
        self,
        *,
        turn: DirectorTurn,
        value: OutputT,
        attempts: list[dict[str, object]],
        schema_repair_count: int,
        turn_created: bool,
    ) -> StructuredDirectorTextResult[OutputT]:
        output_snapshot = value.model_dump(mode="json")
        output_fingerprint = content_hash(output_snapshot)
        provider_cost, cost_status = _reported_cost(attempts)
        actual_model = next(
            (
                str(attempt["actual_model"])
                for attempt in reversed(attempts)
                if attempt.get("actual_model")
            ),
            None,
        )
        request_id = next(
            (
                str(attempt["provider_request_id"])
                for attempt in attempts
                if attempt.get("provider_request_id")
            ),
            None,
        )
        evidence_patch: dict[str, object] = {
            "transport_record_id": request_id,
            "transport_status": "succeeded",
            "response_summary": {
                **_turn_source_evidence(turn),
                "output_hash": output_fingerprint,
                "actual_model": actual_model,
                "attempts": attempts,
            },
            "token_usage": _aggregate_usage(attempts),
            "provider_cost": provider_cost,
            "cost_status": cost_status,
            "output_hash": output_fingerprint,
            "output_snapshot": output_snapshot,
            "schema_repair_count": schema_repair_count,
            "wait_reason": "version_recheck",
        }
        try:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=("thinking",),
                target_status="thinking",
                updates=evidence_patch,
            )
        except ConflictError:
            # A concurrent user stop/manual edit wins the decision state, but
            # the already-returned model evidence is still recorded without
            # reviving the turn or applying its output.
            if turn.status not in {"cancelled", "stale"}:
                raise
            terminal_status = turn.status
            evidence_patch.pop("wait_reason", None)
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=(terminal_status,),
                target_status=terminal_status,
                updates=evidence_patch,
            )
            await self._commit_and_restore_scope(turn)
            raise ConflictError(
                "Director turn stopped while the text model was running",
                details={
                    "code": "DIRECTOR_TURN_STOPPED",
                    "turn_id": str(turn.id),
                    "status": terminal_status,
                },
            ) from None
        from app.director.runtime.control import DirectorRuntimeControlService
        from app.director.runtime.versions import WORKFLOW_V2, bound_state, engine_version

        binding = WORKFLOW_V2 if turn.runtime_execution_id is None else bound_state(turn)
        await DirectorRuntimeControlService(self._session).bind(
            project_id=turn.project_id,
            turn_id=turn.id,
            engine_version=engine_version(binding),
            state_schema_version=binding,
        )
        await self._commit_and_restore_scope(turn)
        return StructuredDirectorTextResult(
            value=value,
            turn=turn,
            evidence=self._evidence(turn),
            turn_created=turn_created,
        )

    async def mark_awaiting_user(
        self,
        turn: DirectorTurn,
        *,
        proposal_id: UUID | None = None,
        allow_rejected_context_retry: bool = False,
    ) -> None:
        if not allow_rejected_context_retry:
            try:
                await self._turns.assert_context_not_rejected(
                    project_id=turn.project_id,
                    context_hash=turn.context_hash,
                )
            except ConflictError:
                await self.mark_stale(turn, reason="The user rejected this suggestion context.")
                raise
        if turn.status == "awaiting_user" and (
            proposal_id is None or proposal_id == turn.proposal_id
        ):
            return
        updates: dict[str, object] = {"wait_reason": "proposal_decision"}
        if proposal_id is not None:
            updates["proposal_id"] = proposal_id
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=("thinking",),
            target_status="awaiting_user",
            updates=updates,
        )
        await self._commit_and_restore_scope(turn)

    async def mark_stale(self, turn: DirectorTurn, *, reason: str) -> None:
        if turn.status == "stale":
            return
        if turn.status not in ACTIVE_TURN_STATUSES:
            return
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=tuple(ACTIVE_TURN_STATUSES),
            target_status="stale",
            updates={"wait_reason": "context_changed", "last_error": reason},
        )
        await self._commit_and_restore_scope(turn)

    async def mark_failed(
        self,
        turn: DirectorTurn,
        *,
        reason: str,
        wait_reason: str = "output_invalid",
    ) -> None:
        if turn.status not in ACTIVE_TURN_STATUSES:
            return
        await self._turns.compare_and_set(
            turn=turn,
            expected_statuses=tuple(ACTIVE_TURN_STATUSES),
            target_status="failed",
            updates={"wait_reason": wait_reason, "last_error": reason},
        )
        await self._commit_and_restore_scope(turn)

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
                await self._commit_and_restore_scope(turn)
                return ProviderCreateResult(
                    status=GenerationStatus.SUCCEEDED, provider_metadata=metadata
                )
            await self._commit_and_restore_scope(turn)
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
            await self._commit_and_restore_scope(turn)
            raise
        except Exception as exc:
            # A thrown transport error cannot prove that the upstream saw no request.
            await journal.mark_unknown(project_id=project.id, invocation_id=invocation_id)
            await self._commit_and_restore_scope(turn)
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
        text = self._record_attempt(evidence, result=result, purpose=purpose)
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
        await self._commit_and_restore_scope(turn)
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

    async def _commit_and_restore_scope(self, turn: DirectorTurn) -> None:
        """Commit durable evidence and recheck the turn's project ownership."""

        await self._session.commit()
        await select_access_scope(
            self._session,
            user_id=turn.actor_id,
            workspace_id=turn.workspace_id,
            project_id=turn.project_id,
        )

    @staticmethod
    def _record_attempt(
        attempts: list[dict[str, object]],
        *,
        result: ProviderCreateResult,
        purpose: str,
    ) -> str:
        metadata = result.provider_metadata
        text = str(metadata.get("text") or "")
        provider_cost = metadata.get("litellm_response_cost")
        if provider_cost is None:
            provider_cost = metadata.get("litellm_response_cost_original")
        attempt: dict[str, object] = {
            "attempt_no": len(attempts) + 1,
            "purpose": purpose,
            "status": str(result.status),
            "provider_request_id": metadata.get("request_id"),
            # The pinned Proxy rewrites response.model to the requested alias.
            # Only its deployment-model header identifies the reported upstream.
            "actual_model": metadata.get("litellm_model_name"),
            "usage": _safe_json(metadata.get("usage") or {}),
            "provider_cost": _safe_json(provider_cost),
            "output_text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "error_code": metadata.get("error_code"),
            "df_proxy_transport_attempts": metadata.get("df_proxy_transport_attempts"),
            "df_proxy_failure_phase": metadata.get("df_proxy_failure_phase"),
        }
        attempts.append(attempt)
        return text

    @staticmethod
    def _require_success(
        result: ProviderCreateResult,
        *,
        turn: DirectorTurn,
        attempts: list[dict[str, object]],
    ) -> None:
        if result.status == GenerationStatus.SUCCEEDED:
            return
        metadata = result.provider_metadata
        if result.status == GenerationStatus.SUBMIT_UNKNOWN:
            raise ValidationAppError(
                "Director text submission result is unknown; no automatic retry was made",
                details={
                    "code": "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "attempts": len(attempts),
                },
            )
        raise ValidationAppError(
            "Director text model call failed",
            details={
                "code": "DIRECTOR_TEXT_CALL_FAILED",
                "provider_error_code": str(metadata.get("error_code") or "unknown"),
                "manual_ok": True,
                "turn_id": str(turn.id),
                "attempts": len(attempts),
            },
        )

    async def _fail_turn(
        self,
        *,
        turn: DirectorTurn,
        attempts: list[dict[str, object]],
        exc: Exception,
        schema_repair_count: int,
    ) -> None:
        provider_cost, cost_status = _reported_cost(attempts)
        transport_status = (
            "unknown_submission" if _error_code(exc) == "DIRECTOR_TEXT_CALL_UNKNOWN" else "failed"
        )
        evidence_patch: dict[str, object] = {
            "transport_status": transport_status,
            "response_summary": {
                **_turn_source_evidence(turn),
                "error_code": _error_code(exc),
                "attempts": attempts,
            },
            "token_usage": _aggregate_usage(attempts),
            "provider_cost": provider_cost,
            "cost_status": cost_status,
            "schema_repair_count": schema_repair_count,
        }
        if turn.status in {"cancelled", "stale"}:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=(turn.status,),
                target_status=turn.status,
                updates=evidence_patch,
            )
        else:
            await self._turns.compare_and_set(
                turn=turn,
                expected_statuses=("thinking",),
                target_status="failed",
                updates={
                    **evidence_patch,
                    "wait_reason": (
                        "model_result_unknown"
                        if transport_status == "unknown_submission"
                        else "model_failed"
                    ),
                    "last_error": _bounded_error(exc),
                },
            )
        await self._commit_and_restore_scope(turn)

    async def _restore_existing[OutputT: BaseModel](
        self,
        *,
        turn: DirectorTurn,
        context_hash: str,
        output_type: type[OutputT],
    ) -> StructuredDirectorTextResult[OutputT] | None:
        if turn.context_hash != context_hash:
            raise ConflictError(
                "Director request key was already used for different context",
                details={"code": "DIRECTOR_REQUEST_KEY_REUSED", "turn_id": str(turn.id)},
            )
        if turn.status == "stale":
            raise ConflictError(
                "Director turn is stale because its source context changed",
                details={"code": "DIRECTOR_TURN_STALE", "turn_id": str(turn.id)},
            )
        if turn.transport_status == "succeeded" and turn.output_hash:
            try:
                value = output_type.model_validate(turn.output_snapshot)
            except ValidationError as exc:
                raise ConflictError(
                    "Stored Director result no longer matches its schema",
                    details={"code": "DIRECTOR_TURN_RESULT_INVALID", "turn_id": str(turn.id)},
                ) from exc
            return StructuredDirectorTextResult(
                value=value,
                turn=turn,
                evidence=self._evidence(turn),
                turn_created=False,
            )
        if turn.status != "thinking":
            raise ConflictError(
                "Director request already exists without a reusable completed result",
                details={
                    "code": "DIRECTOR_TURN_NOT_REUSABLE",
                    "turn_id": str(turn.id),
                    "status": turn.status,
                    "transport_status": turn.transport_status,
                },
            )

        journal = InvocationService(self._session)
        invocations = await journal.list_for_turn(project_id=turn.project_id, turn_id=turn.id)
        if not invocations and turn.transport_status == "prepared":
            # No create has happened, but a persisted execution must not silently
            # rebind to another deployment/revision after a restart.
            raise ConflictError(
                "Prepared text execution requires an explicit rebuild and new request key",
                details={"code": "DIRECTOR_TEXT_REQUIRES_REVIEW", "turn_id": str(turn.id)},
            )
        completed = [row for row in invocations if row.status == "completed"]
        if completed:
            restored = completed[-1]
            try:
                value = output_type.model_validate(restored.validated_output)
            except ValidationError as exc:
                raise ConflictError(
                    "Stored Director invocation result no longer matches its schema",
                    details={
                        "code": "DIRECTOR_INVOCATION_RESULT_INVALID",
                        "turn_id": str(turn.id),
                        "invocation_id": str(restored.id),
                    },
                ) from exc
            attempts = [self._journal_attempt(row) for row in invocations]
            return await self._persist_verified_result(
                turn=turn,
                value=value,
                attempts=attempts,
                schema_repair_count=int(restored.invocation_key.startswith("text:schema_repair:")),
                turn_created=False,
            )

        uncertain = next(
            (
                row
                for row in invocations
                if row.status in {"submission_started", "unknown_submission"}
            ),
            None,
        )
        if uncertain is not None:
            if uncertain.status == "submission_started":
                await journal.mark_unknown(project_id=turn.project_id, invocation_id=uncertain.id)
            unknown_error = ValidationAppError(
                "Director text submission result is unknown; no automatic retry was made",
                details={
                    "code": "DIRECTOR_TEXT_CALL_UNKNOWN",
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "invocation_id": str(uncertain.id),
                },
            )
            await self._fail_turn(
                turn=turn,
                attempts=[self._journal_attempt(row) for row in invocations],
                exc=unknown_error,
                schema_repair_count=int(uncertain.invocation_key.startswith("text:schema_repair:")),
            )
            raise unknown_error

        failed = next((row for row in reversed(invocations) if row.status == "failed"), None)
        if failed is not None:
            failed_error = ValidationAppError(
                "Director text model call failed",
                details={
                    "code": (
                        "INVALID_DIRECTOR_TEXT_OUTPUT"
                        if failed.error_code == "INVALID_DIRECTOR_TEXT_OUTPUT"
                        else "DIRECTOR_TEXT_CALL_FAILED"
                    ),
                    "provider_error_code": failed.error_code,
                    "manual_ok": True,
                    "turn_id": str(turn.id),
                    "invocation_id": str(failed.id),
                },
            )
            await self._fail_turn(
                turn=turn,
                attempts=[self._journal_attempt(row) for row in invocations],
                exc=failed_error,
                schema_repair_count=int(failed.invocation_key.startswith("text:schema_repair:")),
            )
            raise failed_error

        raise ConflictError(
            "Director request is prepared but has no reusable completed result",
            details={
                "code": "DIRECTOR_INVOCATION_PREPARED",
                "turn_id": str(turn.id),
                "manual_ok": True,
            },
        )

    @staticmethod
    def _journal_attempt(invocation: DirectorInvocation) -> dict[str, object]:
        summary = invocation.response_summary or {}
        return {
            "attempt_no": invocation.attempt,
            "purpose": (
                "schema_repair"
                if invocation.invocation_key.startswith("text:schema_repair:")
                else "primary"
            ),
            "status": (
                str(GenerationStatus.SUCCEEDED)
                if invocation.status == "completed"
                else str(GenerationStatus.SUBMIT_UNKNOWN)
                if invocation.status in {"submission_started", "unknown_submission"}
                else str(GenerationStatus.FAILED)
            ),
            "provider_request_id": summary.get("request_id"),
            "actual_model": summary.get("litellm_model_name"),
            "usage": dict(invocation.token_usage or {}),
            "provider_cost": (
                str(invocation.reported_cost) if invocation.reported_cost is not None else None
            ),
            "output_text_hash": summary.get("output_text_hash"),
            "error_code": invocation.error_code,
            "df_proxy_transport_attempts": summary.get("df_proxy_transport_attempts"),
            "df_proxy_failure_phase": summary.get("df_proxy_failure_phase"),
        }

    @staticmethod
    def _evidence(turn: DirectorTurn) -> DirectorInvocationEvidence:
        resolution = turn.model_resolution
        actual_model = turn.response_summary.get("actual_model")
        return DirectorInvocationEvidence(
            turn_id=turn.id,
            request_key=turn.request_key,
            context_hash=turn.context_hash,
            output_hash=str(turn.output_hash),
            slot=ModelSlot(str(resolution["slot"])),
            model_id=str(resolution["model_id"]),
            model_binding_ref=str(resolution["model_binding_ref"]),
            actual_model=str(actual_model) if actual_model else None,
            token_usage=dict(turn.token_usage or {}),
            reported_cost=_evidence_reported_cost(turn),
            cost_status=turn.cost_status,  # type: ignore[arg-type]
            currency=turn.currency,
            schema_repair_count=turn.schema_repair_count,
        )


# Compatibility name retained while callers migrate to the Director runtime.


__all__ = [
    "DirectorInvocationEvidence",
    "DirectorTextRuntimeAdapter",
    "StructuredDirectorTextResult",
    "canonical_json",
    "content_hash",
]
