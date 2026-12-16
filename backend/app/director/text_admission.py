"""Admission, egress decisions and model resolution for Director text calls."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from uuid import UUID

from pydantic import SecretBytes
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_admission import AdmissionDecision, EgressAdmission
from app.access.models import Project
from app.contracts.agent import AgentMessage, AgentModelResponse
from app.director.answer_stream import AnswerDeltaDecoder
from app.director.text_evidence import _reported_cost, canonical_json, content_hash
from app.director.text_model import CapabilityTextModel, TextModelPort
from app.providers.capabilities import Capability
from app.providers.contracts.common import (
    ExecutionContext,
    GenerationStatus,
    TextDelta,
)
from app.providers.contracts.text import (
    TextContextBudgetReceipt,
    TextContextContract,
    TextGenerateRequest,
    TextMessage,
    supports_parallel_calls,
)
from app.providers.model_profiles.resolver import (
    ModelBindingResolver,
    resolve_text_destination,
)
from app.providers.model_profiles.slots import ModelSlot
from app.shared.errors import ConflictError, ValidationAppError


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
    _parallel_tools_hash: str | None = None

    def for_turn_tools(
        self, tools: list[dict[str, object]], *, allow_parallel: bool,
    ) -> ResolvedAgentTextModel:
        """Bind the exact admitted tools without changing the connection's retry identity."""
        capabilities = self.resolution.get("text_capabilities")
        if tools and allow_parallel and supports_parallel_calls(capabilities):
            return replace(self, _parallel_tools_hash=content_hash(tools))
        return replace(self, _parallel_tools_hash=None) if self.parallel_enabled else self

    @property
    def parallel_enabled(self) -> bool:
        return self._parallel_tools_hash is not None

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
        if self.parallel_enabled and self._parallel_tools_hash != content_hash(tools):
            raise ConflictError(
                "The admitted parallel tool set changed",
                details={"code": "DIRECTOR_AGENT_TOOLS_STALE"},
            )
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
            parallel_tool_calls=self.parallel_enabled if tools else None,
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
        "text_capabilities": dict(capabilities),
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
