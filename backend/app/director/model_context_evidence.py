"""Measure the actual model request and project its context evidence onto the turn."""

from __future__ import annotations

from fractions import Fraction
from uuid import UUID

from app.contracts.agent import AgentMessage
from app.director.agent_context import DIRECTOR_PROMPT_VERSION, AgentContext
from app.director.context_metrics import (
    compact_turn_context,
    context_with_usage,
    measure_context,
    turn_context_metrics,
)
from app.director.history_vision import PreparedVision
from app.director.invocation_models import DirectorInvocation
from app.director.text_transport import (
    PreparedAgentTextRequest,
    ResolvedAgentTextModel,
    agent_chat_messages,
)
from app.director.turn_models import DirectorTurn


def measure_model_context(
    turn: DirectorTurn, *, step: int, model: ResolvedAgentTextModel, identity: str,
    projected: AgentContext, messages: list[AgentMessage], tools: list[dict[str, object]],
    prepared_request: PreparedAgentTextRequest | None, tokens_per_byte: Fraction,
    images: tuple[bytes, ...], history_frames: dict[UUID, PreparedVision],
) -> dict[str, object]:
    uncompressed = None
    if projected.omitted_history_groups or projected.directory_bytes or projected.omitted_facts:
        original = list(projected.original_messages)
        if isinstance(model, ResolvedAgentTextModel):
            uncompressed = model.prepare_request(
                messages=original, tools=tools, images=images,
                current_user_groups=projected.required_user_groups,
                history_images={
                    origin: tuple(frame.png for _, frame in frames)
                    for origin, frames in history_frames.items()
                },
            ).payload.messages
        else:
            uncompressed = agent_chat_messages(original)
    payload = prepared_request.payload if prepared_request is not None else None
    history = turn.intent_snapshot.get("history_selection")
    window_omissions = history.get("window_omitted_groups") if isinstance(history, dict) else None
    return measure_context(
        step=step,
        messages=payload.messages if payload is not None else agent_chat_messages(messages),
        tools=(payload.tools or ()) if payload is not None else tools,
        budget=model.context_budget if isinstance(model, ResolvedAgentTextModel) else None,
        receipt=payload.context_budget_receipt if payload is not None else None,
        original_messages=uncompressed,
        omitted_history_groups=projected.omitted_history_groups,
        window_omitted_groups=window_omissions if type(window_omissions) is int else None,
        tokens_per_byte=tokens_per_byte,
        required_user_groups=projected.required_user_groups,
        prompt_version=(
            DIRECTOR_PROMPT_VERSION
            if turn.intent_snapshot.get("prompt_version") == DIRECTOR_PROMPT_VERSION else None
        ),
        model_identity=identity,
        omission_reasons=projected.omission_reasons,
        directory_bytes=projected.directory_bytes,
        fitting_caps=dict(projected.bucket_caps),
        fitting_bucket_bytes=dict(projected.bucket_bytes),
        omitted_facts=projected.omitted_facts,
    )


def invocation_context_projection(
    projected: AgentContext, prepared_request: PreparedAgentTextRequest | None,
) -> dict[str, object]:
    """Project the immutable context evidence for one invocation."""
    return {
        "request_bytes": projected.request_bytes,
        "estimated_input_tokens": projected.estimated_input_tokens,
        "context_hash": projected.context_hash,
        "omitted_history_groups": projected.omitted_history_groups,
        "retained_history_groups": projected.retained_history_groups,
        "bucket_caps": dict(projected.bucket_caps),
        "bucket_bytes": dict(projected.bucket_bytes),
        "omitted_facts": list(projected.omitted_facts),
        # The declared identity of the wire request that was counted
        # and submitted, so the invariant is observable in durable
        # facts rather than only inside one turn's memory.
        **(
            {"wire_request_identity": prepared_request.wire_identity()}
            if prepared_request is not None
            else {}
        ),
    }


def project_context_pass(
    turn: DirectorTurn, context_summary: dict[str, object], measured: dict[str, object],
) -> dict[str, object]:
    previous_context = turn.response_summary.get("context")
    first_answer = previous_context.get("ttfb_ms") if isinstance(previous_context, dict) else None
    # Keep fitting buckets under `fitting` and wire buckets at the top
    # level. The immutable invocation snapshot still uses its original shape.
    turn_projection = {
        key: value for key, value in context_summary.items() if key != "bucket_bytes"
    }
    return {
        **turn_projection,
        **compact_turn_context(turn_context_metrics(
            [context_with_usage(measured, {})], turn.token_usage,
        )),
        "pass_count": measured["step"],
        **({"ttfb_ms": first_answer} if first_answer is not None else {}),
    }


def record_first_answer(invocation: DirectorInvocation, ttfb_ms: float | None) -> None:
    measured = invocation.response_summary.get("context_metrics")
    if isinstance(measured, dict) and ttfb_ms is not None and "ttfb_ms" not in measured:
        invocation.response_summary = {
            **invocation.response_summary,
            "context_metrics": {**measured, "ttfb_ms": ttfb_ms},
        }
