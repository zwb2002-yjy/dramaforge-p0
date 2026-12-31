"""Agent service integration with real domain reads and fake text transport.

Every request is accepted durably first and then adopted by exactly one worker
execution. The tests below never call a removed synchronous entry point.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.access.egress_admission import AdmissionDecision
from app.access.models import Project, User, Workspace
from app.assets.models import Episode, Scene, Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall, DirectorQuestion
from app.director import text_admission, text_transport
from app.director.agent_contracts import (
    AgentAcceptance,
    AgentRequest,
    AgentThreadCreate,
    AgentTurnResult,
)
from app.director.agent_history import AgentHistoryInvalid
from app.director.agent_memory import select_memory as real_select_memory
from app.director.agent_service import DirectorAgentService
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.personal_skill import DirectorPersonalSkillSave, read_personal_skill
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.research_discussion import KnowledgeDiscussionRef, ResearchDiscussionRef
from app.director.stream_emitter import TurnStreamEmitter, TurnStreamScope
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from app.shared.base import Base
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.observability import metrics_payload
from app.shared.production_source_evidence import MediaContextSourceGrant
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


class ScriptedModel:
    resolution = {"model_id": "frozen-fake-model", "connection_revision": "r1"}

    def __init__(self, *responses: AgentModelResponse | Exception) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("Unexpected extra model submission")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


async def test_long_turn_usage_advisory_is_reported_without_halting(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    result = await submit(world, thread.id, AgentRequest(
        content="长任务", request_key="usage-advisory",
    ), model=ScriptedModel(AgentModelResponse(
        text="完成。", usage={"prompt_tokens": 60_000, "completion_tokens": 50_000},
    )))
    assert result.status == "completed", (
        result.stop_reason, result.model_usage, result.halt_receipt,
    )
    assert result.usage_advisory is not None
    assert result.usage_advisory.total_tokens == 110_000
    assert result.usage_advisory.model_calls == 1
    assert result.usage_advisory.token_limit == 100_000
    assert "不会中断" in result.usage_advisory.message


@pytest.mark.parametrize("outcome", ["limit", "success", "unknown", "drift"])
async def test_strict_window_preflight_precedes_start_and_never_replays_unknown(
    agent_world, monkeypatch, outcome,
):
    from app.shared.text_binding import TextContextBudgetReceipt
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    world = agent_world
    budget = strict_text_budget()
    checked = []
    generated = []
    binding = text_transport.ResolvedAgentTextModel(
        model_id="frozen", resolution={
            "connection_revision_id": "r1", "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=None, native_options={},
    )

    async def resolve(_session, *, project):
        return (
            replace(binding, resolution={**binding.resolution, "connection_revision_id": "r2"})
            if outcome == "drift" and checked else binding
        )

    async def preflight(self, request):
        async with world.factory() as session:
            assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0
        checked.append(request)
        assert request.payload.max_tokens == 4096 and request.payload.tools
        if outcome == "limit":
            raise ValidationAppError("context limit", details={
                "code": "DIRECTOR_TOKEN_CONTEXT_LIMIT", "generation_submitted": False,
            })
        return TextContextBudgetReceipt(
            counting_mode="exact", contract_hash=budget.fingerprint(), request_hash="b" * 64,
            input_tokens=100, reserved_output_tokens=4096, context_window_tokens=16384,
            counter_version=budget.counter_version, proof="synthetic-proof",
        )

    async def generate(self, **kwargs):
        async with world.factory() as session:
            [invocation] = list(await session.scalars(select(DirectorInvocation)))
            assert invocation.status == "submission_started"
            assert invocation.request_snapshot["context_budget"]["input_tokens"] == 100
            assert "proof" not in invocation.request_snapshot["context_budget"]
        assert kwargs["prepared_request"] is checked[0]
        generated.append(kwargs)
        if outcome == "unknown":
            raise ValidationAppError(
                "response lost", details={"code": "DIRECTOR_AGENT_MODEL_UNKNOWN"},
            )
        return AgentModelResponse(text="Checked reply")

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "preflight_context", preflight)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", generate)
    thread = await world.service.open_thread(AgentThreadCreate())
    request = AgentRequest(content="看一下当前方案", request_key="strict-window")
    accepted = await accept_turn(world, thread.id, request, model=binding)
    result = await execute(world, accepted, model=binding)
    assert len(checked) == 1
    if outcome in {"limit", "drift"}:
        assert not generated and result.transport_status != "unknown_submission"
        assert result.stop_reason == ("context_limit" if outcome == "limit" else "context_stale")
        async with world.factory() as session:
            assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0
    elif outcome == "unknown":
        assert result.transport_status == "unknown_submission" and len(generated) == 1
        await execute(world, accepted, model=binding)
        assert len(checked) == len(generated) == 1
    else:
        assert result.status == "completed" and len(generated) == 1


async def test_strict_window_retry_loops_inside_one_model_step(agent_world, monkeypatch):
    """A limited strict count retries inside one pass loop, never by re-entering.

    The retry must drop exactly one more complete history group per count and must
    submit the request that was actually counted last.
    """
    from app.shared.text_binding import TextContextBudgetReceipt
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    remembered = await submit(world, thread.id, AgentRequest(
        content="我偏好素雅画风", request_key="loop-history",
    ), model=ScriptedModel(_memory_reply("记下了。", [
        _note("preference", "current_user", "我偏好素雅画风"),
    ])))
    assert remembered.memory_status == "updated"
    budget = strict_text_budget()
    counted: list[object] = []
    generated: list[dict[str, object]] = []
    binding = text_transport.ResolvedAgentTextModel(
        model_id="frozen", resolution={
            "connection_revision_id": "r1", "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=None, native_options={},
    )

    async def preflight(self, request):
        counted.append(request)
        if len(counted) == 1:
            raise ValidationAppError("context limit", details={
                "code": "DIRECTOR_TOKEN_CONTEXT_LIMIT", "generation_submitted": False,
            })
        return TextContextBudgetReceipt(
            counting_mode="exact", contract_hash=budget.fingerprint(), request_hash="c" * 64,
            input_tokens=100, reserved_output_tokens=4096, context_window_tokens=16384,
            counter_version=budget.counter_version, proof="loop-proof",
        )

    async def generate(self, **kwargs):
        generated.append(kwargs)
        return AgentModelResponse(text="Checked reply")

    async def resolve(_session, *, project):
        return binding

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "preflight_context", preflight)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", generate)
    entries = 0
    inner = world.service._model_calls.model_step

    async def counted_entry(*args, **kwargs):
        nonlocal entries
        entries += 1
        return await inner(*args, **kwargs)

    monkeypatch.setattr(world.service._model_calls, "model_step", counted_entry)
    accepted = await accept_turn(
        world, thread.id, AgentRequest(content="继续当前方案", request_key="pass-loop"),
        model=binding,
    )
    result = await execute(world, accepted, model=binding)
    assert result.status == "completed"
    # One entry: the retry is a loop, not a recursive call to itself.
    assert entries == 1
    assert len(counted) == 2 and len(generated) == 1
    # The second count dropped one complete history group and is the submitted one.
    assert len(counted[1].payload.messages) < len(counted[0].payload.messages)
    assert generated[0]["prepared_request"] is counted[1]


async def test_strict_window_preflight_bound_halts_closed(agent_world, monkeypatch):
    """Exhausting the bounded rebuild loop stops before an uncounted submission."""
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for index in range(4):
        result = await submit(world, thread.id, AgentRequest(
            content=f"第{index}轮：保留素雅画风", request_key=f"bound-history-{index}",
        ), model=ScriptedModel(AgentModelResponse(text=f"已记录第{index}轮。")))
        assert result.status == "completed"
    budget = strict_text_budget()
    counted: list[object] = []
    generated: list[dict[str, object]] = []
    binding = text_transport.ResolvedAgentTextModel(
        model_id="frozen", resolution={
            "connection_revision_id": "r1", "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=None, native_options={},
    )

    async def preflight(self, request):
        counted.append(request)
        raise ValidationAppError("context limit", details={
            "code": "DIRECTOR_TOKEN_CONTEXT_LIMIT", "generation_submitted": False,
        })

    async def generate(self, **kwargs):
        generated.append(kwargs)
        return AgentModelResponse(text="must not submit")

    async def resolve(_session, *, project):
        return binding

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "preflight_context", preflight)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", generate)
    accepted = await accept_turn(
        world, thread.id, AgentRequest(content="继续当前方案", request_key="preflight-bound"),
        model=binding,
    )
    result = await execute(world, accepted, model=binding)
    assert result.status == "failed" and result.stop_reason == "context_limit"
    assert len(counted) == 4 and not generated
    assert len({request.wire_identity() for request in counted}) == 4
    assert len(counted[3].payload.messages) < len(counted[0].payload.messages)


async def test_measured_limit_rejection_sheds_history_in_one_jump(agent_world, monkeypatch):
    """A counted rejection carries its measurement and jumps near a fitting omission.

    The gateway reports how large the over-budget request was; the retry scales
    the byte target by the allowed-token fraction and re-fits once, so both
    history groups are shed after a single counting round instead of one group
    per counting round. The submitted request stays the last counted one, and
    its declared wire identity is recorded in durable facts.
    """
    import httpx
    from app.config import Settings
    from app.providers.contracts.text import text_request_hash
    from app.providers.litellm_adapter import LiteLLMModelAdapter
    from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
    from app.providers.registry import ModelRegistry
    from app.providers.text_model import CapabilityTextModel
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for index in range(2):
        remembered = await submit(world, thread.id, AgentRequest(
            content=f"第{index}条偏好原文：素雅画风", request_key=f"jump-memory-{index}",
        ), model=ScriptedModel(_memory_reply(f"已记下第{index}条。", [
            _note("preference", "current_user", f"第{index}条偏好原文"),
        ])))
        assert remembered.memory_status == "updated"
    budget = strict_text_budget()
    counted = []
    receipts = []
    submitted = []

    async def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("context-check"):
            counted.append(body)
            if len(counted) == 1:
                # The measured count is far over the window, so one local
                # re-fit sheds every history group before the second count.
                return httpx.Response(422, json={"detail": {
                    "code": "DIRECTOR_TOKEN_CONTEXT_LIMIT",
                    "generation_submitted": False,
                    "input_tokens": 1_000_000,
                }})
            receipt = {
                "counting_mode": "estimated", "contract_hash": budget.fingerprint(),
                "request_hash": text_request_hash(body["model"], body), "input_tokens": 100,
                "reserved_output_tokens": 4096, "context_window_tokens": 16384,
                "counter_version": "utf8-estimate-v1", "proof": "jump-request-proof",
            }
            receipts.append(receipt)
            return httpx.Response(200, json=receipt)
        assert request.url.path.endswith("/chat/completions")
        assert text_request_hash(body["model"], body) == receipts[-1]["request_hash"]
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant",
                "content": _memory_reply("按已知偏好继续。", [
                    _note("preference", "r0", "第0条偏好原文"),
                ]).text,
            }}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30},
        })

    manifest = litellm_logical_manifest("jump-window-fixture")
    manifest.metadata["text_context_budget"] = budget.model_dump(mode="json")
    manifest.metadata["contract_profile"] = "chat_tools_v1"
    registry = ModelRegistry()
    registry.register(manifest, LiteLLMModelAdapter(
        manifest, settings=Settings(
            litellm_gateway_url="http://controlled.invalid/v1",
            litellm_api_key="synthetic-data-key",
        ), transport=httpx.MockTransport(handler),
    ))
    binding = text_transport.ResolvedAgentTextModel(
        model_id=manifest.id, resolution={
            "connection_revision_id": "r1", "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=CapabilityTextModel(registry, model_id=manifest.id), native_options={},
    )

    async def resolve(_session, *, project):
        return binding

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    inner_generate = text_transport.ResolvedAgentTextModel.generate

    async def capture_generate(self, **kwargs):
        submitted.append(kwargs.get("prepared_request"))
        return await inner_generate(self, **kwargs)

    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", capture_generate)
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="继续当前方案", request_key="jump-count", limits={"context_bytes": 128000},
    ), model=binding)
    current_turn_id = accepted.turn_id
    result = await execute(world, accepted, model=binding)
    assert result.status == "completed" and result.memory_status == "updated"
    # One measured rejection: the second count already omits both complete
    # history groups; linear probing would need one round per group.
    assert len(counted) == 2
    assert _history_notice(counted[0]) == {"omitted_groups": 0}
    notice = _history_notice(counted[1])
    assert notice["omitted_groups"] == 2
    root = notice["directory"]["task_root"]
    assert root["content"] == "第0条偏好原文：素雅画风"
    assert [message["content"] for message in counted[1]["messages"]
            if message["role"] != "system"] == ["继续当前方案"]
    assert len([message for message in counted[1]["messages"]
                if root["content"] in message["content"]]) == 1
    assert "第1条偏好原文：素雅画风" not in json.dumps(counted[1], ensure_ascii=False)
    async with world.factory() as session:
        [call] = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == current_turn_id,
        )))
        turn = await session.get(DirectorTurn, current_turn_id)
        snapshot = call.request_snapshot
        assert snapshot["context_projection"]["omitted_history_groups"] == 2
        assert snapshot["context_projection"]["retained_history_groups"] == 0
        # The submitted request is the last counted one, and its declared wire
        # identity is exactly what the durable facts record.
        assert submitted and submitted[0].context_budget_receipt is not None
        assert (
            snapshot["context_budget"]["request_hash"]
            == submitted[0].context_budget_receipt.request_hash
            == receipts[0]["request_hash"]
        )
        identity = snapshot["context_projection"]["wire_request_identity"]
        assert identity == submitted[0].wire_identity()
        assert len(identity) == 64 and all(c in "0123456789abcdef" for c in identity)
        context = turn.response_summary["context"]
        projection = dict(snapshot["context_projection"])
        assert context["fitting"]["bucket_bytes"] == projection.pop("bucket_bytes")
        assert {key: context[key] for key in projection} == projection
        submitted_prompt = {key: counted[-1][key] for key in ("messages", "tools")}
        def compact_bytes(value):
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

        assert context["prompt_bytes"] == compact_bytes(submitted_prompt)
        assert context["tools_schema_bytes"] == compact_bytes(submitted_prompt["tools"])
        assert sum(context["bucket_bytes"].values()) == context["prompt_bytes"]
        assert context["counted_input_tokens"] == 100 and context["counting_mode"] == "estimated"
        assert context["prompt_tokens"] == 100 and context["completion_tokens"] == 30
        assert context["utilization"] == 100 / 16384
        assert context["compaction"]["boundary"] == 2
        assert context["pass_count"] == 1 and "passes" not in context
        detail = await InvocationService(session).context_evidence(turn)
        assert detail is not None and detail["passes"][0]["reserved_output_tokens"] == 4096
        public_metrics = json.dumps(call.response_summary["context_metrics"], ensure_ascii=False)
        assert all(secret not in public_metrics for secret in (
            "jump-request-proof", "synthetic-data-key", "继续当前方案", "素雅画风",
        ))


@pytest.mark.parametrize("outcome", [
    "fits_after_omission", "unknown_after_omission", "required", "exhausted", "unavailable",
    "fits_after_facts", "unknown_after_facts", "facts_then_omission",
])
async def test_token_window_refits_only_complete_history_and_records_the_actual_input(
    agent_world, monkeypatch, outcome,
):
    import hashlib

    import httpx
    from app.config import Settings
    from app.director.agent_harness import AgentHalt
    from app.providers.contracts.text import text_request_hash
    from app.providers.litellm_adapter import LiteLLMModelAdapter
    from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
    from app.providers.registry import ModelRegistry
    from app.providers.text_model import CapabilityTextModel
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    has_history = outcome != "required"
    if has_history:
        remembered = await submit(world, thread.id, AgentRequest(
            content="discarded-original-sentinel；我偏好素雅画风", request_key="fit-memory",
        ), model=ScriptedModel(_memory_reply("discarded-answer-sentinel", [
            _note("preference", "current_user", "我偏好素雅画风"),
        ])))
        assert remembered.memory_status == "updated"
    budget = strict_text_budget()
    counted = []
    generated = []
    receipts = []
    current_turn_id = None
    fits_after_omission = outcome in {
        "fits_after_omission", "unknown_after_omission", "facts_then_omission",
    }
    fits_after_facts = outcome in {"fits_after_facts", "unknown_after_facts"}
    accepted_by_counter = fits_after_omission or fits_after_facts
    with_optional_facts = fits_after_facts or outcome == "facts_then_omission"
    expected_counts = 3 if outcome == "facts_then_omission" else (
        2 if accepted_by_counter or outcome == "exhausted" else 1
    )
    if with_optional_facts:
        execution_inputs = world.service._context.execution_inputs

        async def include_optional_draft(*args, **kwargs):
            messages, sources = await execution_inputs(*args, **kwargs)
            index = next(i for i, row in enumerate(messages)
                         if row.role == "system" and '"recorded_facts"' in row.content)
            payload = json.loads(messages[index].content)
            payload["recorded_facts"]["pending_film_draft"] = {"draft": "可选草案" * 100}
            messages[index] = messages[index].model_copy(update={
                "content": json.dumps(payload, ensure_ascii=False),
            })
            return messages, sources

        monkeypatch.setattr(world.service._context, "execution_inputs", include_optional_draft)

    async def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("context-check"):
            async with world.factory() as session:
                assert await session.scalar(
                    select(func.count()).select_from(DirectorInvocation).where(
                        DirectorInvocation.turn_id == current_turn_id,
                    ),
                ) == 0
            counted.append(body)
            if outcome == "unavailable":
                code = "DIRECTOR_TOKEN_COUNT_UNAVAILABLE"
            elif len(counted) < expected_counts or not accepted_by_counter:
                code = "DIRECTOR_TOKEN_CONTEXT_LIMIT"
            else:
                receipt = {
                    "counting_mode": "estimated", "contract_hash": budget.fingerprint(),
                    "request_hash": text_request_hash(body["model"], body), "input_tokens": 100,
                    "reserved_output_tokens": 4096, "context_window_tokens": 16384,
                    "counter_version": "utf8-estimate-v1", "proof": "fitted-request-proof",
                }
                receipts.append(receipt)
                return httpx.Response(200, json=receipt)
            return httpx.Response(422, json={"detail": {
                "code": code, "generation_submitted": False,
            }})
        assert request.url.path.endswith("/chat/completions")
        generated.append(body)
        assert text_request_hash(body["model"], body) == receipts[-1]["request_hash"]
        if outcome.startswith("unknown_after_"):
            raise httpx.ReadTimeout("synthetic lost generation response", request=request)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": _memory_reply("按已知偏好继续。", [
                    _note("preference", "r0", "我偏好素雅画风"),
                ]).text,
            }}], "usage": {"prompt_tokens": 100, "completion_tokens": 30},
        })

    manifest = litellm_logical_manifest("token-window-fixture")
    manifest.metadata["text_context_budget"] = budget.model_dump(mode="json")
    manifest.metadata["contract_profile"] = "chat_tools_v1"
    registry = ModelRegistry()
    registry.register(manifest, LiteLLMModelAdapter(
        manifest, settings=Settings(
            app_env="test", litellm_gateway_url="https://synthetic.invalid",
            litellm_api_key="synthetic-data-key",
        ), transport=httpx.MockTransport(handler),
    ))
    binding = text_transport.ResolvedAgentTextModel(
        model_id=manifest.id, resolution={
            "connection_revision_id": "r1", "text_context_budget": budget.model_dump(mode="json"),
        }, text_model=CapabilityTextModel(registry, model_id=manifest.id), native_options={},
    )

    async def resolve(_session, *, project):
        return binding

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    initial_step = []
    model_step = world.service._model_calls.model_step

    async def capture_initial_step(*args, **kwargs):
        if not initial_step:
            initial_step.append((args, kwargs))
        return await model_step(*args, **kwargs)

    monkeypatch.setattr(world.service._model_calls, "model_step", capture_initial_step)
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="本轮只讨论现在的要求", request_key="token-fit",
        limits={"context_bytes": 128000},
    ), model=binding)
    current_turn_id = accepted.turn_id
    result = await execute(world, accepted, model=binding)
    assert len(counted) == expected_counts
    root_text = "discarded-original-sentinel；我偏好素雅画风"
    if len(counted) > 1:
        assert all(body["tools"] == counted[0]["tools"] for body in counted)
        assert _history_notice(counted[0]) == {"omitted_groups": 0}
        assert [message["content"] for message in counted[0]["messages"]
                if message["role"] != "system"] == [
            root_text, "discarded-answer-sentinel", "本轮只讨论现在的要求",
        ]
        if with_optional_facts:
            assert _history_notice(counted[1]) == {"omitted_groups": 0}
            assert [row for row in counted[1]["messages"] if row["role"] != "system"] == [
                row for row in counted[0]["messages"] if row["role"] != "system"
            ]
            assert "pending_film_draft" in json.dumps(counted[0], ensure_ascii=False)
            assert "pending_film_draft" not in json.dumps(counted[1], ensure_ascii=False)
        if not fits_after_facts:
            notice = _history_notice(counted[-1])
            assert notice["omitted_groups"] == 1
            assert notice["directory"]["task_root"]["content"] == root_text
            assert [message["content"] for message in counted[-1]["messages"]
                    if message["role"] != "system"] == ["本轮只讨论现在的要求"]
            assert len([message for message in counted[-1]["messages"]
                        if root_text in message["content"]]) == 1
            assert "discarded-answer-sentinel" not in json.dumps(counted[-1], ensure_ascii=False)
        required_prefix = [message for message in counted[0]["messages"]
                           if message["role"] == "system"]
        omitted_optional = {"director_ledger"}
        if with_optional_facts:
            omitted_optional.add("pending_film_draft")
        actual_prefix = counted[-1]["messages"][:len(required_prefix)]
        for original, refitted in zip(required_prefix, actual_prefix, strict=True):
            if '"recorded_facts"' not in original["content"]:
                assert refitted == original
                continue
            expected = json.loads(original["content"])
            for name in omitted_optional:
                expected["recorded_facts"].pop(name)
            assert refitted["role"] == "system" and json.loads(refitted["content"]) == expected
        assert any("我偏好素雅画风" in message["content"] for message in required_prefix)
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == current_turn_id,
        )))
        turn = await session.get(DirectorTurn, current_turn_id)
        if accepted_by_counter:
            if not outcome.startswith("unknown_after_"):
                assert result.status == "completed" and result.memory_status == "updated"
            else:
                assert result.transport_status == "unknown_submission"
            assert len(generated) == len(calls) == 1
            snapshot = await InvocationService(session).read_request(calls[0])
            actual = json.dumps({
                "messages": snapshot["messages"], "tools": snapshot["tools"],
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            assert (
                snapshot["context_projection"]["context_hash"] == hashlib.sha256(actual).hexdigest()
            )
            assert snapshot["context_projection"]["request_bytes"] == len(actual)
            projection = dict(snapshot["context_projection"])
            assert projection["omitted_history_groups"] == int(fits_after_omission)
            assert projection["retained_history_groups"] == int(fits_after_facts)
            assert calls[0].model_resolution == turn.model_resolution
            assert snapshot.get("optional_facts_refit", False) == with_optional_facts
            assert snapshot["context_budget"]["request_hash"] == receipts[0]["request_hash"]
            assert "original_request_json" not in snapshot
            assert [(row["role"], row["content"]) for row in snapshot["messages"]] == [
                (row["role"], row["content"]) for row in counted[-1]["messages"]
            ]
            context = turn.response_summary["context"]
            assert context["fitting"]["bucket_bytes"] == projection.pop("bucket_bytes")
            assert {key: context[key] for key in projection} == projection
            assert context["pass_count"] == 1 and "passes" not in context
            detail = await InvocationService(session).context_evidence(turn)
            assert detail is not None
            assert detail["passes"][0]["compaction"]["boundary"] == int(fits_after_omission)
            original_input_hash = calls[0].input_hash
            original_snapshot = json.dumps(snapshot, sort_keys=True)
        else:
            assert not generated and not calls and result.transport_status != "unknown_submission"
            assert result.stop_reason == (
                "DIRECTOR_TOKEN_COUNT_UNAVAILABLE" if outcome == "unavailable" else "context_limit"
            )
    if accepted_by_counter:
        # Exercise the invocation read path with a recovered lease, before a
        # worker would finish its turn. Source/model checks and fingerprint
        # comparison remain real; no new preflight may be used for this call.
        async def recovered_guard(session, turn_id, _lease):
            return await world.service._sessions.turn(session, turn_id)

        monkeypatch.setattr(world.service._context, "guard", recovered_guard)
        args, kwargs = initial_step[0]
        if outcome.startswith("unknown_after_"):
            with pytest.raises(AgentHalt) as pending:
                await model_step(*args, **kwargs)
            assert pending.value.reason == "unknown_submission"
        else:
            restored = await model_step(*args, **kwargs)
            assert json.loads(restored.text)["answer"] == "按已知偏好继续。"
        assert len(counted) == expected_counts and len(generated) == 1
        async with world.factory() as session:
            [saved] = list(await session.scalars(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == current_turn_id,
            )))
            assert saved.input_hash == original_input_hash
            assert json.dumps(
                await InvocationService(session).read_request(saved), sort_keys=True,
            ) == original_snapshot


async def test_plain_conversation_discovers_and_reads_original_confirmed_plan(agent_world):
    from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunControlReceipt
    from app.director.master_runs import MasterRunService
    from tests.fixtures.director_master_runs import seed_confirmed_film_plan, seed_master_run_turn

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        origin = await seed_master_run_turn(session, project, actor, thread)
        planner = MasterRunService(session, actor=actor, project=project)
        run = await planner.create_for_origin_turn(turn_id=origin.id, goal="PRIVATE goal text")
        original, _, _ = await seed_confirmed_film_plan(
            session, project=project, user=actor, thread=thread, run=run,
        )
        origin.status = "completed"
        await session.commit()
        run_id, original_id = run.id, original.id

    class PlanReaderModel(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            arguments = {}
            if len(self.calls) == 2:
                directory = json.loads(kwargs["messages"][-1].content)
                assert directory["ok"], directory
                assert directory["data"]["goals"][0]["master_run_id"] == str(run_id)
                assert "PRIVATE goal text" not in str(directory)
                arguments = {"master_run_id": str(run_id)}
            elif len(self.calls) == 3:
                index = json.loads(kwargs["messages"][-1].content)
                assert index["ok"], index
                base = index["data"]["page"]["base"]
                assert base["plan_id"] == str(original_id)
                async with world.factory() as session:
                    current = await session.get(DirectorMasterRun, run_id)
                    project = await session.get(Project, world.service.project_id)
                    actor = await session.get(User, world.service.actor_id)
                    await seed_confirmed_film_plan(
                        session, project=project, user=actor, thread=thread, run=current,
                        revision=2, title="Replacement plan",
                    )
                    current.revision += 1
                    await session.commit()
                arguments = {"master_run_id": str(run_id), "request": {
                    "base": base, "section": "story", "episode_number": 1,
                }}
            elif len(self.calls) == 4:
                page = json.loads(kwargs["messages"][-1].content)
                assert page["ok"], page
                assert page["data"]["page"]["base"]["plan_id"] == str(original_id)
                assert page["data"]["page"]["items"][0]["fragment"]
                assert "source_basis" not in page["data"]
                return AgentModelResponse(text="这里引用的是原已确认方案。")
            elif len(self.calls) != 1:
                raise AssertionError("Unexpected model call")
            return AgentModelResponse(tool_calls=[AgentToolCall(
                call_id=f"read-plan-{len(self.calls)}", name="goal_film_plan_get",
                arguments=arguments,
            )])

    model = PlanReaderModel()
    result = await submit(world, thread.id, AgentRequest(
        request_key="plain-plan-read", content="查看方案第一集", intent="conversation",
    ), model=model)
    assert result.status == "completed" and len(model.calls) == 4
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        current = await session.get(DirectorMasterRun, run_id)
        assert turn.master_run_id is None and turn.plan_revision is None
        assert current.current_plan_id != original_id
        assert current.status == "waiting" and current.desired_state == "run"
        assert current.control_epoch == 0
        for entity in (NodeRun, ProviderOperation, DirectorMasterRunControlReceipt):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0


@dataclass
class AgentWorld:
    service: DirectorAgentService
    factory: async_sessionmaker[AsyncSession]
    shot_id: UUID
    other_project_id: UUID


@pytest.fixture
async def agent_world() -> AsyncIterator[AgentWorld]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        actor = User(
            email=f"service-{uuid4()}@example.com",
            display_name="Owner",
            password_hash="not-a-live-credential",
        )
        session.add(actor)
        await session.flush()
        workspace = Workspace(owner_user_id=actor.id, name="Culture")
        session.add(workspace)
        await session.flush()
        project = Project(
            workspace_id=workspace.id, name="Old bridge", aspect_ratio="16:9", budget_limit=0,
            allow_external_cloud=True,
        )
        other = Project(
            workspace_id=workspace.id, name="Other work", aspect_ratio="16:9", budget_limit=0,
            allow_external_cloud=True,
        )
        session.add_all([project, other])
        await session.flush()
        episode = Episode(project_id=project.id, episode_number=1)
        session.add(episode)
        await session.flush()
        scene = Scene(
            episode_id=episode.id, scene_number=1, location_name="Bridge", time_of_day="day"
        )
        session.add(scene)
        await session.flush()
        shot = Shot(
            project_id=project.id,
            scene_id=scene.id,
            shot_number=1,
            visual_description="The documented stone bridge.",
        )
        session.add(shot)
        await session.commit()
        service = DirectorAgentService(
            factory, actor_id=actor.id, workspace_id=workspace.id, project_id=project.id
        )
        yield AgentWorld(service, factory, shot.id, other.id)
    await engine.dispose()


async def accept_turn(
    world: AgentWorld,
    thread_id: UUID,
    request: AgentRequest,
    *,
    model: object | None = None,
) -> AgentAcceptance:
    acceptance, created = await world.service.accept(thread_id, request, model=model)
    assert created, "the first acceptance must create the durable request"
    return acceptance


async def execute(
    world: AgentWorld,
    acceptance: AgentAcceptance,
    *,
    model: object | None = None,
) -> AgentTurnResult:
    return await world.service.execute_queued(
        acceptance.turn_id,
        model=model,
    )


async def submit(
    world: AgentWorld,
    thread_id: UUID,
    request: AgentRequest,
    *,
    model: object | None = None,
) -> AgentTurnResult:
    acceptance = await accept_turn(world, thread_id, request, model=model)
    return await execute(world, acceptance, model=model)


async def replay(
    world: AgentWorld,
    thread_id: UUID,
    request: AgentRequest,
    *,
    model: object | None = None,
) -> tuple[AgentAcceptance, AgentTurnResult]:
    acceptance, created = await world.service.accept(thread_id, request, model=model)
    assert not created, "a repeated request key must replay the original acceptance"
    return acceptance, await execute(world, acceptance, model=model)


def _metric_value(sample: str) -> float:
    for line in metrics_payload().decode().splitlines():
        name, _, value = line.partition(" ")
        if name == sample:
            return float(value)
    return 0.0


@pytest.mark.parametrize("failure", [None, "before_delta", "after_delta"])
async def test_metrics_stream_uses_observed_first_delta_and_aggregates_model_passes(
    agent_world, failure,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    frames = []

    class ReplayBus:
        async def eval(self, _script, _keys, _channel, _answer, data, *_args):
            frames.append(json.loads(data))

    class StreamedModel(ScriptedModel):
        async def generate(self, **kwargs):
            result = await super().generate(**kwargs)
            if not result.tool_calls:
                if failure == "before_delta":
                    raise OSError("lost stream before receiving text")
                await kwargs["on_answer_delta"]("私有回复")
                await kwargs["on_answer_delta"]("第二段")
                if failure == "after_delta":
                    raise OSError("lost stream after receiving text")
            return result

    model = StreamedModel(
        AgentModelResponse(
            tool_calls=[AgentToolCall(call_id="project", name="project_get", arguments={})],
            usage={"prompt_tokens": 150},
        ),
        AgentModelResponse(
            text="私有回复第二段", usage={"prompt_tokens": 200, "completion_tokens": 8},
        ),
    )
    accepted = await accept_turn(
        world, thread.id, AgentRequest(content="私有请求：读取项目", request_key="metrics-stream"),
        model=model,
    )
    stream = TurnStreamEmitter(
        ReplayBus(), TurnStreamScope(
            world.service.workspace_id, world.service.project_id,
            world.service.actor_id, accepted.turn_id,
        ),
    )
    error_metric = "dramaforge_director_prompt_token_absolute_error"
    directions = ("under", "exact", "over")
    counts = [f'{error_metric}_count{{direction="{value}"}}' for value in directions]
    sums = [f'{error_metric}_sum{{direction="{value}"}}' for value in directions]
    before_count = sum(_metric_value(sample) for sample in counts)
    before_sum = sum(_metric_value(sample) for sample in sums)
    result = await world.service.execute_queued(
        accepted.turn_id, model=model, stream=stream,
    )
    await stream.notify_changed()
    if failure:
        assert result.transport_status == "unknown_submission"
        assert result.stop_reason == "unknown_submission"
    else:
        assert result.status == "completed"
    first, latest = [data["context"] for data in frames if data["kind"] == "metrics"]
    assert "ttfb_ms" not in first and "ttfb_ms" not in latest["passes"][0]
    if failure == "before_delta":
        assert "ttfb_ms" not in latest and "ttfb_ms" not in latest["passes"][1]
    else:
        assert latest["ttfb_ms"] == latest["passes"][1]["ttfb_ms"] >= 0
    assert [row["prompt_tokens"] for row in latest["passes"]] == [
        150, None if failure else 200,
    ]
    assert latest["total_prompt_tokens"] == (150 if failure else 350)
    assert latest["total_completion_tokens"] == (None if failure else 8)
    assert latest["usage"] == {
        "prompt_tokens": 150 if failure else 350,
        "completion_tokens": None if failure else 8,
        "reported_cost": None,
        "currency": "USD",
    }
    assert latest["passes"][1]["bucket_bytes"]["sources"] > 0
    assert "私有" not in json.dumps(latest, ensure_ascii=False)
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert "passes" not in turn.response_summary["context"]
        detail = await InvocationService(session).context_evidence(turn)
        assert detail is not None
        assert {key: detail[key] for key in latest} == latest
    # A worker replay reads terminal evidence without observing it again.
    assert await execute(world, accepted, model=model) == result
    expected_error = 0 if failure else sum(
        abs(row["estimated_prompt_tokens"] - row["prompt_tokens"]) for row in latest["passes"]
    )
    assert sum(_metric_value(sample) for sample in counts) - before_count == (0 if failure else 2)
    assert sum(_metric_value(sample) for sample in sums) - before_sum == expected_error


def _memory_reply(answer, items=(), forget=(), **extra):
    return AgentModelResponse(text=json.dumps({
        "protocol": "dramaforge_reply_v1", "answer": answer,
        "memory_update": {"version": 1, "items": list(items), "forget": list(forget), **extra},
    }, ensure_ascii=False))


def _note(kind, source, quote, **extra):
    return {"kind": kind, "evidence": [{"source": source, "quote": quote}], **extra}


def _visible_memory(model):
    for message in model.calls[0]["messages"]:
        if message.role == "system":
            try:
                value = json.loads(message.content)
            except ValueError:
                continue
            if isinstance(value, dict) and "conversation_memory" in value:
                return value["conversation_memory"]
    raise AssertionError("memory context was not prepared")


def _history_notice(body: dict) -> dict:
    """The compaction notice a projected request carries, or a zero omission."""
    for message in body.get("messages", []):
        if message.get("role") != "system":
            continue
        try:
            value = json.loads(message.get("content") or "")
        except ValueError:
            continue
        if isinstance(value, dict) and "history_compaction" in value:
            return value["history_compaction"]
    return {"omitted_groups": 0}


async def test_soft_memory_survives_history_window_without_extra_calls_and_keeps_root_identity(
    agent_world,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(_memory_reply("已记下这个偏好。", [
        _note("preference", "current_user", "我偏好素雅画风"),
    ]))
    request = AgentRequest(content="我偏好素雅画风", request_key="remember-style")
    first = await submit(world, thread.id, request, model=model)
    assert first.status == "completed" and len(model.calls) == 1
    assert first.memory_status == "updated"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, first.turn_id)
        record_message = await session.get(
            DirectorMessage, UUID(turn.output_snapshot["assistant_message_id"]),
        )
        assert record_message.content == "已记下这个偏好。"
        record = record_message.metadata_json["conversation_memory"]
        entry = record["entries"][0]
        assert entry["roots"][0]["turn_id"] == str(first.turn_id)
        assert entry["producer_invocation_id"]
        assert "我偏好素雅画风" not in json.dumps(turn.response_summary, ensure_ascii=False)
        original_summary = turn.response_summary
        turn.response_summary = {}
        assert world.service.result(turn).memory_status is None
        turn.response_summary = original_summary
        turn.status = "thinking"
        assert world.service.result(turn).memory_status is None
        turn.status = "completed"
    replayed, repeated = await replay(world, thread.id, request, model=model)
    assert repeated.turn_id == first.turn_id and replayed.turn_id == first.turn_id
    assert len(model.calls) == 1
    for index in range(15):
        await submit(world, thread.id, AgentRequest(
            content=f"继续讨论第 {index} 项", request_key=f"memory-intervening-{index}",
        ), model=ScriptedModel(AgentModelResponse(text="可以继续。")))
    later = ScriptedModel(AgentModelResponse(text="会参考你的画风偏好。"))
    later_result = await submit(world, thread.id, AgentRequest(
        content="整理之前的偏好", request_key="memory-after-window",
    ), model=later)
    assert later_result.status == "completed" and later_result.memory_status == "missing"
    notes = _visible_memory(later)
    assert notes["items"][0]["quotes"] == ["我偏好素雅画风"]
    assert notes["source_labels"][-1]["role"] == "user"
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorMessage.id)).where(
            DirectorMessage.metadata_json["conversation_memory"].as_string().is_not(None),
        )) == 1


async def test_complete_film_default_window_carries_the_first_batch_of_tool_receipts(
    agent_world,
):
    from app.director.agent_harness import AgentLimits

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        assert shot is not None
        scene_id = shot.scene_id
        shot.image_prompt = "纸片拼贴动画。保留已核对的灯与折痕。" * 200
        expected_prompt = shot.image_prompt
        await session.commit()
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[
            AgentToolCall(call_id="project", name="project_get", arguments={}),
            AgentToolCall(call_id="scenes", name="scenes_list", arguments={"limit": 3}),
            AgentToolCall(
                call_id="shots", name="shots_list",
                arguments={"scene_id": str(scene_id), "limit": 3},
            ),
        ]),
        AgentModelResponse(text="已读到当前项目，尚未开始制作。"),
    )
    result = await submit(
        world, thread.id,
        AgentRequest(
            content="制定完整方案，先核对项目和保存的镜头，不修改提示词。",
            request_key="film-plan-tool-receipts",
            intent="create_goal",
        ),
        model=model,
    )
    assert result.status == "completed", result.stop_reason
    assert len(model.calls) == 2
    receipts = [item for item in model.calls[-1]["messages"] if item.role == "tool"]
    assert [item.tool_call_id for item in receipts] == ["project", "scenes", "shots"]
    assert all(json.loads(item.content)["ok"] for item in receipts)
    [returned_shot] = json.loads(receipts[-1].content)["data"]["items"]
    assert returned_shot["id"] == str(world.shot_id)
    assert returned_shot["image_prompt"] == expected_prompt

    # A caller's explicit smaller limit remains effective.
    limited = ScriptedModel()
    blocked = await submit(
        world, thread.id,
        AgentRequest(
            content="制作一个不同的项目目标。",
            request_key="film-plan-explicit-small-window",
            intent="create_goal",
            limits=AgentLimits(context_bytes=8192),
        ), model=limited,
    )
    assert blocked.stop_reason == "context_limit"
    assert not limited.calls


async def test_runtime_effect_is_persisted_and_counted_once_on_terminal_replay(
    agent_world,
):
    from app.director.agent_leases import AgentLease
    from app.director.director_telemetry import NO_ZERO_TOOL_COMPLETION_FAILED

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    request = AgentRequest(
        content="整理古城灯会资料", request_key="effect-settlement", intent="create_goal",
    )
    model = ScriptedModel(AgentModelResponse(text="Goal recorded."))
    before = NO_ZERO_TOOL_COMPLETION_FAILED._value.get()

    result = await submit(world, thread.id, request, model=model)
    assert result.status == "completed"
    assert NO_ZERO_TOOL_COMPLETION_FAILED._value.get() == before + 1
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None
        assert turn.response_summary["effect"]["no_zero_tool_completion"] == {
            "passed": False,
            "applicable": True,
            "reason": "compared",
            "evidence": {"calls": 0, "requires_tools": True},
        }
        effect = turn.response_summary["effect"]
        assert set(effect) == {
            "no_zero_tool_completion", "utilization_in_band", "schema_share_bounded",
        }
        assert all(
            set(value) == {"passed", "applicable", "reason", "evidence"}
            for value in effect.values()
        )

    replayed = await world.service._lifecycle.finish(
        result.turn_id, AgentLease(), "failed", "duplicate terminal settlement",
    )
    assert replayed.turn_id == result.turn_id and replayed.status == "completed"
    assert NO_ZERO_TOOL_COMPLETION_FAILED._value.get() == before + 1
    _acceptance, request_replay = await replay(
        world, thread.id, request, model=model,
    )
    assert request_replay.turn_id == result.turn_id and request_replay.status == "completed"
    assert NO_ZERO_TOOL_COMPLETION_FAILED._value.get() == before + 1
    assert len(model.calls) == 1


async def test_history_retains_completed_turn_with_more_than_twelve_source_reads(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory.begin() as session:
        original = await session.get(Shot, world.shot_id)
        assert original is not None
        rows = [Shot(
            project_id=original.project_id,
            scene_id=original.scene_id,
            shot_number=index,
            visual_description=f"镜头 {index}",
        ) for index in range(2, 15)]
        session.add_all(rows)
        await session.flush()
        shot_ids = [row.id for row in rows]
    original_answer = "已逐一查看十三个镜头，请保留桥面的构图。"
    model = ScriptedModel(
        *(read_shot(shot_id, f"read-{index}") for index, shot_id in enumerate(shot_ids)),
        AgentModelResponse(text=original_answer),
    )
    first = await submit(world, thread.id, AgentRequest(
        content="逐一核对所有镜头", request_key="deep-history-reads",
    ), model=model)
    assert first.status == "completed" and first.tool_calls == 13
    later = ScriptedModel(AgentModelResponse(text="会保留桥面的构图。"))
    followup = await submit(world, thread.id, AgentRequest(
        content="总结构图要求", request_key="deep-history-followup",
    ), model=later)
    assert followup.status == "completed"
    assert original_answer in [message.content for message in later.calls[0]["messages"]]


async def test_soft_memory_settles_after_more_than_twelve_source_reads(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    async with world.factory.begin() as session:
        original = await session.get(Shot, world.shot_id)
        assert original is not None
        rows = [Shot(
            project_id=original.project_id,
            scene_id=original.scene_id,
            shot_number=index,
            visual_description=f"镜头 {index}",
        ) for index in range(2, 15)]
        session.add_all(rows)
        await session.flush()
        shot_ids = [row.id for row in rows]
    quote = "我偏好桥面构图"
    model = ScriptedModel(
        *(read_shot(shot_id, f"read-{index}") for index, shot_id in enumerate(shot_ids)),
        _memory_reply("已核对十三个镜头。", [_note("preference", "current_user", quote)]),
    )
    result = await submit(world, thread.id, AgentRequest(
        content=f"逐一核对所有镜头并记住：{quote}", request_key="deep-reads-memory",
    ), model=model)
    assert result.status == "completed" and result.tool_calls == 13
    assert result.memory_status == "updated"

@pytest.mark.parametrize("disable", ["forget", "stale", "remove", "replace"])
async def test_personal_creative_skill_is_explicit_scoped_and_revalidated(agent_world, disable):
    world = agent_world
    source = await world.service.open_thread(AgentThreadCreate())
    destination = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    quote = "我偏好素雅画风"
    memory_turn = await submit(world, source.id, AgentRequest(
        content=quote, request_key="personal-preference",
    ), model=ScriptedModel(_memory_reply("已记下。", [
        _note("preference", "current_user", quote),
        _note("constraint", "current_user", quote),
    ])))
    assert memory_turn.memory_status == "updated"
    thread = await world.service.read_thread(source.id)
    assert thread["personal_creative_skill"] is None
    eligible, constraint = thread["memory"].items
    assert eligible.personal_skill_eligible and not constraint.personal_skill_eligible
    save = DirectorPersonalSkillSave(
        source_thread_id=source.id, source_preference_id=eligible.id, expected_version=0,
    )
    with pytest.raises(ConflictError):
        await world.service.update_personal_creative_skill(
            expected_version=0,
            source=save.model_copy(update={"source_preference_id": constraint.id}),
        )
    saved = await world.service.update_personal_creative_skill(expected_version=0, source=save)
    assert saved.version == 1 and saved.status == "active" and saved.quotes == [quote]
    assert saved == (await world.service.read_thread(destination.id))["personal_creative_skill"]
    with pytest.raises(ConflictError):
        await world.service.update_personal_creative_skill(expected_version=0, source=save)

    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        other_project = await session.get(Project, world.other_project_id)
        assert await read_personal_skill(session, project=project, actor_id=uuid4()) is None
        assert await read_personal_skill(
            session, project=other_project, actor_id=world.service.actor_id,
        ) is None

    active_model = ScriptedModel(AgentModelResponse(text=f"我会应用偏好：{quote}。"))
    preferred = await submit(world, destination.id, AgentRequest(
        content="请讨论这个镜头的构图。", request_key="personal-preference-active",
    ), model=active_model)
    assert preferred.status == "completed"
    assert any(
        message.role == "system" and '"personal_creative_skill"' in message.content
        and quote in message.content for message in active_model.calls[0]["messages"]
    )
    if disable == "forget":
        forget = "忘记我之前的画风偏好"
        result = await submit(world, source.id, AgentRequest(
            content=forget, request_key="personal-preference-forgotten",
        ), model=ScriptedModel(_memory_reply("已忘记。", forget=[{
            "item_id": eligible.id,
            "evidence": {"source": "current_user", "quote": forget},
        }])))
        assert result.memory_status == "updated"
    elif disable == "stale":
        async with world.factory.begin() as session:
            project = await session.get(Project, world.service.project_id)
            project.version += 1
    elif disable == "remove":
        removed = await world.service.update_personal_creative_skill(expected_version=1)
        assert removed.version == 2 and removed.status == "removed"
    else:
        new_quote = "我偏好留白构图"
        result = await submit(world, source.id, AgentRequest(
            content=new_quote, request_key="personal-preference-replacement",
        ), model=ScriptedModel(_memory_reply("已记下。", [
            _note("preference", "current_user", new_quote, replaces=[eligible.id]),
        ])))
        assert result.memory_status == "updated"
        items = (await world.service.read_thread(source.id))["memory"].items
        replacement = next(item for item in items if item.personal_skill_eligible)
        updated = await world.service.update_personal_creative_skill(
            expected_version=1, source=DirectorPersonalSkillSave(
                source_thread_id=source.id, source_preference_id=replacement.id, expected_version=1,
            ),
        )
        assert updated.version == 2 and updated.quotes == [new_quote]
    current = (await world.service.read_thread(destination.id))["personal_creative_skill"]
    expected_status = {"remove": "removed", "replace": "active"}.get(disable, "unavailable")
    assert current.status == expected_status and quote not in current.quotes
    if disable in {"stale", "forget"}:
        with pytest.raises(ConflictError):
            await world.service.update_personal_creative_skill(expected_version=1, source=save)
    plain_model = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    plain = await submit(world, destination.id, AgentRequest(
        content="继续讨论这个镜头。", request_key="personal-preference-inactive",
    ), model=plain_model)
    assert plain.status == "completed"
    assert all(quote not in message.content for message in plain_model.calls[0]["messages"])
    if disable == "replace":
        assert any(new_quote in message.content for message in plain_model.calls[0]["messages"])


async def test_soft_memory_invalid_updates_preserve_answer_and_forget_never_reverts(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    first_model = ScriptedModel(_memory_reply("记下两项。", [
        _note("preference", "current_user", "画风素雅"),
        _note("rejection", "current_user", "不要夸张旁白"),
    ]))
    await submit(world, thread.id, AgentRequest(
        content="画风素雅，不要夸张旁白。", request_key="memory-two",
    ), model=first_model)
    inspect = ScriptedModel(AgentModelResponse(text="两个讨论记录仍可用。"))
    await submit(world, thread.id, AgentRequest(
        content="查看偏好", request_key="memory-inspect",
    ), model=inspect)
    entries = _visible_memory(inspect)["items"]
    style_id, rejected_id = entries[0]["id"], entries[1]["id"]
    correction = ScriptedModel(_memory_reply("画风讨论记录已更新。", [
        _note("preference", "current_user", "画风改成明快", replaces=[style_id]),
    ]))
    corrected = await submit(world, thread.id, AgentRequest(
        content="画风改成明快", request_key="memory-correct",
    ), model=correction)
    forget = ScriptedModel(_memory_reply("已移除这条讨论限制。", forget=[{
        "item_id": rejected_id,
        "evidence": {"source": "current_user", "quote": "忘记旁白的限制"},
    }]))
    await submit(world, thread.id, AgentRequest(
        content="忘记旁白的限制", request_key="memory-forget",
    ), model=forget)
    invalid = ScriptedModel(_memory_reply("正常回答仍然保留。", [
        _note("rejection", "h0", "不要夸张旁白"),
    ]))
    result = await submit(world, thread.id, AgentRequest(
        content="继续", request_key="memory-invalid",
    ), model=invalid)
    assert result.status == "completed" and len(invalid.calls) == 1
    assert result.memory_status == "invalid"
    assert "roots" not in result.model_dump_json()
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["status"] == "invalid"
        response = await session.get(
            DirectorMessage, UUID(turn.output_snapshot["assistant_message_id"]),
        )
        assert response.content == "正常回答仍然保留。" and not response.metadata_json
    next_model = ScriptedModel(
        AgentModelResponse(tool_calls=[
            AgentToolCall(
                name="history_search", call_id="forgotten", arguments={"query": "不要夸张旁白"},
            ),
            AgentToolCall(
                name="history_search", call_id="retained", arguments={"query": "画风改成明快"},
            ),
        ]),
        AgentModelResponse(text="继续讨论。"),
    )
    recalled = await submit(world, thread.id, AgentRequest(
        content="查看讨论记录", request_key="memory-final",
    ), model=next_model)
    assert recalled.status == "completed"
    assert [item["quotes"] for item in _visible_memory(next_model)["items"]] == [["画风改成明快"]]
    receipts = {
        message.tool_call_id: json.loads(message.content)
        for message in next_model.calls[1]["messages"] if message.role == "tool"
    }
    assert receipts["forgotten"]["ok"] and receipts["forgotten"]["data"]["hits"] == []
    assert receipts["retained"]["ok"]
    [retained] = receipts["retained"]["data"]["hits"]
    assert retained["turn_id"] == str(corrected.turn_id)
    assert retained["role"] == "user" and retained["excerpt"] == "画风改成明快"
    page = await world.service.read_thread(thread.id)
    assert page["memory"].forgotten_in_last_update == 1
    assert [item.quotes for item in page["memory"].items] == [["画风改成明快"]]
    from app.events.models import EventLog

    async with world.factory() as session:
        event = await session.scalar(select(EventLog).where(
            EventLog.aggregate_id == result.turn_id, EventLog.event_type == "director.memory_audit",
        ))
    assert event is not None and event.payload["status"] == "invalid"
    assert event.payload["reasons"] == turn.response_summary["memory_update"]["reasons"]
    assert set(event.payload) == {"turn_id", "status", "reasons"}


@pytest.mark.parametrize("acceptance, expected", [
    ("同意这个建议", "updated"), ("继续", "invalid"), ("不同意这个建议", "invalid"),
])
async def test_soft_memory_requires_real_user_acceptance_not_silence(
    agent_world, acceptance, expected,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    suggestion = "可以使用克制的旁白。"
    await submit(world, thread.id, AgentRequest(
        content="给我一个叙事建议", request_key="memory-suggest",
    ), model=ScriptedModel(
        _memory_reply(suggestion, [_note("suggestion", "current_answer", suggestion)]),
    ))
    result = await submit(world, thread.id, AgentRequest(
        content=acceptance, request_key="memory-accept",
    ), model=ScriptedModel(
        _memory_reply("这是讨论记录，尚未改变制作方案。", [{
            "kind": "accepted_discussion", "evidence": [
                {"source": "r0", "quote": suggestion},
                {"source": "current_user", "quote": acceptance},
            ],
        }]),
    ))
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["status"] == expected
        assert await session.scalar(select(func.count(DirectorProposal.id))) == 0
        assert await session.scalar(select(func.count(NodeRun.id))) == 0


@pytest.mark.parametrize("thread_scope", ["shot", "project", "project-without-expected"])
async def test_soft_memory_version_change_fences_accepted_turn_before_model_call(
    agent_world, thread_scope,
):
    world = agent_world
    thread = await world.service.open_thread(
        AgentThreadCreate(scope_type="shot", scope_entity_id=world.shot_id)
        if thread_scope == "shot" else AgentThreadCreate(),
    )
    ui_context = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
    remembered = await submit(world, thread.id, AgentRequest(
        content="这个镜头采用克制构图", request_key="memory-shot", ui_context=ui_context,
        expected_versions=(
            {} if thread_scope == "project-without-expected" else {f"shot:{world.shot_id}": 1}
        ),
    ), model=ScriptedModel(_memory_reply("记下构图偏好。", [
        _note("preference", "current_user", "这个镜头采用克制构图"),
    ])))
    assert remembered.memory_status == "updated"
    async with world.factory() as session:
        message = await session.get(DirectorMessage, remembered.assistant_message_id)
        [note] = message.metadata_json["conversation_memory"]["entries"]
        assert note["stability"] == "scoped" and note["scope_type"] == "shot"
        assert note["observed_versions"][f"shot:{world.shot_id}"] == 1
    next_model = ScriptedModel(AgentModelResponse(text="不应发送。"))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="继续", request_key="memory-version", ui_context=ui_context,
    ), model=next_model)
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        shot.version += 1
        await session.commit()
    stale = await execute(world, accepted, model=next_model)
    assert stale.status == "stale" and next_model.calls == []


@pytest.mark.parametrize("remembered", [False, True], ids=["history-root", "replaced-memory-root"])
async def test_accepted_memory_inherits_original_tool_versions_across_turns(
    agent_world, remembered,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    suggestion = "这个镜头可以采用克制的构图。"
    first = await submit(world, thread.id, AgentRequest(
        content="先查看镜头再提出建议", request_key="version-root-suggestion",
    ), model=ScriptedModel(
        read_shot(world.shot_id),
        _memory_reply(suggestion, [_note("suggestion", "current_answer", suggestion)])
        if remembered else AgentModelResponse(text=suggestion),
    ))
    assert first.status == "completed"
    replaces = []
    if remembered:
        async with world.factory() as session:
            message = await session.get(DirectorMessage, first.assistant_message_id)
            replaces = [message.metadata_json["conversation_memory"]["entries"][0]["id"]]
    accepted = await submit(world, thread.id, AgentRequest(
        content="同意这个建议", request_key="version-root-accept",
    ), model=ScriptedModel(_memory_reply("记下讨论结论。", [{
        "kind": "accepted_discussion", "replaces": replaces, "evidence": [
            {"source": "r0" if remembered else "h1", "quote": suggestion},
            {"source": "current_user", "quote": "同意这个建议"},
        ],
    }])))
    assert accepted.memory_status == "updated"
    async with world.factory() as session:
        message = await session.get(DirectorMessage, accepted.assistant_message_id)
        [entry] = message.metadata_json["conversation_memory"]["entries"]
        assert entry["observed_versions"][f"shot:{world.shot_id}"] == 1
        assert entry["roots"][0]["turn_id"] == str(first.turn_id)
        assert entry["producer_turn_id"] == str(accepted.turn_id)
        assert await session.scalar(select(func.count(DirectorToolCall.id)).where(
            DirectorToolCall.turn_id == accepted.turn_id,
        )) == 0
    waiting_model = ScriptedModel(AgentModelResponse(text="不得发送旧结论。"))
    waiting = await accept_turn(world, thread.id, AgentRequest(
        content="继续讨论", request_key="version-root-waiting",
    ), model=waiting_model)
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        shot.version += 1
        await session.commit()
    stale = await execute(world, waiting, model=waiting_model)
    assert stale.status == "stale" and waiting_model.calls == []
    fresh_model = ScriptedModel(AgentModelResponse(text="应重新核对镜头。"))
    await submit(world, thread.id, AgentRequest(
        content="检查讨论记录", request_key="version-root-fresh",
    ), model=fresh_model)
    assert _visible_memory(fresh_model)["items"] == []
    assert _visible_memory(fresh_model)["invalidated_items"] == 1
    assert len(_visible_memory(fresh_model)["stale_items"]) == 1
    page = await world.service.read_thread(thread.id)
    assert [item.status for item in page["memory"].items] == ["stale"]


async def test_historical_tool_version_cannot_be_rebased_by_a_new_read(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    suggestion = "按先前镜头设计保留构图。"
    await submit(world, thread.id, AgentRequest(
        content="查看原镜头设计", request_key="conflicting-root-original",
    ), model=ScriptedModel(read_shot(world.shot_id), AgentModelResponse(text=suggestion)))
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        shot.version += 1
        await session.commit()
    updated = await submit(world, thread.id, AgentRequest(
        content="同意这个建议，也查看现在的镜头", request_key="conflicting-root-current",
    ), model=ScriptedModel(read_shot(world.shot_id), _memory_reply("本轮正常回答。", [{
        "kind": "accepted_discussion", "evidence": [
            {"source": "h1", "quote": suggestion},
            {"source": "current_user", "quote": "同意这个建议，也查看现在的镜头"},
        ],
    }])))
    assert updated.status == "completed" and updated.memory_status == "invalid"
    async with world.factory() as session:
        message = await session.get(DirectorMessage, updated.assistant_message_id)
        assert message.content == "本轮正常回答。" and not message.metadata_json


async def test_old_acceptance_cannot_approve_a_new_assistant_memory_suggestion(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    await submit(world, thread.id, AgentRequest(
        content="同意这个建议", request_key="memory-earlier-acceptance",
    ), model=ScriptedModel(AgentModelResponse(text="先保留这次讨论。")))
    new_suggestion = "可以转为热烈画风。"
    result = await submit(world, thread.id, AgentRequest(
        content="再提出一个新建议", request_key="memory-reversed-acceptance",
    ), model=ScriptedModel(_memory_reply(new_suggestion, [{
        "kind": "accepted_discussion", "evidence": [
            {"source": "h0", "quote": "同意这个建议"},
            {"source": "current_answer", "quote": new_suggestion},
        ],
    }])))
    assert result.status == "completed"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["status"] == "invalid"
        assert await session.scalar(select(func.count(DirectorMessage.id)).where(
            DirectorMessage.metadata_json["conversation_memory"].as_string().is_not(None),
        )) == 0


def _selected_research_fixture(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(allowed=True, original_reads=[], rechecked_models=[])
    admission = AdmissionDecision(
        allowed=True, mode="fixture", purpose="research_text",
        required_purposes=("research_text", "director_text"),
        policy_revision_id=None, policy_revision=1, destination_revision_id=uuid4(),
        processing_location="local", reason_code="ALLOWED",
    )
    grants = {"fixture": "frozen-eligibility"}

    async def discussion(_session, _project, ref, resolution, *, actor_id, expected=None):
        basis = {
            "ref": ref.model_dump(mode="json"), "model": dict(resolution),
            "source_grants": grants, "egress": admission.evidence(),
        }
        state.original_reads.append((ref, expected is not None))
        assert expected is None or expected == basis
        evidence = '{"body":"ORIGINAL-ATTACHMENT-BODY"}' if expected else None
        return basis, admission, evidence

    async def authorizes(
        _session, *, project, actor_id, snapshot, resolution, current_submission=False,
    ):
        if current_submission:
            assert snapshot["model"] == resolution
        assert snapshot["source_grants"] == grants
        state.rechecked_models.append(resolution["model_id"])
        if not state.allowed:
            raise ValidationAppError("Synthetic source permission was withdrawn")
        return {"source_grants": grants, "egress": admission.evidence()}

    monkeypatch.setattr("app.director.research_discussion.read_discussion", discussion)
    monkeypatch.setattr("app.director.agent_media_sources.require_discussion_source", authorizes)
    return state


async def test_soft_memory_inherits_research_permission_and_revocation_blocks_next_send(
    agent_world, monkeypatch,
):
    world = agent_world
    permissions = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    note = "研究讨论偏好保持克制"
    first = await submit(world, thread.id, AgentRequest(
        content=note, request_key="memory-source", research_ref=ResearchDiscussionRef(
            result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        ),
    ), model=ScriptedModel(_memory_reply(
        "记下讨论偏好。", [_note("preference", "current_user", note)],
    )))
    assert first.status == "completed"
    later = ScriptedModel(AgentModelResponse(text="不应发送。"))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="继续", request_key="memory-revoked",
    ), model=later)
    permissions.allowed = False
    result = await execute(world, accepted, model=later)
    assert result.status == "stale" and later.calls == []
    fresh = ScriptedModel(AgentModelResponse(text="需要重新核对资料许可。"))
    await submit(world, thread.id, AgentRequest(
        content="查看讨论记录", request_key="memory-fresh",
    ), model=fresh)
    assert _visible_memory(fresh)["items"] == []
    assert _visible_memory(fresh)["invalidated_items"] == 1
    assert "ORIGINAL-ATTACHMENT-BODY" not in str(fresh.calls)


async def test_history_root_memory_keeps_original_research_dependencies(agent_world, monkeypatch):
    world = agent_world
    permissions = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    suggestion = "资料讨论可采用克制的叙事。"
    original = await submit(world, thread.id, AgentRequest(
        content="讨论资料的叙事方式", request_key="history-source-original",
        research_ref=ResearchDiscussionRef(
            result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        ),
    ), model=ScriptedModel(AgentModelResponse(text=suggestion)))
    assert original.memory_status == "missing"
    accepted = await submit(world, thread.id, AgentRequest(
        content="同意这个建议", request_key="history-source-accepted",
    ), model=ScriptedModel(_memory_reply("保留这次讨论结论。", [{
        "kind": "accepted_discussion", "evidence": [
            {"source": "h1", "quote": suggestion},
            {"source": "current_user", "quote": "同意这个建议"},
        ],
    }])))
    assert accepted.memory_status == "updated"
    async with world.factory() as session:
        origin = await session.get(DirectorTurn, original.turn_id)
        message = await session.get(DirectorMessage, accepted.assistant_message_id)
        [entry] = message.metadata_json["conversation_memory"]["entries"]
        assert entry["sources"] == origin.response_summary["source_basis"]
        assert entry["sources"]["origins"][0]["turn_id"] == str(original.turn_id)
    model = ScriptedModel(AgentModelResponse(text="不得发送撤权资料派生结论。"))
    queued = await accept_turn(world, thread.id, AgentRequest(
        content="继续讨论", request_key="history-source-revoked",
    ), model=model)
    permissions.allowed = False
    rejected = await execute(world, queued, model=model)
    assert rejected.status == "stale" and model.calls == []


async def test_proposal_response_can_record_memory_without_an_extra_model_call(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="memory-read-shot", name="shot_get", arguments={"shot_id": str(world.shot_id)},
        )]),
        _memory_reply("", [_note("preference", "current_user", "画风保持素雅")]).model_copy(update={
            "tool_calls": [AgentToolCall(
                call_id="memory-propose-shot", name="shot_prompt_propose", arguments={"shots": [{
                    "shot_id": str(world.shot_id), "expected_version": 1,
                    "image_prompt": "An understated view of the documented bridge.",
                    "rationale": "Keep the original architecture.",
                }]},
            )],
        }),
    )
    result = await submit(world, thread.id, AgentRequest(
        content="画风保持素雅，请给出镜头建议", request_key="memory-proposal",
    ), model=model)
    assert result.status == "completed" and len(model.calls) == 2 and result.proposal_ids
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["status"] == "updated"
        assert await session.scalar(select(func.count(NodeRun.id))) == 0


@pytest.mark.parametrize("stop_reason", ["length", "content_filter", "refusal"])
async def test_incomplete_responses_never_activate_conversation_memory(agent_world, stop_reason):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    response = _memory_reply("不应保存。", [_note("preference", "current_user", "采用素雅画风")])
    model = ScriptedModel(response.model_copy(update={"stop_reason": stop_reason}))
    result = await submit(world, thread.id, AgentRequest(
        content="采用素雅画风", request_key="memory-incomplete",
    ), model=model)
    assert result.status == "failed" and len(model.calls) == 1
    assert result.memory_status is None
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorMessage.id)).where(
            DirectorMessage.metadata_json["conversation_memory"].as_string().is_not(None),
        )) == 0


async def test_memory_selection_is_validated_once_per_turn_across_repeated_guards(
    agent_world, monkeypatch,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    await submit(world, thread.id, AgentRequest(
        content="我偏好素雅画风", request_key="memory-cache-first",
    ), model=ScriptedModel(_memory_reply("已记下这个偏好。", [
        _note("preference", "current_user", "我偏好素雅画风"),
    ])))
    validations: list[int] = []
    guards: list[int] = []
    original_guard = world.service._context.guard

    async def counted_select(*args, **kwargs):
        validations.append(1)
        return await real_select_memory(*args, **kwargs)

    async def counted_guard(*args, **kwargs):
        guards.append(1)
        return await original_guard(*args, **kwargs)

    model = ScriptedModel(read_shot(world.shot_id), _memory_reply("按你的偏好继续。", []))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="查看镜头", request_key="memory-cache-second",
    ), model=model)
    with monkeypatch.context() as scoped:
        scoped.setattr("app.director.agent_memory.select_memory", counted_select)
        scoped.setattr(world.service._context, "guard", counted_guard)
        result = await execute(world, accepted, model=model)
    assert result.status == "completed" and len(model.calls) == 2
    # Two model steps, one tool step and the completion each re-guard the turn.
    assert len(guards) >= 4
    assert len(validations) == 1
    assert [item["quotes"] for item in _visible_memory(model)["items"]] == [["我偏好素雅画风"]]
    third = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="继续", request_key="memory-cache-third",
    ), model=third)
    with monkeypatch.context() as scoped:
        scoped.setattr("app.director.agent_memory.select_memory", counted_select)
        await execute(world, accepted, model=third)
    assert len(validations) == 2


@pytest.mark.parametrize(
    ("content", "items", "expected"),
    [
        ("画风素雅", [_note("preference", "current_answer", "正常回答仍然保留。")],
         "preference_without_user_wording"),
        ("这个镜头已生成", [_note("preference", "current_user", "这个镜头已生成")],
         "production_fact_not_memory"),
        ("画风素雅", [_note("preference", "h9", "画风素雅")], "evidence_quote_invalid"),
        ("画风素雅", [_note("preference", "current_user", "画风素雅", replaces=["missing"])],
         "replacement_unavailable"),
        ("画风素雅", [_note("mystery", "current_user", "画风素雅")], "malformed_update"),
    ],
    ids=[
        "assistant-only-preference", "production-fact", "unknown-source",
        "missing-replacement", "malformed-kind",
    ],
)
async def test_rejected_note_updates_record_one_bounded_reason(
    agent_world, content, items, expected,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    answer = "正常回答仍然保留。"
    model = ScriptedModel(_memory_reply(answer, items))
    result = await submit(world, thread.id, AgentRequest(
        content=content, request_key=f"memory-reason-{expected}",
    ), model=model)
    assert result.status == "completed" and result.memory_status == "invalid"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        audit = turn.response_summary["memory_update"]
        assert audit["status"] == "invalid"
        assert audit["reasons"] == [expected]
        assert content not in json.dumps(audit, ensure_ascii=False)
        response = await session.get(DirectorMessage, result.assistant_message_id)
        assert response.content == answer and not response.metadata_json


async def test_forget_without_user_wording_records_its_reason(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    await submit(world, thread.id, AgentRequest(
        content="画风素雅", request_key="memory-forget-reason-first",
    ), model=ScriptedModel(_memory_reply("记下画风偏好。", [
        _note("preference", "current_user", "画风素雅"),
    ])))
    inspect = ScriptedModel(AgentModelResponse(text="查看讨论记录。"))
    await submit(world, thread.id, AgentRequest(
        content="查看讨论记录", request_key="memory-forget-reason-inspect",
    ), model=inspect)
    [entry] = _visible_memory(inspect)["items"]
    result = await submit(world, thread.id, AgentRequest(
        content="继续", request_key="memory-forget-reason-second",
    ), model=ScriptedModel(_memory_reply("回答仍然保留。", forget=[{
        "item_id": entry["id"],
        "evidence": {"source": "current_user", "quote": "继续"},
    }])))
    assert result.status == "completed" and result.memory_status == "invalid"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["memory_update"]["reasons"] == [
            "forget_without_user_wording",
        ]


async def test_unavailable_note_history_keeps_the_produced_answer(agent_world, monkeypatch):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    await submit(world, thread.id, AgentRequest(
        content="我偏好素雅画风", request_key="memory-advisory-first",
    ), model=ScriptedModel(_memory_reply("已记下这个偏好。", [
        _note("preference", "current_user", "我偏好素雅画风"),
    ])))
    answer = "正常回答仍然保留。"
    answered = {"value": False}
    original_step = world.service._model_calls.model_step
    original_history = world.service._context.model_history

    async def mark_answered(*args, **kwargs):
        response = await original_step(*args, **kwargs)
        answered["value"] = True
        return response

    async def unavailable_history(*args, **kwargs):
        if answered["value"]:
            raise AgentHistoryInvalid("historical window is no longer readable")
        return await original_history(*args, **kwargs)

    monkeypatch.setattr(world.service._model_calls, "model_step", mark_answered)
    monkeypatch.setattr(world.service._context, "model_history", unavailable_history)
    model = ScriptedModel(_memory_reply(answer, [
        _note("preference", "current_user", "画风改成明快"),
    ]))
    result = await submit(world, thread.id, AgentRequest(
        content="画风改成明快", request_key="memory-advisory-second",
    ), model=model)
    # The advisory note still reached the model; only its finalization failed.
    assert [item["quotes"] for item in _visible_memory(model)["items"]] == [["我偏好素雅画风"]]
    assert result.status == "completed" and result.memory_status == "invalid"
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        audit = turn.response_summary["memory_update"]
        assert audit["status"] == "invalid"
        assert audit["reasons"] == ["history_unavailable"]
        response = await session.get(DirectorMessage, result.assistant_message_id)
        assert response.content == answer and not response.metadata_json
        assert await session.scalar(select(func.count(DirectorMessage.id)).where(
            DirectorMessage.metadata_json["conversation_memory"].as_string().is_not(None),
        )) == 1


async def test_formal_story_read_reuses_original_apply_sources_across_threads(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.director.agent_history import load_agent_history
    from app.director.agent_sources import read_formal_story_refs
    from app.director.agent_tools import ToolContext, ToolExecutor
    from app.director.business_flow_worker import _advance_complete_film
    from app.director.complete_film_plan import STORY_FLOW_KEY
    from app.director.master_run_models import DirectorMasterRunPlan
    from app.director.master_runs import MasterRunService
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.shared.story_provenance import StoryEntityVersion
    from app.workers.complete_film import execute_complete_film_step

    world = replace(agent_world, service=DirectorAgentService(
        agent_world.factory, actor_id=agent_world.service.actor_id,
        workspace_id=agent_world.service.workspace_id, project_id=agent_world.other_project_id,
    ))
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        assert project is not None
        project.work_type, project.planned_episode_count = "single_comic", 1
        await session.commit()

    permissions = _selected_research_fixture(monkeypatch)
    file_id, subject, declaration = uuid4(), uuid4(), uuid4()

    async def frozen_timelines(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    async def allow_local_render(_session, *, basis, **kwargs):
        [source] = basis.origins
        return (MediaContextSourceGrant(
            origin_turn_id=source.turn_id, origin_snapshot_hash=source.snapshot_hash,
            input_role="context:0", file_revision_id=file_id, content_hash="f" * 64,
            source_revisions={subject: declaration},
        ),)

    monkeypatch.setattr("app.director.master_run_film_scope.freeze_timeline", frozen_timelines)
    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_media_context_sources", allow_local_render,
    )
    source_thread = await world.service.open_thread(AgentThreadCreate())
    story = (
        "# Episode 1 — Bridge\n## Scene 1 — Bridge / day\n"
        "场景完成证据。\n### Shot 1 — wide\nVisual: FORMAL-PROTECTED-SHOT\n"
        "Dialogue: The old bridge."
    )
    first = await submit(world, source_thread.id, AgentRequest(
        request_key="formal-source", content="制作一集", intent="create_goal",
        research_ref=ResearchDiscussionRef(
            result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        ),
    ), model=ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
        call_id="propose-formal", name="project_delivery_plan_propose", arguments={
            "complete_film": {"title": "桥", "episodes": [{
                "episode_number": 1, "title": "桥", "story_markdown": story,
                "clips": [{"source": {
                    "kind": "public_material", "publication_id": str(uuid4()),
                    "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4()),
                }, "duration_seconds": 2}],
            }]}, "max_provider_calls": 0,
        },
    )])))
    assert first.plan_id is not None
    [proposal_id] = first.proposal_ids
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        user = await session.get(User, world.service.actor_id)
        plan = await session.get(DirectorMasterRunPlan, first.plan_id)
        assert project is not None and user is not None and plan is not None
        applied = await ProposalService(session, actor=user).partial_apply(
            project=project, proposal_id=proposal_id,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=plan.decision_ref, decision="accepted",
            )]),
        )
        assert applied.accepted == [plan.decision_ref]
        flows = MasterRunService(session, actor=user, project=project)._flows()
        [flow] = [item for item in await flows.list_for_run(plan.master_run_id)
                  if item.flow_key == STORY_FLOW_KEY]
        for _ in range(2):
            await _advance_complete_film(
                session, actor=user, project=project, service=flows, instance=flow,
                execute_step=execute_complete_film_step,
            )
        assert flow.status == "succeeded"
        episode = await session.scalar(select(Episode).where(Episode.project_id == project.id))
        assert episode is not None
        episode_refs = await read_formal_story_refs(
            session, project=project, actor_id=user.id, members=[StoryEntityVersion(
                kind="episode", id=episode.id, version=episode.version,
            )],
        )
        assert len(episode_refs) == 1 and episode_refs[0].observed.kind == "episode"
        shot = await session.scalar(select(Shot).where(Shot.project_id == project.id))
        assert shot is not None and shot.visual_description == "FORMAL-PROTECTED-SHOT"
        shot.version += 1
        scene_id, shot_id, observed_version = shot.scene_id, shot.id, shot.version
        await session.commit()

    other_thread = await world.service.open_thread(AgentThreadCreate(
        scope_type="scene", scope_entity_id=scene_id,
    ))
    assert other_thread.id != source_thread.id
    bare = await ToolExecutor(world.factory).execute(
        name="shot_get", arguments={"shot_id": str(shot_id)}, call_id="bare",
        context=ToolContext(
            actor_id=world.service.actor_id, workspace_id=world.service.workspace_id,
            project_id=world.service.project_id, thread_id=other_thread.id, turn_id=uuid4(),
            scope_type="scene", scope_entity_id=scene_id,
        ),
    )
    assert not bare.ok and bare.data is None

    for index, thread in enumerate((source_thread, other_thread)):
        model = ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="formal-page", name="shots_list", arguments={"scene_id": str(scene_id)},
        )]), AgentModelResponse(text=f"FORMAL-DERIVED-{index}"))
        read = await submit(world, thread.id, AgentRequest(
            content="读取正式分镜", request_key=f"formal-read-{index}",
        ), model=model)
        assert read.status == "completed" and len(model.calls) == 2
        assert "FORMAL-PROTECTED-SHOT" in str(model.calls[1]["messages"])
        assert "ORIGINAL-ATTACHMENT-BODY" not in str(model.calls[1]["messages"])
        async with world.factory() as session:
            saved = await session.get(DirectorTurn, read.turn_id)
            assert saved is not None
            receipt = saved.response_summary["tool_source_bases"]["formal-page"]
            [binding] = receipt["formal_story_reads"]
            assert binding["observed"]["version"] == observed_version
            assert binding["applied"]["version"] < observed_version
            assert binding["plan_id"] == str(first.plan_id)
            assert any(origin.get("formal_read") == binding
                       for origin in saved.response_summary["source_basis"]["origins"])

    continuing = ScriptedModel(AgentModelResponse(text="Continue within the formal facts."))
    await submit(world, other_thread.id, AgentRequest(
        content="继续", request_key="formal-history",
    ), model=continuing)
    assert "FORMAL-DERIVED-1" in str(continuing.calls[0]["messages"])

    async with world.factory() as session:
        old = await session.get(DirectorTurn, read.turn_id)
        stored = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == read.turn_id, DirectorToolCall.call_id == "formal-page",
        ))
        project = await session.get(Project, world.service.project_id)
        assert old is not None and stored is not None and project is not None
        legacy_basis = {"version": "agent_source_basis_v1", "origins": []}
        old.response_summary = {
            **old.response_summary, "source_basis": legacy_basis,
            "tool_source_bases": {"formal-page": {
                "result_hash": stored.result["result_hash"], "source_basis": legacy_basis,
            }},
        }
        with pytest.raises(ValidationAppError, match="无法核对工具回执的来源"):
            await world.service._sources.checked_tool_sources(
                session, project=project, turn=old, name=stored.tool_name,
                call_id=stored.call_id, receipt=stored.result,
            )
        await session.commit()
    old_window = ScriptedModel(AgentModelResponse(text="I will use verified facts."))
    await submit(world, other_thread.id, AgentRequest(
        content="再继续", request_key="formal-legacy-history",
    ), model=old_window)
    assert "FORMAL-DERIVED-1" not in str(old_window.calls[0]["messages"])

    edit_model = ScriptedModel(
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="read-applied-shot", name="shot_get", arguments={"shot_id": str(shot_id)},
        )]),
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="new-image-prompt", name="shot_prompt_propose", arguments={"shots": [{
                "shot_id": str(shot_id), "expected_version": observed_version,
                "image_prompt": "AI-SOURCE-PROMPT", "rationale": "延续已采用的镜头构图。",
            }]},
        )]),
    )
    proposed = await submit(world, other_thread.id, AgentRequest(
        content="读取正式镜头后提出新的画面提示", request_key="formal-ai-edit",
    ), model=edit_model)
    assert len(edit_model.calls) == 2
    assert "FORMAL-PROTECTED-SHOT" in str(edit_model.calls[1]["messages"])
    assert "ORIGINAL-ATTACHMENT-BODY" not in str(edit_model.calls[1]["messages"])
    [generated_proposal] = proposed.proposal_ids
    [generated_item] = proposed.proposal_item_ids
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        user = await session.get(User, world.service.actor_id)
        assert project is not None and user is not None
        approved = await ProposalService(session, actor=user).partial_apply(
            project=project, proposal_id=generated_proposal,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=generated_item, decision="accepted",
            )]),
        )
        assert approved.accepted == [generated_item]
        await session.commit()

    def read_edited_story() -> ScriptedModel:
        return ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="edited-plot", name="shot_get", arguments={"shot_id": str(shot_id)},
        )]), AgentModelResponse(text="已核对读取得到的画面提示。"))

    edited_model = read_edited_story()
    edited = await submit(world, source_thread.id, AgentRequest(
        content="读取更新后的镜头", request_key="formal-edited-read",
    ), model=edited_model)
    assert "AI-SOURCE-PROMPT" in str(edited_model.calls[1]["messages"])
    async with world.factory() as session:
        saved = await session.get(DirectorTurn, edited.turn_id)
        assert saved is not None
        [applied_ref, edited_ref] = saved.response_summary[
            "tool_source_bases"
        ]["edited-plot"]["formal_story_reads"]
        assert applied_ref["plan_id"] == str(first.plan_id)
        assert edited_ref["source_turn_id"] == str(proposed.turn_id)
        assert edited_ref["proposal_item_id"] == str(generated_item)
        origin = await session.get(DirectorTurn, proposed.turn_id)
        assert origin is not None
        origin.response_summary = {
            key: value for key, value in origin.response_summary.items() if key != "source_basis"
        }
        await session.commit()

    unproven = read_edited_story()
    await submit(world, other_thread.id, AgentRequest(
        content="核对来源证据缺失的镜头", request_key="formal-unproven-generated",
    ), model=unproven)
    assert all("AI-SOURCE-PROMPT" not in str(call["messages"]) for call in unproven.calls)

    permissions.allowed = False
    denied = ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
        call_id="withheld", name="shot_get", arguments={"shot_id": str(shot_id)},
    )]), AgentModelResponse(text="暂时无法读取。"))
    await submit(world, other_thread.id, AgentRequest(
        content="重新读取镜头", request_key="formal-withdrawn",
    ), model=denied)
    assert all("FORMAL-PROTECTED-SHOT" not in str(call["messages"]) for call in denied.calls)
    assert all("FORMAL-DERIVED-1" not in str(call["messages"]) for call in denied.calls)
    async with world.factory() as session:
        history = await load_agent_history(
            session, project_id=world.service.project_id, thread_id=other_thread.id,
            offset_groups=4,
        )
        assert "FORMAL-DERIVED-1" in str(history.messages)


@pytest.mark.parametrize("kind", ["research", "knowledge"])
async def test_derived_history_keeps_sources_across_turns_and_fences_the_submission_marker(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    world = agent_world
    permissions = _selected_research_fixture(monkeypatch)
    thread = await world.service.open_thread(AgentThreadCreate())
    source_ref = (
        {"research_ref": ResearchDiscussionRef(
            result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        )}
        if kind == "research" else {"knowledge_ref": KnowledgeDiscussionRef(
            reference_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
        )}
    )
    source = await submit(
        world, thread.id, AgentRequest(content="Discuss selected material", request_key="source",
                                       **source_ref),
        model=ScriptedModel(AgentModelResponse(text="PROTECTED-FIRST-REPLY")),
    )
    assert source.status == "completed"
    for index, previous in enumerate(("PROTECTED-FIRST-REPLY", "PROTECTED-DERIVED-0")):
        model = ScriptedModel(AgentModelResponse(text=f"PROTECTED-DERIVED-{index}"))
        model.resolution = {**model.resolution, "model_id": f"historical-{index}"}
        derived = await submit(
            world, thread.id,
            AgentRequest(content="Continue in your own words", request_key=f"derived-{index}"),
            model=model,
        )
        assert derived.status == "completed" and previous in str(model.calls[0]["messages"])
        assert "ORIGINAL-ATTACHMENT-BODY" not in str(model.calls[0]["messages"])
        assert "images" not in model.calls[0]
        async with world.factory() as session:
            saved = await session.get(DirectorTurn, derived.turn_id)
            assert saved is not None
            [origin] = saved.response_summary["source_basis"]["origins"]
            assert origin["turn_id"] == str(source.turn_id) and origin["kind"] == "research"
            assert "research" not in saved.intent_snapshot and "vision" not in saved.intent_snapshot
            invocation = await session.scalar(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == derived.turn_id,
            ))
            assert invocation is not None
            [proof] = invocation.request_snapshot["source_admissions"]
            assert proof["origin"] == origin and proof["egress"]["decision"] == "allowed"
            assert "ORIGINAL-ATTACHMENT-BODY" not in str(proof)
    assert {"historical-0", "historical-1"} <= set(permissions.rechecked_models)
    assert len(permissions.original_reads) == 2

    marker_model = ScriptedModel()
    accepted = await accept_turn(
        world, thread.id, AgentRequest(content="One more detail", request_key="at-marker"),
        model=marker_model,
    )
    start = world.service._model_calls.model_step

    async def revoke_before_marker(*args, **kwargs):
        permissions.allowed = False
        return await start(*args, **kwargs)

    with monkeypatch.context() as at_marker:
        at_marker.setattr(world.service._model_calls, "model_step", revoke_before_marker)
        denied = await execute(world, accepted, model=marker_model)
    assert denied.stop_reason == "context_stale" and not marker_model.calls
    async with world.factory() as session:
        assert await session.scalar(select(DirectorInvocation.id).where(
            DirectorInvocation.turn_id == denied.turn_id,
        )) is None
        assert await session.scalar(select(DirectorMessage.content).where(
            DirectorMessage.turn_id == source.turn_id, DirectorMessage.role == "assistant",
        )) == "PROTECTED-FIRST-REPLY"

    fresh_model = ScriptedModel(AgentModelResponse(text="Start a fresh, source-free discussion"))
    fresh = await submit(
        world, thread.id, AgentRequest(content="We can start fresh", request_key="after-revoked"),
        model=fresh_model,
    )
    assert fresh.status == "completed" and "PROTECTED-" not in str(fresh_model.calls[0]["messages"])


def read_shot(shot_id: UUID, call_id: str = "read-shot") -> AgentModelResponse:
    return AgentModelResponse(
        tool_calls=[
            AgentToolCall(
                call_id=call_id,
                name="shot_get",
                arguments={"shot_id": str(shot_id)},
            )
        ],
        usage={"input_tokens": 5, "output_tokens": 3},
    )


@pytest.mark.parametrize("intent", ["conversation", "create_goal"])
async def test_real_tool_result_reaches_model_and_answer_is_durable(
    agent_world: AgentWorld, intent,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        read_shot(world.shot_id),
        AgentModelResponse(text="The bridge shot is ready."),
    )
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read my shot", request_key="read-1", intent=intent),
        model=model,
    )
    assert result.status == "completed" and result.model_calls == 2 and result.tool_calls == 1
    assert result.assistant_message_id is not None
    messages = model.calls[1]["messages"]
    tool_messages = [message for message in messages if message.role == "tool"]
    assert len(tool_messages) == 1 and tool_messages[0].tool_call_id == "read-shot"
    assert "documented stone bridge" in tool_messages[0].content
    async with world.factory() as session:
        invocations = list(await session.scalars(select(DirectorInvocation)))
        audits = list(await session.scalars(select(DirectorToolCall)))
        assert len(invocations) == 2 and all(row.status == "completed" for row in invocations)
        assert len(audits) == 1 and audits[0].result["ok"] is True
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None
        effect = turn.response_summary["effect"]["no_zero_tool_completion"]
        if intent == "create_goal":
            assert effect["passed"] is True and effect["evidence"]["successful_calls"] == 1
        else:
            assert effect["passed"] is None and effect["applicable"] is False
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
        shot = await session.get(Shot, world.shot_id)
        assert shot and shot.version == 1 and shot.image_prompt == ""
    transcript = await world.service.read_thread(thread.id)
    assert [row["role"] for row in transcript["messages"]] == ["user", "assistant"]


async def test_a_question_is_saved_with_its_answer_and_a_tapped_choice_is_an_ordinary_message(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    asked = ScriptedModel(AgentModelResponse(text=json.dumps({
        "protocol": "dramaforge_reply_v1", "answer": "第 3 集结尾想要哪种处理？",
        "question": {"options": ["留下悬念", "明确收束", "保持原样，只加快节奏"]},
    }, ensure_ascii=False)))
    first = await submit(
        world, thread.id, AgentRequest(content="帮我改第 3 集的结尾", request_key="ask-1"),
        model=asked,
    )
    assert first.status == "completed"
    question = DirectorQuestion.model_validate({
        "options": ["留下悬念", "明确收束", "保持原样，只加快节奏"],
    })
    page = await world.service.read_thread(thread.id)
    assert [(row["role"], row["question"]) for row in page["messages"]] == [
        ("user", None), ("assistant", question),
    ]
    message_id = page["messages"][1]["id"]
    for extra in ({"intent": "create_goal"}, {"memory_scope": "project"},
                  {"resume_policy": "auto_on_checkpoint"}):
        with pytest.raises(ValidationError):
            AgentRequest(content="明确收束", request_key="unsafe",
                         question_message_id=message_id, **extra)
    for changes in ({"content": "确认生成"}, {"question_message_id": uuid4()},
                    {"ui_context": {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}},
                    {"expected_versions": {f"shot:{world.shot_id}": 1}}):
        data = {"content": "明确收束", "request_key": "invalid",
                "question_message_id": message_id, **changes}
        with pytest.raises(ConflictError, match="问题"):
            await world.service.accept(thread.id, AgentRequest(**data), model=asked)
    reply = AgentRequest(content="明确收束", request_key="answer-1", question_message_id=message_id)
    model = ScriptedModel(AgentModelResponse(text="好的，按明确收束来改。"))
    answered = await submit(world, thread.id, reply, model=model)
    assert answered.status == "completed"
    same, created = await world.service.accept(thread.id, reply, model=model)
    assert not created and same.turn_id == answered.turn_id
    with pytest.raises(ConflictError, match="问题"):
        await world.service.accept(thread.id, reply.model_copy(update={"request_key": "again"}),
                                   model=model)
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, answered.turn_id)
        assert turn.master_run_id is None and turn.intent_snapshot["purpose"] == "discussion"
        assert turn.intent_snapshot["tools"] and all(
            tool["risk"] == "READ" for tool in turn.intent_snapshot["tools"]
        )
        assert len(model.calls) == 1
    page = await world.service.read_thread(thread.id)
    assert [(row["role"], row["content"], row["question"]) for row in page["messages"]] == [
        ("user", "帮我改第 3 集的结尾", None),
        ("assistant", "第 3 集结尾想要哪种处理？", question),
        ("user", "明确收束", None),
        ("assistant", "好的，按明确收束来改。", None),
    ]
    async with world.factory() as session:
        stored = await session.get(DirectorMessage, page["messages"][1]["id"])
        stored.metadata_json = {**stored.metadata_json, "question": {"options": ["只剩一项"]}}
        await session.commit()
    # Unreadable saved choices leave the plain answer instead of failing the whole thread.
    assert (await world.service.read_thread(thread.id))["messages"][1]["question"] is None


async def test_the_model_is_told_the_current_time_and_when_each_earlier_turn_happened(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    def time_context(model: ScriptedModel) -> dict[str, object]:
        for message in model.calls[0]["messages"]:
            if message.role != "system":
                continue
            try:
                row = json.loads(message.content)
            except ValueError:
                continue
            if isinstance(row, dict) and "now" in row:
                return row
        raise AssertionError("the model was not told the current time")

    first_model = ScriptedModel(AgentModelResponse(text="先保留悬念。"))
    first = await submit(
        world, thread.id, AgentRequest(content="结尾想要哪种处理？", request_key="time-1"),
        model=first_model,
    )
    second_model = ScriptedModel(AgentModelResponse(text="按上周那版来。"))
    second = await submit(
        world, thread.id,
        AgentRequest(content="就按下周聊的来", request_key="time-2", utc_offset_minutes=480),
        model=second_model,
    )
    assert first.status == second.status == "completed"
    opening = time_context(first_model)
    assert "history_range" not in opening and "utc_offset_minutes" not in opening
    later = time_context(second_model)
    async with world.factory() as session:
        first_turn = await session.get(DirectorTurn, first.turn_id)
        second_turn = await session.get(DirectorTurn, second.turn_id)
        started = first_turn.created_at.replace(tzinfo=first_turn.created_at.tzinfo or UTC)
        frozen = second_turn.intent_snapshot["now"]
    # The model reads the time frozen with its own request, and when the earlier turn happened.
    assert later["now"] == frozen
    assert datetime.fromisoformat(frozen).tzinfo == UTC
    assert later["history_range"] == {
        "oldest": started.astimezone(UTC).isoformat(),
        "newest": started.astimezone(UTC).isoformat(),
    }
    # The user's clock is frozen with the request, so a relative date is read in their day.
    assert later["utc_offset_minutes"] == 480
    assert "utc_offset_minutes ahead of UTC" in later["time_instruction"]
    # A client that reports no clock leaves every earlier request identity unchanged.
    assert "utc_offset_minutes" not in AgentRequest(content="你好", request_key="k").hash_input()
    with pytest.raises(ValidationError):
        AgentRequest(content="你好", request_key="k", utc_offset_minutes=900)


async def test_request_replay_does_not_resubmit_and_changed_payload_conflicts(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="What would you like to make?"))
    request = AgentRequest(content="Hello", request_key="once")
    first_acceptance = await accept_turn(world, thread.id, request, model=model)
    first = await execute(world, first_acceptance, model=model)
    replay_acceptance, replayed = await replay(world, thread.id, request, model=model)
    assert replay_acceptance == first_acceptance
    assert replayed == first and len(model.calls) == 1
    with pytest.raises(ConflictError):
        await world.service.accept(
            thread.id,
            AgentRequest(content="Different intent", request_key="once"),
        )
    assert len(model.calls) == 1
    model.responses.append(AgentModelResponse(text="We can continue with that direction."))
    continuation = await submit(
        world,
        thread.id,
        AgentRequest(content="Continue our conversation", request_key="next-turn"),
        model=model,
    )
    assert continuation.status == "completed" and continuation.turn_id != first.turn_id
    history = model.calls[1]["messages"]
    assert any(message.role == "user" and message.content == "Hello" for message in history)
    assert any(
        message.role == "assistant" and message.content == "What would you like to make?"
        for message in history
    )


async def test_prompt_proposal_is_real_pending_and_never_applies(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        read_shot(world.shot_id),
        AgentModelResponse(
            tool_calls=[
                AgentToolCall(
                    call_id="proposal",
                    name="shot_prompt_propose",
                    arguments={"shots": [{
                        "shot_id": str(world.shot_id), "expected_version": 1,
                        "image_prompt": "Keep the documented stone arches.",
                        "rationale": "Preserve the historical structure.",
                    }]},
                )
            ]
        ),
    )
    request = AgentRequest(content="Suggest a faithful image prompt", request_key="propose-once")
    result = await submit(world, thread.id, request, model=model)
    assert result.status == "completed" and len(result.proposal_ids) == 1
    assert len(model.calls) == 2
    _acceptance, replayed = await replay(world, thread.id, request, model=model)
    assert replayed.proposal_ids == result.proposal_ids and len(model.calls) == 2
    async with world.factory() as session:
        proposal = await session.get(DirectorProposal, result.proposal_ids[0])
        items = list(await session.scalars(select(DirectorProposalItem)))
        shot = await session.get(Shot, world.shot_id)
        assert proposal and proposal.status == "pending"
        assert len(items) == 1 and items[0].status == "pending"
        assert shot and shot.image_prompt == "" and shot.version == 1
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.parametrize("call_order", ["one_read", "same_model_pass", "omits_shot", "complete"])
async def test_whole_scene_prompt_review_needs_each_delivered_read(
    agent_world: AgentWorld, call_order: str,
) -> None:
    world = agent_world
    async with world.factory() as session:
        first = await session.get(Shot, world.shot_id)
        assert first is not None
        scene_id = first.scene_id
        shots = [
            Shot(
                project_id=first.project_id, scene_id=scene_id, sort_order=index,
                shot_number=index, visual_description="Interior" if index == 3 else "Exterior",
                image_prompt=f"Original light in shot {index}.", dialogue=f"Line {index}.",
            )
            for index in range(2, 6)
        ]
        session.add_all(shots)
        await session.flush()
        ids = [first.id, *(shot.id for shot in shots)]
        await session.commit()

    thread = await world.service.open_thread(AgentThreadCreate())
    read = AgentToolCall(
        call_id="review-scene", name="shots_list", arguments={"scene_id": str(scene_id)},
    )
    proposal = AgentToolCall(
        call_id="dusk-proposal", name="shot_prompt_propose", arguments={
            "whole_scene_id": str(scene_id),
            "shots": [
                {
                    "shot_id": str(shot_id), "expected_version": 1,
                    "rationale": "室内没有自然光。" if index == 3 else "统一外景光线。",
                    **({"image_prompt": f"镜头 {index} 改为傍晚，人物与服装保持不变。"}
                       if index != 3 else {}),
                }
                for index, shot_id in enumerate(ids, 1)
                if call_order != "omits_shot" or index != 5
            ],
        },
    )
    if call_order == "one_read":
        groups = (read_shot(first.id), AgentModelResponse(tool_calls=[proposal]))
    elif call_order == "same_model_pass":
        groups = (AgentModelResponse(tool_calls=[read, proposal]),)
    else:
        groups = (AgentModelResponse(tool_calls=[read]), AgentModelResponse(tool_calls=[proposal]))
    model = ScriptedModel(*groups, AgentModelResponse(text="只报告已核对的内容。"))
    result = await submit(world, thread.id, AgentRequest(
        content="这个场景的外景都改成傍晚，室内、人物、服装和对白保持不变。",
        request_key=f"review-scene-{call_order}",
    ), model=model)
    async with world.factory() as session:
        receipt = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == result.turn_id,
            DirectorToolCall.call_id == proposal.call_id,
        ))
        assert receipt is not None
        if call_order != "complete":
            assert receipt.result["error"]["code"] == (
                "ShotPromptCoverageRequired" if call_order == "omits_shot"
                else "ShotPromptReadRequired"
            )
            assert not result.proposal_ids
            assert await session.scalar(select(func.count(DirectorProposal.id))) == 0
        else:
            [proposal_id] = result.proposal_ids
            assert len(model.calls) == 2 and len(result.proposal_item_ids) == 4
            assert receipt.result["data"]["kept_shots"][0]["shot_id"] == str(ids[2])
            stored = await world.service.read_thread(thread.id)
            assert stored["pending_proposal_ids"] == [proposal_id]
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.parametrize("tool_name", ["shot_get", "shot_prompt_propose"])
async def test_scope_denial_skips_reads_or_halts_proposals_and_preserves_receipts(
    agent_world: AgentWorld, tool_name: str,
) -> None:
    world = agent_world
    async with world.factory() as session:
        original = await session.get(Shot, world.shot_id)
        sibling = Shot(
            project_id=original.project_id, scene_id=original.scene_id, shot_number=2,
            visual_description="A different shot outside the active scope.",
        )
        session.add(sibling)
        await session.commit()
        sibling_id = sibling.id
    thread = await world.service.open_thread(
        AgentThreadCreate(scope_type="shot", scope_entity_id=world.shot_id)
    )
    arguments = {"shot_id": str(sibling_id)}
    if tool_name == "shot_prompt_propose":
        arguments = {"shots": [{
            "shot_id": str(sibling_id), "expected_version": 1,
            "image_prompt": "Outside scope", "rationale": "Test",
        }]}
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[
            AgentToolCall(call_id="denied", name=tool_name, arguments=arguments),
            AgentToolCall(call_id="allowed-read", name="project_get", arguments={}),
        ]),
        AgentModelResponse(text="已核对项目。另一个镜头不在当前范围内。"),
    )
    request = AgentRequest(content="Inspect another shot", request_key="denied-once")
    risk = "read" if tool_name == "shot_get" else "propose"
    sample = f'dramaforge_director_tool_denials_total{{risk="{risk}"}}'
    before_denials = _metric_value(sample)
    result = await submit(world, thread.id, request, model=model)
    assert result.proposal_ids == []
    calls = 2 if tool_name == "shot_get" else 1
    if tool_name == "shot_get":
        assert result.status == "completed" and result.assistant_message_id is not None
    else:
        assert result.status == "failed" and result.stop_reason == "permission_denied"
        assert result.assistant_message_id is None
    assert len(model.calls) == result.tool_calls == calls
    _acceptance, replayed = await replay(world, thread.id, request, model=model)
    assert replayed == result and len(model.calls) == calls
    assert _metric_value(sample) - before_denials == 1
    async with world.factory() as session:
        audits = list(await session.scalars(select(DirectorToolCall)))
        assert len(audits) == calls
        blocked = next(row for row in audits if row.call_id == "denied")
        assert blocked.result["error"]["code"] == "ToolPermissionDenied"
        assert blocked.result["error"]["retry_class"] == "none"
        assert await session.scalar(select(func.count(DirectorProposal.id))) == 0
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.parametrize("revoke", [False, True])
async def test_saved_speaker_rechecks_asset_permission_before_next_model_call(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, revoke: bool,
) -> None:
    from app.access.guard import select_access_scope
    from app.assets.models import Asset
    from app.director.proposal_bridge import ProposalBridge
    from app.director.workflows.character_participation import (
        DialogueRole,
        ShotCharacterParticipation,
        ShotParticipationPlan,
        participation_director_state,
    )
    from app.production.application.run_facts import ProductionRunFacts
    from app.storage.minio_store import InMemoryObjectStore
    from tests.fixtures.film_narration import seed_narration_still

    world = agent_world
    original = world.service
    world = replace(world, service=DirectorAgentService(
        world.factory, actor_id=original.actor_id, workspace_id=original.workspace_id,
        project_id=original.project_id, run_production_factory=ProductionRunFacts,
    ))
    marker = "仅用于声源撤权测试的角色名"
    async with world.factory.begin() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        shot = await session.get(Shot, world.shot_id)
        assert project is not None and actor is not None and shot is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        source = await seed_narration_still(
            session, project, actor, InMemoryObjectStore(),
            key="protected-speaker", name=marker, kind="character",
        )
        asset_id = UUID(source["asset_id"])
        shot.dialogue = "夜里的石桥很安静。"
        shot.director_state = participation_director_state(ShotParticipationPlan(participations=[
            ShotCharacterParticipation(
                asset_id=asset_id, asset_version_id=UUID(source["asset_version_id"]),
                dialogue_role=DialogueRole.SPEAKING,
            ),
        ]))

    original_step = ProposalBridge.tool_step

    async def revoke_after_durable_read(self, context, lease, call, step):
        receipt = await original_step(self, context, lease, call, step)
        if call.call_id == "protected-speaker":
            assert receipt["ok"] and receipt["data"]["saved_dialogue_speaker"] == {
                "asset_id": str(asset_id), "asset_version_id": source["asset_version_id"],
                "display_name": marker, "version_number": 1,
            }
            if revoke:
                async with world.factory.begin() as session:
                    asset = await session.get(Asset, asset_id)
                    assert asset is not None
                    asset.allow_ai = False
                    asset.ai_permission_revision += 1
        return receipt

    monkeypatch.setattr(ProposalBridge, "tool_step", revoke_after_durable_read)
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        read_shot(world.shot_id, call_id="protected-speaker"),
        AgentModelResponse(text="已核对当前对白。"),
    )
    result = await submit(world, thread.id, AgentRequest(
        content="读取当前镜头的台词和说话人", request_key="saved-speaker-source",
    ), model=model)
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == result.turn_id,
        )))
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None
        [read] = turn.response_summary["tool_source_bases"][
            "protected-speaker"
        ]["source_basis"]["asset_reads"]
        assert read["asset_id"] == str(asset_id)
        assert len(calls) == (1 if revoke else 2)
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
    if revoke:
        assert result.stop_reason == "context_stale" and len(model.calls) == 1
        assert marker not in str(model.calls)
        assert source["asset_version_id"] not in str(model.calls)
    else:
        assert result.status == "completed" and len(model.calls) == 2
        assert marker in str(model.calls[1]["messages"])
        assert source["asset_version_id"] in str(model.calls[1]["messages"])


async def test_director_metrics_count_checkpoint_evidence_once(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    denied = AgentModelResponse(tool_calls=[AgentToolCall(
        name="shot_execution_diagnostics", call_id="denied",
        arguments={"shot_id": str(world.shot_id)},
    )], usage={"prompt_tokens": 0})
    repeated_reads = [
        AgentModelResponse(tool_calls=[
            AgentToolCall(name="project_get", call_id=f"read-{index}", arguments={}),
        ], usage={"prompt_tokens": 0})
        for index in range(5)
    ]
    model = ScriptedModel(
        denied, *repeated_reads, denied, AgentModelResponse(text="已核对项目现状。"),
    )
    request = AgentRequest(
        content="Check the project", request_key="checkpoint-telemetry",
        resume_policy="auto_on_checkpoint",
    )
    samples = (
        'dramaforge_director_prompt_token_absolute_error_count{direction="over"}',
        'dramaforge_director_tool_denials_total{risk="read"}',
    )
    before = [_metric_value(sample) for sample in samples]

    result = await submit(world, thread.id, request, model=model)

    assert result.status == "completed" and len(model.calls) == 8
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn.response_summary["automatic_resume"]
    observed = [
        _metric_value(sample) - value for sample, value in zip(samples, before, strict=True)
    ]
    assert observed == [7, 1]


@pytest.mark.parametrize("case", [
    "normal", "plain-discussion", "discussion-purpose", "no-participation", "cross-project",
    "role-hidden", "model-invents-target", "shot-stale", "role-revoked",
])
async def test_explicit_speaker_choice_uses_the_ordinary_durable_apply(
    agent_world, case, configured_director_runtime, monkeypatch,
) -> None:
    import httpx
    from app.access.guard import select_access_scope
    from app.api.v1.director import router as director_router
    from app.assets.models import Asset
    from app.config import get_settings
    from app.director import context_assembler
    from app.director.agent_contracts import AgentUIContext, SelectedReference
    from app.director.dialogue_casting import SHOT_SPEAKER_TOOL, SPEAKER_REQUEST
    from app.director.workflows.character_participation import (
        DialogueRole,
        ShotCharacterParticipation,
        ShotParticipationPlan,
        participation_director_state,
    )
    from app.shared.db import get_session
    from app.shared.security import (
        CSRF_COOKIE,
        CSRF_HEADER,
        SESSION_COOKIE,
        issue_csrf_token,
        issue_session_token,
    )
    from app.storage.minio_store import InMemoryObjectStore
    from fastapi import FastAPI
    from tests.fixtures.film_narration import seed_narration_still

    world = agent_world
    async with world.factory.begin() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        shot = await session.get(Shot, world.shot_id)
        assert project is not None and actor is not None and shot is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        store = InMemoryObjectStore()
        original = await seed_narration_still(
            session, project, actor, store, key="old-speaker", name="小舟", kind="character",
        )
        requested = await seed_narration_still(
            session, project, actor, store, key="new-speaker", name="阿岚", kind="character",
            color=(75, 120, 150),
        )
        chosen = requested
        shot.dialogue = "灯已经挂好了。"
        roles = [
            ShotCharacterParticipation(
                asset_id=UUID(role["asset_id"]), asset_version_id=UUID(role["asset_version_id"]),
                identity_reference_ids=[UUID(role["asset_version_reference_id"])],
                dialogue_role=DialogueRole.SPEAKING if index == 0 else DialogueRole.LISTENING,
                action="指向石桥" if index == 0 else "看着河水",
            )
            for index, role in enumerate((original, requested))
            if case != "no-participation" or index == 0
        ]
        shot.director_state = participation_director_state(
            ShotParticipationPlan(participations=roles),
        )
        original_version = shot.version
        original_state = shot.director_state
        if case == "role-hidden":
            hidden = await session.get(Asset, UUID(requested["asset_id"]))
            assert hidden is not None
            hidden.allow_ai = False
        if case == "cross-project":
            other = await session.get(Project, world.other_project_id)
            assert other is not None
            await select_access_scope(
                session, user_id=actor.id, workspace_id=other.workspace_id, project_id=other.id,
            )
            chosen = await seed_narration_still(
                session, other, actor, store, key="outside-cast", name="别的项目", kind="character",
            )

    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
        call_id="choose-speaker", name=SHOT_SPEAKER_TOOL,
        arguments={"asset_id": original["asset_id"]} if case == "model-invents-target" else {},
    )]), AgentModelResponse(text="不能保存不在当前镜头中的角色。"))
    goal_id, revision = None, None
    if case == "discussion-purpose":
        from app.director.master_run_models import DirectorMasterRun

        goal = await submit(
            world, thread.id,
            AgentRequest(content="继续完善灯会故事", request_key="speaker-review-goal",
                         intent="create_goal"),
            model=ScriptedModel(AgentModelResponse(text="已记录故事目标。")),
        )
        async with world.factory() as session:
            run = await session.get(DirectorMasterRun, goal.master_run_id)
            assert run is not None
            goal_id, revision = run.id, run.revision
    request = AgentRequest(
        content="谁说这句话？" if case == "plain-discussion" else SPEAKER_REQUEST,
        request_key=f"speaker-{case}",
        intent="continue_goal" if goal_id else "conversation",
        master_run_id=goal_id,
        expected_run_revision=revision,
        purpose="discussion" if goal_id else None,
        ui_context=AgentUIContext(selected_refs=[
            SelectedReference(kind="shot", id=world.shot_id),
            SelectedReference(kind="asset", id=UUID(chosen["asset_id"])),
        ]),
        expected_versions={f"shot:{world.shot_id}": original_version},
    )
    if case in {"cross-project", "role-hidden"}:
        with pytest.raises(NotFoundError):
            await accept_turn(world, thread.id, request, model=model)
        assert not model.calls
        async with world.factory() as session:
            assert await session.scalar(select(func.count(DirectorProposal.id))) == 0
            assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
        return
    app = FastAPI()
    app.include_router(director_router, prefix="/api/v1")

    async def request_session():
        async with world.factory() as session:
            yield session

    app.dependency_overrides[get_session] = request_session
    secret = get_settings().session_secret
    csrf = issue_csrf_token(secret=secret)

    def client_for_project():
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local-director.fixture",
            headers={"X-Workspace-Id": str(world.service.workspace_id), CSRF_HEADER: csrf},
            cookies={
                SESSION_COOKIE: issue_session_token(user_id=world.service.actor_id, secret=secret),
                CSRF_COOKIE: csrf,
            },
        )

    if case == "normal":
        async def resolve_fixture_model(*args, **kwargs):
            return model

        monkeypatch.setattr(context_assembler, "resolve_agent_text_model", resolve_fixture_model)
        async with client_for_project() as client:
            path = (
                f"/api/v1/projects/{world.service.project_id}/director/threads/{thread.id}/messages"
            )
            payload = request.model_dump(mode="json")
            accepted = await client.post(path, json=payload)
            assert accepted.status_code == 202, accepted.text
            replayed = await client.post(path, json=payload)
            assert replayed.status_code == 200 and replayed.json() == accepted.json()
            assert not model.calls
        outcome = await execute(world, AgentAcceptance.model_validate(accepted.json()), model=model)
    else:
        outcome = await submit(world, thread.id, request, model=model)
    async with world.factory.begin() as session:
        current = await session.get(Shot, world.shot_id)
        assert current is not None and current.director_state == original_state
        assert current.version == original_version
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
        if case in {
            "plain-discussion", "discussion-purpose", "no-participation", "model-invents-target",
        }:
            assert not outcome.proposal_ids
            assert await session.scalar(select(func.count(DirectorProposal.id))) == 0
            return
        assert len(model.calls) == 1
        [proposal_id] = outcome.proposal_ids
        if case == "shot-stale":
            current.version += 1
        if case == "role-revoked":
            role = await session.get(Asset, UUID(requested["asset_id"]))
            assert role is not None
            role.allow_ai = False

    async with client_for_project() as client:
        url = f"/api/v1/projects/{world.service.project_id}/director/proposals/{proposal_id}"
        visible = await client.get(url)
        assert visible.status_code == 200, visible.text
        [item] = visible.json()["items"]
        assert item["status"] == "pending" and item["expected_target_version"] == original_version
        change = item["payload"]["dialogue_speaker_change"]
        assert change["before"][0]["asset_version_id"] == original["asset_version_id"]
        assert change["after"]["asset_version_id"] == requested["asset_version_id"]
        assert change["after"]["display_name"] == "阿岚" and change["dialogue"] == shot.dialogue
        body = {"decisions": [{"item_id": item["id"], "decision": "accepted"}]}
        applied = await client.post(url + "/apply", json=body)
        assert applied.status_code == 200, applied.text
        if case == "normal":
            assert applied.json()["accepted"] == [item["id"]]
            replayed = await client.post(url + "/apply", json=body)
            assert replayed.status_code == 200 and replayed.json() == applied.json()
        else:
            assert not applied.json()["accepted"]
            assert applied.json()["failed"][0]["code"] == "PROPOSAL_STALE"
    async with world.factory() as session:
        current = await session.get(Shot, world.shot_id)
        assert current is not None
        if case == "normal":
            assert current.version == original_version + 1
            for before, after, role in zip(
                original_state["production_participations"],
                current.director_state["production_participations"],
                ("none", "speaking"),
                strict=True,
            ):
                assert after == {**before, "dialogue_role": role}
        else:
            assert current.director_state == original_state
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.parametrize("intent", ["conversation", "create_goal"])
async def test_model_receives_only_safe_proposal_field_diagnostics(
    agent_world: AgentWorld, intent,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
        name="shot_prompt_propose", call_id="invalid-proposal",
        arguments={"shots": [{
            "shot_id": str(world.shot_id), "expected_version": "PRIVATE-BAD-VALUE",
            "image_prompt": "draft", "rationale": "The current framing can be clearer.",
            "private_unknown_key": "PRIVATE-BAD-EXTRA",
        }]},
    )]), AgentModelResponse(text="The input needs correction."))
    result = await submit(world, thread.id, AgentRequest(
        content="检验提案参数", request_key="proposal-field-error", intent=intent,
    ), model=model)
    assert result.status == "completed" and len(model.calls) == 2
    [tool] = [message for message in model.calls[1]["messages"] if message.role == "tool"]
    rendered = json.loads(tool.content)
    async with world.factory() as session:
        record = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == result.turn_id,
        ))
        assert record is not None and record.result == rendered
        assert record.status == "completed" and rendered["ok"] is False
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None
        verdict = turn.response_summary["effect"]["no_zero_tool_completion"]
        if intent == "create_goal":
            assert verdict["passed"] is False
            assert verdict["evidence"] == {
                "calls": 1, "successful_calls": 0, "requires_tools": True,
            }
        else:
            assert verdict["passed"] is None and verdict["applicable"] is False
    assert rendered["error"]["retry_class"] == "correct_input"
    assert rendered["error"]["details"]["input_issues"] == [
        {"field": "shots[0].expected_version", "reason": "invalid_value", "expected": "integer"},
        {"field": "shots[0]", "reason": "unknown_field", "expected": "object"},
    ]
    assert "PRIVATE-BAD" not in tool.content and "private_unknown_key" not in tool.content


async def test_model_corrects_read_name_and_input_with_admitted_diagnostics(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[
            AgentToolCall(name="shot_gett", call_id="wrong-name", arguments={}),
            AgentToolCall(name="shot_get", call_id="bad-read", arguments={"shot_id": "PRIVATE"}),
        ]),
        read_shot(world.shot_id, "corrected-read"),
        AgentModelResponse(text="已核对镜头。"),
    )
    result = await submit(world, thread.id, AgentRequest(
        content="读当前镜头。", request_key="correct-read-tool",
    ), model=model)

    assert result.status == "completed" and result.tool_calls == 3 and len(model.calls) == 3
    denied = {
        message.tool_call_id: json.loads(message.content)
        for message in model.calls[1]["messages"] if message.role == "tool"
    }
    suggestions = denied["wrong-name"]["error"]["details"]["read_tool_suggestions"]
    assert suggestions[0] == "shot_get"
    offered = {tool["function"]["name"] for tool in model.calls[0]["tools"]}
    assert set(suggestions) <= offered
    assert all(not name.endswith("_propose") for name in suggestions)
    assert denied["bad-read"]["error"]["details"]["input_issues"] == [
        {"field": "shot_id", "reason": "invalid_value", "expected": "uuid"},
    ]
    assert "PRIVATE" not in json.dumps(denied)
    successful = next(
        json.loads(message.content) for message in model.calls[2]["messages"]
        if message.role == "tool" and message.tool_call_id == "corrected-read"
    )
    assert successful["ok"] is True and successful["data"]["id"] == str(world.shot_id)


async def test_unknown_submission_is_journaled_and_never_replayed(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(TimeoutError("possibly billed request"))
    request = AgentRequest(content="Analyze", request_key="unknown-once")
    result = await submit(world, thread.id, request, model=model)
    assert result.status == "failed" and result.stop_reason == "unknown_submission"
    saved_turn = await world.service.read_turn(result.turn_id)
    assert saved_turn.transport_status == "unknown_submission"
    _acceptance, replayed = await replay(world, thread.id, request, model=model)
    assert replayed.turn_id == result.turn_id and len(model.calls) == 1
    async with world.factory() as session:
        invocation = await session.scalar(select(DirectorInvocation))
        assert invocation and invocation.status == "unknown_submission"
        assert "possibly billed" not in (await world.service.read_thread(thread.id)).__repr__()
    assert result.submission_check == "pending" and result.retry_candidate is True
    with pytest.raises(ConflictError) as unavailable:
        await world.service.retry_failed(
            result.turn_id,
            expected_revision=result.version,
            request_key="retry-without-confirmation",
        )
    assert unavailable.value.details.get("code") == "DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED"
    async with world.factory() as session:
        invocation = await session.scalar(select(DirectorInvocation))
        assert invocation and invocation.status == "unknown_submission"
    assert len(model.calls) == 1


async def test_confirmation_does_not_make_a_completed_turn_retryable(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(read_shot(world.shot_id), _memory_reply("Shot read."))
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="completed-already"),
        model=model,
    )
    assert result.status == "completed"
    with pytest.raises(ConflictError) as unavailable:
        await world.service.retry_failed(
            result.turn_id, expected_revision=result.version, request_key="new-request",
            confirm_unknown_submission=True,
        )
    assert unavailable.value.details.get("code") == "DIRECTOR_AGENT_RETRY_UNAVAILABLE"


async def test_stop_during_network_preserves_receipt_without_more_tools(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    class StopModel(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            async with world.factory() as session:
                turn = await session.get(DirectorTurn, kwargs["turn_id"])
                assert turn and turn.transport_status == "submission_started"
                revision = turn.revision
            await world.service.stop(
                kwargs["turn_id"],
                expected_revision=revision,
                request_key="stop",
            )
            return read_shot(world.shot_id)

    model = StopModel()
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="stop-me"),
        model=model,
    )
    assert result.status == "cancelled" and len(model.calls) == 1
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorToolCall.id))) == 0
        assert await session.scalar(select(func.count(DirectorMessage.id))) == 1


async def test_read_can_observe_facts_after_the_previous_version(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(read_shot(world.shot_id), AgentModelResponse(text="已读取当前镜头。"))
    result = await submit(
        world,
        thread.id,
        AgentRequest(
            content="Read shot", request_key="stale", expected_versions={f"shot:{world.shot_id}": 2}
        ),
        model=model,
    )
    assert result.status == "completed" and len(model.calls) == 2
    assert result.proposal_ids == []
    assert result.retry_candidate is False


async def test_read_only_answer_stays_available_after_concurrent_edit(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    class ConcurrentEditModel(ScriptedModel):
        async def generate(self, **kwargs):
            response = await super().generate(**kwargs)
            if len(self.calls) == 2:
                # Simulate a user editing after the Agent read, while its model is thinking.
                async with world.factory() as session:
                    shot = await session.get(Shot, world.shot_id)
                    assert shot is not None
                    shot.visual_description = "The user's revised bridge design."
                    shot.version += 1
                    await session.commit()
            return response

    model = ConcurrentEditModel(
        read_shot(world.shot_id),
        AgentModelResponse(text="An answer based on the old shot."),
    )
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Inspect my shot", request_key="observed-version"),
        model=model,
    )
    assert len(model.calls) == 2
    assert result.status == "completed"
    assert result.assistant_message_id is not None
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, result.turn_id)
        assert turn is not None and turn.input_versions == {}
        assert (
            await session.scalar(
                select(func.count(DirectorMessage.id)).where(
                    DirectorMessage.turn_id == result.turn_id,
                    DirectorMessage.role == "assistant",
                )
            )
            == 1
        )


async def test_nonproposal_answer_survives_an_edit_before_settlement(
    agent_world: AgentWorld,
    monkeypatch,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    finish = world.service._lifecycle.finish

    async def changed_before_settlement(
        turn_id, lease, reason, answer, **settlement,
    ):
        if reason == "completed":
            async with world.factory() as session:
                shot = await session.get(Shot, world.shot_id)
                assert shot is not None
                shot.version += 1
                shot.visual_description = "A user changed the source before settlement."
                await session.commit()
        return await finish(
            turn_id, lease, reason, answer, **settlement,
        )

    monkeypatch.setattr(world.service._lifecycle, "finish", changed_before_settlement)
    model = ScriptedModel(read_shot(world.shot_id), AgentModelResponse(text="Old source answer."))
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read shot", request_key="late-context-change"),
        model=model,
    )
    assert result.status == "completed" and result.assistant_message_id is not None
    assert len(model.calls) == 2


async def test_thread_and_scope_cannot_cross_projects(agent_world: AgentWorld) -> None:
    world = agent_world
    other = DirectorAgentService(
        world.factory,
        actor_id=world.service.actor_id,
        workspace_id=world.service.workspace_id,
        project_id=world.other_project_id,
    )
    thread = await other.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(text="Must not be reached"))
    with pytest.raises(NotFoundError):
        await submit(
            world,
            thread.id,
            AgentRequest(content="Read", request_key="foreign"),
            model=model,
        )
    with pytest.raises(NotFoundError):
        await other.open_thread(AgentThreadCreate(scope_type="shot", scope_entity_id=world.shot_id))
    assert model.calls == []


async def test_receipt_lookup_never_admits_missing_requests(agent_world: AgentWorld) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    key = "agent/request ? 中文"
    with pytest.raises(NotFoundError) as missing:
        await world.service.read_request(thread.id, key)
    assert missing.value.details["code"] == "AGENT_REQUEST_NOT_FOUND"
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorTurn.id))) == 0
        assert await session.scalar(select(func.count(DirectorInvocation.id))) == 0
    model = ScriptedModel(AgentModelResponse(text="A completed request."))
    saved = await submit(
        world, thread.id, AgentRequest(content="Read", request_key=key), model=model
    )
    restored = await world.service.read_request(thread.id, key)
    assert restored.acceptance.turn_id == saved.turn_id
    assert restored.acceptance.request_key == key
    assert restored.turn == saved and len(model.calls) == 1


async def test_thread_defaults_to_latest_page_and_can_read_older_messages(
    agent_world: AgentWorld,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    for index in range(4):
        await submit(
            world,
            thread.id,
            AgentRequest(content=f"question-{index}", request_key=f"page-{index}"),
            model=ScriptedModel(AgentModelResponse(text=f"answer-{index}")),
        )
    latest = await world.service.read_thread(thread.id, limit=2)
    assert latest["offset"] == 6 and latest["total"] == 8
    assert latest["has_previous"] is True and latest["has_more"] is False
    assert [row["content"] for row in latest["messages"]] == ["question-3", "answer-3"]
    older = await world.service.read_thread(thread.id, limit=2, offset=0)
    assert older["has_previous"] is False and older["has_more"] is True
    assert [row["content"] for row in older["messages"]] == ["question-0", "answer-0"]


async def test_connection_revision_change_stops_before_second_model_submission(
    agent_world: AgentWorld,
    monkeypatch,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    scripted = ScriptedModel(read_shot(world.shot_id))
    binding = text_transport.ResolvedAgentTextModel(
        model_id="frozen",
        resolution={"connection_revision_id": "r1"},
        text_model=None,
        native_options={},
    )

    async def resolve(session, *, project):
        return (
            replace(binding, resolution={"connection_revision_id": "r2"})
            if scripted.calls
            else binding
        )

    async def generate(self, **kwargs):
        return await scripted.generate(**kwargs)

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    monkeypatch.setattr(text_admission.ResolvedAgentTextModel, "generate", generate)
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read the shot", request_key="rotated-connection"),
        model=binding,
    )
    assert result.status == "stale" and len(scripted.calls) == 1
    assert result.assistant_message_id is None
    async with world.factory() as session:
        calls = list(await session.scalars(select(DirectorInvocation)))
        assert len(calls) == 1 and calls[0].model_resolution == {"connection_revision_id": "r1"}


@pytest.mark.parametrize("final_cost", [Decimal("0.20"), None, "unknown"])
async def test_reported_model_cost_is_kept_without_guessing_unknown_calls(
    agent_world: AgentWorld,
    final_cost,
) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        read_shot(world.shot_id).model_copy(update={"reported_cost": Decimal("0.10")}),
        TimeoutError("submission outcome unknown")
        if final_cost == "unknown"
        else AgentModelResponse(text="Read complete.", reported_cost=final_cost),
    )
    result = await submit(
        world,
        thread.id,
        AgentRequest(content="Read", request_key="reported-cost"),
        model=model,
    )
    assert result.status == ("failed" if final_cost == "unknown" else "completed")
    turn = await world.service.read_turn(result.turn_id)
    reported = isinstance(final_cost, Decimal)
    assert turn.cost_status == ("reported" if reported else "unknown")
    assert turn.provider_cost == (Decimal("0.30") if reported else None)


async def test_create_goal_binds_one_run_while_conversation_creates_none(
    agent_world: AgentWorld,
) -> None:
    from app.director.master_run_models import DirectorMasterRun
    from sqlalchemy import func, select

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    conversation = await submit(
        world,
        thread.id,
        AgentRequest(content="What is here?", request_key="conv-1"),
        model=ScriptedModel(AgentModelResponse(text="Ready.")),
    )
    assert conversation.master_run_id is None
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 0
    created = await submit(
        world,
        thread.id,
        AgentRequest(content="整理古城灯会资料", request_key="goal-1", intent="create_goal"),
        model=ScriptedModel(AgentModelResponse(text="Goal recorded.")),
    )
    assert created.master_run_id is not None
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, created.master_run_id)
        assert run is not None and run.origin_turn_id == created.turn_id
        assert run.goal == "整理古城灯会资料" and run.status == "planning"
    continued = await submit(
        world,
        thread.id,
        AgentRequest(
            content="继续整理", request_key="goal-2",
            intent="continue_goal", master_run_id=created.master_run_id,
        ),
        model=ScriptedModel(AgentModelResponse(text="Continuing.")),
    )
    assert continued.master_run_id == created.master_run_id
    async with world.factory() as session:
        assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 1


@pytest.mark.parametrize("protected_base", [False, True])
async def test_planning_goal_can_continue_and_replace_only_its_latest_pending_draft(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, protected_base: bool,
) -> None:
    from hashlib import sha256

    from app.assets.models import ScriptDocument
    from app.director.business_flow_models import DirectorBusinessFlowInstance
    from app.director.complete_film_plan import CompleteFilmPlanInput
    from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
    from app.director.master_runs import MasterRunService
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService

    world = agent_world
    script = (
        "# Episode 1 — Bridge\n## Scene 1 — Bridge / day\n"
        "### Shot 1 — wide\nVisual: The documented stone bridge."
    )
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        assert project is not None
        project.work_type, project.planned_episode_count = "single_comic", 1
        session.add(ScriptDocument(
            project_id=project.id, imported_by=world.service.actor_id,
            filename="bridge.md", raw_text=script,
            content_hash=sha256(script.encode()).hexdigest(),
        ))
        await session.commit()

    async def licensed_source_fixture(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_timeline", licensed_source_fixture,
    )
    source = {
        "kind": "public_material", "publication_id": str(uuid4()),
        "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4()),
    }

    def outline(title: str):
        return {"title": title, "episodes": [{
            "episode_number": 1, "title": "桥", "story_markdown": script,
            "clips": [{"source": source, "duration_seconds": 2}],
        }]}

    def plan_model(title: str):
        return ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="film-draft", name="project_delivery_plan_propose",
            arguments={"complete_film": outline(title), "max_provider_calls": 0},
        )]))

    thread = await world.service.open_thread(AgentThreadCreate())
    permissions = _selected_research_fixture(monkeypatch) if protected_base else None
    research_ref = ResearchDiscussionRef(
        result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
    ) if protected_base else None
    clarification = ScriptedModel(AgentModelResponse(text="请确认使用哪个素材。"))
    first = await submit(
        world, thread.id,
        AgentRequest(
            content="做桥边短片", request_key="create-bridge", intent="create_goal",
            research_ref=research_ref,
        ),
        model=clarification,
    )
    assert first.status == "completed" and first.master_run_id is not None
    run_id = first.master_run_id

    if protected_base:
        fixture_file, fixture_subject, fixture_revision = uuid4(), uuid4(), uuid4()

        async def licensed_local_render(
            _session, *, basis, project, actor_id, thread_id, purpose,
        ):
            # This test withdraws the text permission independently of render eligibility.
            assert purpose == "render" and project.id == world.service.project_id
            assert actor_id == world.service.actor_id and thread_id == thread.id
            [origin] = basis.origins
            assert origin.turn_id == first.turn_id
            return (MediaContextSourceGrant(
                origin_turn_id=origin.turn_id, origin_snapshot_hash=origin.snapshot_hash,
                input_role="context:0", file_revision_id=fixture_file, content_hash="a" * 64,
                source_revisions={fixture_subject: fixture_revision},
            ),)

        monkeypatch.setattr(
            "app.director.master_run_film_scope.freeze_media_context_sources",
            licensed_local_render,
        )

    def revision(content: str, key: str) -> AgentRequest:
        return AgentRequest(
            content=content, request_key=key, intent="revise_goal", master_run_id=run_id,
            expected_run_revision=1,
        )

    draft_model = plan_model("初稿版")
    submitted = await accept_turn(
        world, thread.id, revision("素材已确认，继续制定。", "continue-bridge"), model=draft_model,
    )
    async with world.factory() as session:
        accepted = await session.get(DirectorTurn, submitted.turn_id)
        assert accepted is not None
        assert accepted.intent_snapshot["pending_film_basis"] == {
            "run_revision": 1, "pending_plan": None,
        }
    draft = await execute(world, submitted, model=draft_model)
    assert draft.status == "completed" and draft.plan_id is not None

    if permissions is not None:
        async def queue_read(key: str, model: ScriptedModel):
            accepted = await accept_turn(
                world, thread.id, revision("读取镜头故事", key), model=model,
            )
            async with world.factory() as session:
                queued = await session.get(DirectorTurn, accepted.turn_id)
                assert queued is not None and "pending_film_draft" not in queued.intent_snapshot
                [base] = queued.intent_snapshot["film_revision_bases"]
                assert base["plan_id"] == str(draft.plan_id)
            read = AgentModelResponse(tool_calls=[AgentToolCall(
                call_id="read-film", name="project_film_plan_section_get",
                arguments={"base": base, "section": "story", "episode_number": 1},
            )])
            return accepted, read

        permissions.allowed = False
        denied_model = ScriptedModel()
        pending, read = await queue_read("denied-page", denied_model)
        denied_model.responses.extend([read, AgentModelResponse(text="需要重新确认来源")])
        denied = await execute(world, pending, model=denied_model)
        assert denied_model.calls and all(
            "初稿版" not in str(call["messages"]) for call in denied_model.calls
        )
        async with world.factory() as session:
            blocked = await session.scalar(select(DirectorToolCall).where(
                DirectorToolCall.turn_id == denied.turn_id, DirectorToolCall.call_id == "read-film",
            ))
            assert blocked is not None and blocked.result["data"] is None

        permissions.allowed = True
        replay_model = ScriptedModel()
        pending, read = await queue_read("revoked-replay", replay_model)
        replay_model.responses.extend([read, read])
        generate = replay_model.generate

        async def revoke_when_the_page_has_been_read(**kwargs):
            result = await generate(**kwargs)
            if len(replay_model.calls) == 2:
                permissions.allowed = False
            return result

        monkeypatch.setattr(replay_model, "generate", revoke_when_the_page_has_been_read)
        replayed = await execute(world, pending, model=replay_model)
        assert replayed.stop_reason == "context_stale" and len(replay_model.calls) == 2
        assert "初稿版" in str(replay_model.calls[0]["messages"])
        assert all("ORIGINAL-ATTACHMENT-BODY" not in str(call["messages"])
                   for call in replay_model.calls)
        async with world.factory() as session:
            plan = await session.get(DirectorMasterRunPlan, draft.plan_id)
            assert plan is not None and plan.plan_data["source_basis"]["origins"]
            [original] = list(await session.scalars(select(DirectorToolCall).where(
                DirectorToolCall.turn_id == replayed.turn_id,
                DirectorToolCall.call_id == "read-film",
            )))
            assert original.result["ok"] is True
        return

    revised_model = plan_model("调整版")
    revised = await submit(
        world, thread.id, revision("只调整这个待确认方案。", "revise-bridge"),
        model=revised_model,
    )
    assert revised.status == "completed" and revised.plan_id not in {None, draft.plan_id}
    assert len(revised_model.calls) == 1 and "初稿版" in str(revised_model.calls[0]["messages"])
    async with world.factory() as session:
        first_plan = await session.get(DirectorMasterRunPlan, draft.plan_id)
        new_turn = await session.get(DirectorTurn, revised.turn_id)
        assert first_plan is not None and new_turn is not None
        assert new_turn.intent_snapshot["pending_film_basis"]["pending_plan"] == {
            "plan_id": str(first_plan.id), "revision": first_plan.revision,
            "plan_hash": first_plan.plan_hash,
        }
        item = await session.get(DirectorProposalItem, first_plan.decision_ref)
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert item and project and actor and item.status == "stale"
        denied = await ProposalService(session, actor=actor).partial_apply(
            project=project, proposal_id=item.proposal_id,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=item.id, decision="accepted",
            )]),
        )
        assert not denied.accepted and denied.failed[0]["error"] == "item is stale"

    stale_model = ScriptedModel()
    pending = await accept_turn(
        world, thread.id, revision("我想再次调整。", "stale-bridge"), model=stale_model,
    )
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project and actor
        planner = MasterRunService(session, actor=actor, project=project)
        [pending_base] = await planner.film_revision_bases(await planner.get(run_id))
        manual = await planner.propose_complete_film_for_run(
            run_id=run_id, expected_run_revision=1,
            film=CompleteFilmPlanInput.model_validate(outline("初稿版")),
            base=pending_base,
        )
        # Re-entering the same old content creates a fresh candidate, not a stale hash replay.
        assert manual.id != draft.plan_id
        await session.commit()
    stale = await execute(world, pending, model=stale_model)
    assert stale.stop_reason == "context_stale" and not stale_model.calls
    assert len(clarification.calls) == len(draft_model.calls) == 1
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, run_id)
        assert run is not None and run.status == "planning" and run.current_plan_id is None
        assert run.revision == 1 and run.control_epoch == 0
        assert await session.scalar(select(func.count(DirectorMasterRun.id))) == 1
        assert await session.scalar(select(func.count(DirectorMasterRunPlan.id))) == 3
        assert await session.scalar(select(func.count(DirectorBusinessFlowInstance.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0


async def test_retired_film_revision_is_refused_before_preparing_a_new_turn(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunControlReceipt
    from tests.fixtures.persisted_delivery_plans import seed_persisted_plan

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = await submit(
        world, thread.id,
        AgentRequest(content="旧作品", request_key="old-film", intent="create_goal"),
        model=ScriptedModel(AgentModelResponse(text="原制作安排。")),
    )
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, original.master_run_id)
        turn = await session.get(DirectorTurn, original.turn_id)
        assert run is not None and turn is not None
        plan, _ = await seed_persisted_plan(
            session, run, turn, definition_key="story_development_v1",
        )
        item = await session.get(DirectorProposalItem, plan.decision_ref)
        assert item is not None
        item.status = "accepted"
        run.current_plan_id, run.status, run.control_epoch = plan.id, "waiting", 1
        run_id, plan_id, revision = run.id, plan.id, run.revision
        await session.commit()

    async def unexpected_preparation(*args, **kwargs):
        pytest.fail("Retired film revision reached model preparation")

    with monkeypatch.context() as patch:
        patch.setattr(world.service._context, "prepared_snapshot", unexpected_preparation)
        with pytest.raises(ConflictError) as refused:
            await world.service.accept(thread.id, AgentRequest(
                content="调整旧作品", request_key="revise-old-film", intent="revise_goal",
                master_run_id=run_id, expected_run_revision=revision,
            ))
    assert refused.value.details == {"code": "FILM_PLAN_RETIRED", "request_accepted": False}

    discussion = await submit(
        world, thread.id,
        AgentRequest(
            content="看看旧作品状态", request_key="discuss-old-film", intent="continue_goal",
            purpose="discussion", master_run_id=run_id, expected_run_revision=revision,
        ),
        model=ScriptedModel(AgentModelResponse(text="原计划供历史查询。")),
    )
    assert discussion.status == "completed" and discussion.master_run_id == run_id
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, run_id)
        assert run is not None and run.status == "waiting" and run.desired_state == "run"
        assert run.current_plan_id == plan_id and run.revision == revision
        assert run.control_epoch == 1
        assert await session.scalar(select(func.count(DirectorTurn.id))) == 2
        assert await session.scalar(select(func.count(DirectorMasterRunControlReceipt.id))) == 0


async def test_queued_revision_without_its_frozen_pending_basis_never_calls_text(
    agent_world: AgentWorld,
) -> None:
    from app.director.agent_contracts import fingerprint

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = await submit(
        world, thread.id,
        AgentRequest(content="准备做短片", request_key="plan-origin", intent="create_goal"),
        model=ScriptedModel(AgentModelResponse(text="请补充故事。")),
    )
    assert original.master_run_id is not None
    model = ScriptedModel()
    accepted = await accept_turn(
        world, thread.id,
        AgentRequest(
            content="补充故事", request_key="queued-revise", intent="revise_goal",
            master_run_id=original.master_run_id, expected_run_revision=1,
        ),
        model=model,
    )
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert turn is not None
        # The earlier queue schema did not capture the pending-candidate basis.
        snapshot = dict(turn.intent_snapshot)
        del snapshot["pending_film_basis"]
        turn.intent_snapshot, turn.context_hash = snapshot, fingerprint(snapshot)
        await session.commit()
    result = await execute(world, accepted, model=model)
    assert result.stop_reason == "context_stale" and not model.calls


@pytest.mark.parametrize("use_methods", [False, True], ids=["direct", "composed"])
async def test_long_pending_plan_can_be_read_and_revised_without_resending_it(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, use_methods: bool,
) -> None:
    from hashlib import sha256

    from app.assets.models import ScriptDocument
    from app.director.business_flow_models import DirectorBusinessFlowInstance
    from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
    from app.director.master_runs import MasterRunService

    world = agent_world
    paragraph = "The lantern lanterns illuminate the reflections below the bridge. "
    script = (
        "# Episode 1 — Bridge\n## Scene 1 — Bridge / day\n### Shot 1 — wide\nVisual: "
        + paragraph * 400
    ).strip()
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        assert project is not None
        project.work_type, project.planned_episode_count = "single_comic", 1
        session.add(ScriptDocument(
            project_id=project.id, imported_by=world.service.actor_id,
            filename="bridge.md", raw_text=script, content_hash=sha256(script.encode()).hexdigest(),
        ))
        await session.commit()

    async def licensed_source_fixture(*args, **kwargs):
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_timeline", licensed_source_fixture,
    )
    original_clip = {
        "source": {"kind": "public_material", "publication_id": str(uuid4()),
                   "publication_item_id": str(uuid4()), "public_asset_link_id": str(uuid4())},
        "duration_seconds": 2, "subtitle": "灯起",
    }
    thread = await world.service.open_thread(AgentThreadCreate())
    draft = await submit(
        world, thread.id,
        AgentRequest(content="先拟桥边短片方案", request_key="long-film", intent="create_goal"),
        model=ScriptedModel(AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="propose-original", name="project_delivery_plan_propose", arguments={
                "complete_film": {"title": "桥边", "episodes": [{
                    "episode_number": 1, "title": "桥边", "story_markdown": script,
                    "clips": [original_clip],
                }]},
            },
        )])),
    )
    assert draft.status == "completed" and draft.master_run_id is not None
    assert draft.plan_id is not None

    class ReadThenRevise(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            messages = kwargs["messages"]
            assert paragraph * 2 not in str(messages)
            tool_results = {
                item.tool_call_id: json.loads(item.content)
                for item in messages if item.role == "tool"
            }
            if not tool_results:
                system = [
                    json.loads(item.content) for item in messages
                    if item.role == "system" and item.content.startswith("{")
                ]
                bases = [
                    base for item in system
                    for base in item.get("recorded_facts", {}).get("film_revision_bases", [])
                ]
                [base] = bases
                assert base["plan_id"] == str(draft.plan_id)
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="read-clip", name="project_film_plan_section_get", arguments={
                        "base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 0,
                    },
                )])
            receipt = tool_results["read-clip"]
            page = receipt["data"]
            assert receipt["ok"] and page["next_cursor"] is None
            [row] = page["items"]
            clip = json.loads(row["fragment"])
            assert clip["subtitle"] == "灯起"
            subtitle = "灯照桥面。"
            if use_methods:
                if "prepare-clip-revision" not in tool_results:
                    return AgentModelResponse(tool_calls=[AgentToolCall(
                        call_id="prepare-clip-revision", name="creative_skill_run", arguments={
                            "methods": [
                                {
                                    "skill_id": "plan-cut-delivery-v1",
                                    "draft_outputs": {
                                        "cut_outline": "不改变原片段顺序和时长。",
                                        "subtitle_plan": "  灯照桥面。  ",
                                    },
                                },
                                {
                                    "skill_id": "plan-storyboard-coverage-v1",
                                    "draft_inputs": {"scene_beats": "灯光亮起，镜头留在石桥。"},
                                    "draft_outputs": {
                                        "coverage_sequence": "保留现有石桥镜头。",
                                        "continuity_checks": "不更换桥面素材。",
                                    },
                                },
                            ],
                        },
                    )])
                methods = tool_results["prepare-clip-revision"]
                assert methods["ok"], methods
                fields = {row["field"]: row["value"] for row in methods["data"]["outputs"]}
                assert fields["cut_outline"] == "不改变原片段顺序和时长。"
                assert fields["continuity_checks"] == "不更换桥面素材。"
                # Only consume the normalized subtitle; none of the draft text grants Apply.
                subtitle = fields["subtitle_plan"]
            return AgentModelResponse(tool_calls=[AgentToolCall(
                call_id="revise-clip", name="project_delivery_plan_propose", arguments={
                    "revision": {"base": page["base"], "changes": [{
                        "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 0,
                        "expected_hash": row["item_hash"],
                        "clip": {**clip, "subtitle": subtitle},
                    }]},
                },
            )])

    model = ReadThenRevise()
    revised = await submit(
        world, thread.id,
        AgentRequest(
            content="只改第一条字幕", request_key="long-film-revise", intent="revise_goal",
            master_run_id=draft.master_run_id, expected_run_revision=1,
        ),
        model=model,
    )
    assert revised.status == "completed" and revised.plan_id not in {None, draft.plan_id}
    assert len(model.calls) == (3 if use_methods else 2)
    if use_methods:
        methods = await world.service.read_skill_product(revised.turn_id, "prepare-clip-revision")
        assert methods.product.skill_ids == ["plan-cut-delivery-v1", "plan-storyboard-coverage-v1"]
        assert methods.product.observed_versions[f"project:{world.service.project_id}"] == 1
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, draft.master_run_id)
        original = await session.get(DirectorMasterRunPlan, draft.plan_id)
        plan = await session.get(DirectorMasterRunPlan, revised.plan_id)
        assert run is not None and run.status == "planning" and run.current_plan_id is None
        assert plan is not None and original is not None and plan.plan_hash != original.plan_hash
        original_item = await session.get(DirectorProposalItem, original.decision_ref)
        proposed_item = await session.get(DirectorProposalItem, plan.decision_ref)
        assert original_item is not None and original_item.status == "stale"
        assert proposed_item is not None and proposed_item.status == "pending"
        [before] = original.plan_data["complete_film"]["episodes"][0]["clips"]
        assert before["subtitle"] == "灯起"
        episode = plan.plan_data["complete_film"]["episodes"][0]
        assert episode["story_markdown"] == script
        assert episode["clips"] == [{**before, "subtitle": "灯照桥面。"}]
        diff = plan.plan_data["film_revision"]
        assert diff["base"]["plan_id"] == str(original.id)
        [change] = diff["changes"]
        assert (change["kind"], change["episode_number"], change["clip_ordinal"]) == (
            "replace_clip", 1, 0,
        )
        assert json.loads(change["before"]["summary"]) == {"字幕": "灯起"}
        assert json.loads(change["after"]["summary"]) == {"字幕": "灯照桥面。"}
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project is not None and actor is not None
        planner = MasterRunService(session, actor=actor, project=project)
        preview = await planner.complete_film_preview(plan)
        assert preview is not None and preview.new_provider_calls == 0
        assert preview.episodes[0].clips[0].subtitle == "灯照桥面。"
        for model_type in (DirectorBusinessFlowInstance, NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(model_type)) == 0


def test_agent_request_intent_contract_rejects_inconsistent_bindings() -> None:
    from app.director.agent_contracts import AgentRequest

    with pytest.raises(ValidationError):
        AgentRequest(content="x", request_key="k", intent="continue_goal")
    with pytest.raises(ValidationError):
        AgentRequest(
            content="x", request_key="k", intent="conversation", master_run_id=uuid4(),
        )
    assert AgentRequest(content="x", request_key="k").intent == "conversation"


async def test_paused_goal_accepts_discussion_but_does_not_restore_execution(agent_world) -> None:
    from app.director.master_run_models import DirectorMasterRun
    from app.director.master_runs import MasterRunService

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = await submit(
        world,
        thread.id,
        AgentRequest(
            content="保留灯会片的留白",
            request_key="pause-topic",
            intent="create_goal",
        ),
        model=ScriptedModel(AgentModelResponse(text="已记录构思。")),
    )
    run_id = original.master_run_id
    assert run_id is not None
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, run_id)
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert run and project and actor
        stopped = await MasterRunService(session, actor=actor, project=project).control(
            run_id=run.id,
            operation="pause",
            expected_revision=run.revision,
        )
        await session.commit()
    model = ScriptedModel(
        AgentModelResponse(
            tool_calls=[
                AgentToolCall(
                    call_id="read-paused",
                    name="goal_state_get",
                    arguments={"master_run_id": str(run_id)},
                )
            ]
        ),
        AgentModelResponse(text="目标仍暂停，可以继续讨论构思。"),
    )
    result = await submit(
        world,
        thread.id,
        AgentRequest(
            content="这个目标现在在等什么？",
            request_key="discussion-only",
            intent="continue_goal",
            master_run_id=run_id,
            purpose="discussion",
            expected_run_revision=stopped["result_revision"],
        ),
        model=model,
    )
    assert result.status == "completed" and result.master_run_id == run_id
    tools = model.calls[0]["tools"]
    assert isinstance(tools, list)
    names = {tool["function"]["name"] for tool in tools}
    assert "goal_state_get" in names and "director_ledger_get" in names
    assert "project_delivery_plan_propose" not in names and "shot_prompt_propose" not in names
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, run_id)
        assert (
            run and run.desired_state == "pause" and run.control_epoch == stopped["control_epoch"]
        )


async def test_composed_work_methods_persist_output_without_selected_styles(agent_world) -> None:
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    draft = (
        "# Episode 1 — 灯会\n## Scene 1 — 水乡 / night\n### Shot 1 — wide\nVisual: 灯光映着水面。"
    )
    model = ScriptedModel(
        AgentModelResponse(
            tool_calls=[
                AgentToolCall(
                    call_id="compose-film-methods",
                    name="creative_skill_run",
                    arguments={
                        "methods": [
                            {
                                "skill_id": "build-film-story-v1",
                                "draft_outputs": {"story_markdown": draft},
                            },
                            {
                                "skill_id": "plan-cut-delivery-v1",
                                "draft_outputs": {
                                    "cut_outline": "  水乡灯会静帧。  ",
                                    "subtitle_plan": "灯初上，水巷醒了。",
                                },
                            },
                            {
                                "skill_id": "plan-episode-beats-v1",
                                "draft_inputs": {"story_outline": "沿水巷找到老灯匠。"},
                                "draft_outputs": {
                                    "episode_beats": "灯匠发现旧灯需要修补。",
                                    "episode_handoffs": "本集以点灯结束。",
                                },
                            },
                            {
                                "skill_id": "plan-storyboard-coverage-v1",
                                "draft_inputs": {"scene_beats": "灯影亮起，水边人停步。"},
                                "draft_outputs": {
                                    "coverage_sequence": "全景建立水巷，再切灯影。",
                                    "continuity_checks": "保持人物视线方向。",
                                },
                            },
                        ]
                    },
                )
            ]
        ),
        AgentModelResponse(text="已编排故事与剪辑方法的草稿。"),
    )
    finished = await submit(
        world, thread.id, AgentRequest(content="整理灯会草稿", request_key="methods"), model=model
    )
    assert finished.status == "completed"
    saved = await world.service.read_skill_product(finished.turn_id, "compose-film-methods")
    assert saved.product.skill_ids == [
        "build-film-story-v1", "plan-cut-delivery-v1", "plan-episode-beats-v1",
        "plan-storyboard-coverage-v1",
    ]
    fields = {item.field: item.value for item in saved.product.outputs}
    assert fields == {
        "story_markdown": draft,
        "cut_outline": "水乡灯会静帧。",
        "subtitle_plan": "灯初上，水巷醒了。",
        "episode_beats": "灯匠发现旧灯需要修补。",
        "episode_handoffs": "本集以点灯结束。",
        "coverage_sequence": "全景建立水巷，再切灯影。",
        "continuity_checks": "保持人物视线方向。",
    }
    assert saved.product.observed_versions[f"project:{world.service.project_id}"] == 1
    assert len(saved.result_hash) == 64 and len(saved.product.output_hash) == 64


@pytest.mark.parametrize("typed_project", [False, True], ids=["unconfirmed-type", "single-comic"])
async def test_empty_project_story_cast_confirms_then_delivers_two_speakers_and_narration(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, tmp_path, typed_project: bool,
) -> None:
    from hashlib import sha256
    from unittest.mock import AsyncMock

    import httpx
    from app.access.guard import select_access_scope
    from app.access.projects import ProjectService
    from app.assets.models import Asset, AssetVersion, ScriptDocument
    from app.config import get_settings
    from app.director.business_flow_worker import _advance_complete_film
    from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key, film_media_key
    from app.director.master_run_models import DirectorMasterRunPlan
    from app.director.master_runs import MasterRunService
    from app.director.story_cast_setup import STORY_CAST_EVENT, STORY_CAST_TOOL
    from app.events.models import EventLog
    from app.execution.models import Artifact
    from app.execution.product_path import execute_media_node_run
    from app.main import create_app
    from app.production import timeline_renderer
    from app.production.application.run_facts import ProductionRunFacts
    from app.production.film_port import FilmProduction
    from app.providers.speech_runtime import build_voice_model_adapter
    from app.shared.db import get_session
    from app.shared.errors import AppError
    from app.shared.security import (
        CSRF_COOKIE,
        CSRF_HEADER,
        SESSION_COOKIE,
        issue_csrf_token,
        issue_session_token,
    )
    from app.storage import minio_store
    from app.workers.complete_film import execute_complete_film_step
    from app.workers.planned_dispatch import require_planned_node_run
    from tests.fixtures.film_narration import (
        SPEECH_ORIGIN,
        seed_local_narrator,
        seed_narration_still,
    )
    from tests.unit.test_director_film_mixed_speech import (
        STORY,
        TAKES,
        _confirm_in_director,
        _draft,
        _tone,
        _verify_mixed_export,
    )

    original = agent_world
    project_id = original.other_project_id
    async with original.factory.begin() as session:
        owner = await session.get(User, original.service.actor_id)
        blank = await session.get(Project, project_id)
        assert owner is not None and blank is not None
        # Keep the existing isolated text-fixture policy. Choose the actual
        # work type through ordinary project metadata, with no production calls.
        if typed_project:
            await ProjectService(session).update_project(
                project_id=project_id, actor=owner, expected_version=blank.version,
                updates={"work_type": "single_comic"},
            )
    world = replace(original, service=DirectorAgentService(
        original.factory, actor_id=original.service.actor_id,
        workspace_id=original.service.workspace_id, project_id=project_id,
        film_production_factory=FilmProduction, run_production_factory=ProductionRunFacts,
    ))
    thread = await world.service.open_thread(AgentThreadCreate())
    cast = {
        "roles": [
            {"kind": "new", "key": "zhou", "name": "小舟", "description": "看守古桥水闸。"},
            {"kind": "new", "key": "lan", "name": "阿岚", "description": "举灯照亮夜里的桥。"},
        ],
        "lines": [
            {
                "episode_number": 1, "scene_number": 1, "shot_number": take.shot_number,
                "role_key": take.key, "dialogue": take.text, "screen_role": "primary",
            }
            for take in TAKES if take.shot_number is not None
        ],
    }
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[AgentToolCall(
            call_id="cast-and-story", name=STORY_CAST_TOOL,
            arguments={"story_markdown": STORY, "cast": cast},
        )]),
        AgentModelResponse(text="请先选择作品类型。"),
    )
    outcome = await submit(world, thread.id, AgentRequest(
        content="从空项目创作灯会故事，安排两位虚构人物分别说话，穿插无角色旁白。",
        request_key="empty-story-cast", intent="director",
    ), model=model)
    async def counts() -> tuple[int, ...]:
        async with world.factory() as session:
            return tuple([
                int((await session.scalar(select(func.count()).select_from(entity).where(
                    entity.project_id == project_id,
                ))) or 0)
                for entity in (Asset, AssetVersion, ScriptDocument, Episode, Shot, NodeRun)
            ] + [int((await session.scalar(select(func.count(ProviderOperation.id)))) or 0)])

    assert await counts() == (0, 0, 0, 0, 0, 0, 0)
    if not typed_project:
        assert not outcome.proposal_ids and outcome.master_run_id is None
        async with world.factory() as session:
            assert not await session.scalar(select(DirectorProposal.id).where(
                DirectorProposal.project_id == project_id,
            ))
        return
    assert len(model.calls) == 1 and outcome.master_run_id is not None, (
        outcome.status, outcome.stop_reason, outcome.halt_receipt,
    )
    [proposal_id] = outcome.proposal_ids
    app = create_app()

    async def request_session():
        async with world.factory() as session:
            yield session

    app.dependency_overrides[get_session] = request_session
    secret = get_settings().session_secret
    csrf = issue_csrf_token(secret=secret)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local-director.fixture",
        headers={"X-Workspace-Id": str(world.service.workspace_id), CSRF_HEADER: csrf},
        cookies={
            SESSION_COOKIE: issue_session_token(user_id=world.service.actor_id, secret=secret),
            CSRF_COOKIE: csrf,
        },
    ) as client:
        url = f"/api/v1/projects/{project_id}/director/proposals/{proposal_id}"
        pending = await client.get(url)
        assert pending.status_code == 200, pending.text
        pending_body = pending.json()
        [document] = [item for item in pending_body["items"]
                      if item["command"] == "story.set_script_document"]
        assert document["payload"]["approved_story_cast"]["cast"] == cast
        all_ids = [item["id"] for item in pending_body["items"]]
        decisions = [{"item_id": item, "decision": "accepted"} for item in all_ids]
        partial = await client.post(url + "/apply", json={"decisions": decisions[:1]})
        assert partial.status_code == 422, partial.text
        assert await counts() == (0, 0, 0, 0, 0, 0, 0)
        applied = await client.post(url + "/apply", json={"decisions": decisions})
        assert applied.status_code == 200, applied.text
        assert set(applied.json()["accepted"]) == set(all_ids)
        assert await counts() == (2, 2, 1, 1, 2, 0, 0)
        replay = await client.post(url + "/apply", json={"decisions": decisions})
        assert replay.status_code == 200 and replay.json() == applied.json()
        assert await counts() == (2, 2, 1, 1, 2, 0, 0)
        returned = await client.get(url)
        assert returned.status_code == 200
        [document] = [item for item in returned.json()["items"]
                      if item["command"] == "story.set_script_document"]
        receipt = document["payload"]["story_cast_receipt"]
        assert [row["speaker"]["display_name"] for row in receipt["lines"]] == ["小舟", "阿岚"]

    async with world.factory.begin() as session:
        project = await session.get(Project, project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project is not None and actor is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        assert await session.scalar(select(func.count(EventLog.id)).where(
            EventLog.project_id == project_id, EventLog.event_type == STORY_CAST_EVENT,
        )) == 1
        planner = MasterRunService(session, actor=actor, project=project)
        run = await planner.get(outcome.master_run_id)
        assert run.current_plan_id is None
        spec = await seed_local_narrator(session, project, actor)
        assert spec.binding_id is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        store = minio_store.InMemoryObjectStore()
        monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
        picture = await seed_narration_still(session, project, actor, store, key="adopted-scene")

    class FilmAfterCast(ScriptedModel):
        async def generate(self, **kwargs):
            if len(self.calls) >= 2:
                self.responses = [AgentModelResponse(text="预览未成立。")]
            elif not self.calls:
                self.responses = [AgentModelResponse(tool_calls=[
                    AgentToolCall(call_id=f"shot-{index}", name="shot_get",
                                  arguments={"shot_id": item["shot_id"]})
                    for index, item in enumerate(receipt["lines"], 1)
                ])]
            else:
                reads = {
                    read["data"]["shot_number"]: read["data"]["saved_dialogue_speaker"]
                    for message in kwargs["messages"] if message.role == "tool"
                    if (read := json.loads(message.content)).get("ok")
                }
                assert len(reads) == 2
                for item in receipt["lines"]:
                    assert reads[item["line"]["shot_number"]] == item["speaker"]
                self.responses = [AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="ordinary-film", name="project_delivery_plan_propose",
                    arguments=_draft(spec.binding_id, (picture, picture, picture), reads),
                )])]
            return await super().generate(**kwargs)

    errors = []
    propose = MasterRunService.propose_complete_film

    async def diagnose(self, *args, **kwargs):
        try:
            return await propose(self, *args, **kwargs)
        except AppError as exc:
            errors.append((str(exc), exc.details))
            raise

    monkeypatch.setattr(MasterRunService, "propose_complete_film", diagnose)
    accepted = await submit(world, thread.id, AgentRequest(
        content="现在根据已确认人物和故事，做出两句对白和一段独立旁白的完整制作方案。",
        request_key="film-after-cast", intent="director",
    ), model=FilmAfterCast())
    async with world.factory() as session:
        traces = list(await session.scalars(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == accepted.turn_id,
        )))
        assert accepted.plan_id is not None, (
            accepted.status, accepted.stop_reason, accepted.halt_receipt, errors,
            [(tool.tool_name, tool.status, tool.result.get("error")) for tool in traces],
        )
        approved = await session.get(DirectorMasterRunPlan, accepted.plan_id)
        assert approved is not None and approved.master_run_id == outcome.master_run_id
        generations = approved.plan_data["complete_film"]["episodes"][0]["generations"]
        assert [slot["execution"]["mode_id"] for slot in generations] == [
            "speech", "narration", "speech",
        ]
        assert generations[0]["execution"]["speaker_asset_version_id"] == (
            receipt["roles"]["zhou"]["asset_version_id"]
        )
        assert "speaker_asset_version_id" not in generations[1]["execution"]
        assert generations[2]["execution"]["speaker_asset_version_id"] == (
            receipt["roles"]["lan"]["asset_version_id"]
        )
    assert (await counts())[-2:] == (0, 0)

    # The static view is a separately adopted, export-eligible picture; the
    # metadata-only cast cards supply the voices, never visual references.
    requests = []
    blocked_network = AsyncMock(side_effect=AssertionError("unmocked upstream"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked_network)

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1" and request.url.path == "/v1/audio/speech"
        body = json.loads(request.content)
        take = next(item for item in TAKES if item.text == body["input"])
        assert body["voice"] == take.voice
        requests.append(take.key)
        wav = _tone(take, 1.5 if take.shot_number == 1 else 2)
        return httpx.Response(200, content=wav, headers={"Content-Type": "audio/wav"})

    async def local_adapter(voice, **_):
        return build_voice_model_adapter(
            voice, base_url=SPEECH_ORIGIN, api_key="synthetic",
            transport=httpx.MockTransport(respond),
        )

    monkeypatch.setattr("app.execution.voice_path.get_voice_adapter", local_adapter)
    real_render = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: real_render)
    async with world.factory() as session:
        project = await session.get(Project, project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project is not None and actor is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        production = FilmProduction(session)
        service = MasterRunService(
            session, actor=actor, project=project, film_production=production,
            run_production=ProductionRunFacts(session),
        )
        approved = await service.get_plan(outcome.master_run_id, accepted.plan_id)
        ready = await service.complete_film_preview(approved)
        assert ready is not None and ready.new_provider_calls == 3
        [film_proposal_id] = accepted.proposal_ids
        await _confirm_in_director(
            session, project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
            proposal_id=film_proposal_id, decision_id=approved.decision_ref,
            run_id=outcome.master_run_id, plan_id=approved.id, preview=ready,
        )
        assert not requests
        flows = service._flows()
        instances = {row.flow_key: row for row in await flows.list_for_run(outcome.master_run_id)}

        async def advance(key):
            await _advance_complete_film(
                session, actor=actor, project=project, service=flows, instance=instances[key],
                execute_step=execute_complete_film_step, film_production=production,
            )
            return await flows.complete_film_receipts(instances[key].id)

        saved = (await advance(STORY_FLOW_KEY))["apply_story"]["episodes"]["1"]
        assert saved["script_document_id"] == receipt["script_document_id"]
        for take in reversed(TAKES):
            target = film_media_key(1, take.key)
            queued = (await advance(target))["generate_media"]
            await execute_media_node_run(
                session, node_run_id=UUID(queued["node_run_id"]), store=store,
                before_planned_dispatch=require_planned_node_run,
            )
            selection = (await advance(target))["adopt_media"]["voice_selection"]
            if take.shot_number is None:
                assert "shot_id" not in selection
                assert selection["narration_target"]["episode_id"] == saved["episode_id"]
            else:
                cast_shot = receipt["lines"][take.shot_number - 1]
                assert selection["shot_id"] == cast_shot["shot_id"]
                node = await session.get(NodeRun, UUID(queued["node_run_id"]))
                assert node is not None
                voice = node.input_snapshot["film_generation"]["execution"]
                assert voice["speaker_asset_version_id"] == cast_shot["speaker"]["asset_version_id"]
        assert requests == [take.key for take in reversed(TAKES)]
        episode = film_episode_key(1)
        assert "save_edit" in await advance(episode)
        queued = (await advance(episode))["queue_export"]
        await execute_media_node_run(
            session, node_run_id=UUID(queued["node_run_id"]), store=store,
            before_planned_dispatch=require_planned_node_run,
        )
        delivered = (await advance(episode))["deliver"]
        mp4, srt = tmp_path / "empty-cast.mp4", tmp_path / "empty-cast.srt"
        for path, field in ((mp4, "artifact_id"), (srt, "subtitle_artifact_id")):
            artifact = await session.get(Artifact, UUID(delivered[field]))
            assert artifact is not None
            body = await store.get_bytes(object_key=artifact.object_key)
            assert sha256(body).hexdigest() == artifact.content_hash
            path.write_bytes(body)
        _verify_mixed_export(mp4, srt)
        for key in instances:
            await advance(key)
        assert requests == [take.key for take in reversed(TAKES)]
    blocked_network.assert_not_called()


@pytest.mark.parametrize(
    "revoked", [False, True], ids=["live-source", "revoked-before-publication"],
)
async def test_skill_output_conflict_waits_without_proposing_or_producing(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, revoked: bool,
) -> None:
    from app.access.models import ProjectCreativeProfile
    from app.director import admission_creative_facts
    from app.director.business_flow_models import DirectorBusinessFlowInstance
    from app.director.creative_capabilities.contracts import CreativeOutputField
    from app.director.creative_capabilities.registry import build_skill_registry
    from app.director.creative_capabilities.skill_library import BASELINE_SKILLS, WORK_METHODS
    from app.director.master_run_models import DirectorMasterRunPlan
    from app.director.proposal_bridge import ProposalBridge

    world = agent_world
    permissions = _selected_research_fixture(monkeypatch)
    field = CreativeOutputField(field="subtitle_plan", description="冲突测试字幕")
    methods = [
        spec.model_copy(update={
            "skill_version": str(index + 2),
            "required_context": ["source_material"],
            "input_contract": [],
            "output_contract": [field],
        })
        for index, spec in enumerate(BASELINE_SKILLS[:2])
    ]
    fixture_registry = build_skill_registry([*BASELINE_SKILLS, *WORK_METHODS, *methods])
    build_snapshot = admission_creative_facts.build_agent_skill_context
    monkeypatch.setattr(
        admission_creative_facts, "build_agent_skill_context",
        lambda **kwargs: build_snapshot(**kwargs, registry=fixture_registry),
    )
    async with world.factory.begin() as session:
        session.add(ProjectCreativeProfile(
            project_id=world.service.project_id,
            selected_skill_ids=[method.skill_key for method in methods],
        ))
    if revoked:
        run_tool = ProposalBridge.tool_step

        async def withdraw_before_publish(self, context, lease, call, step):
            result = await run_tool(self, context, lease, call, step)
            if call.name == "creative_skill_run":
                permissions.allowed = False
            return result

        monkeypatch.setattr(ProposalBridge, "tool_step", withdraw_before_publish)

    alternatives = ["桥头先听水声。", "桥头先听夜钟。"]
    model = ScriptedModel(AgentModelResponse(tool_calls=[
        AgentToolCall(call_id="conflicting-methods", name="creative_skill_run", arguments={
            "methods": [
                {"skill_id": spec.skill_key, "draft_outputs": {"subtitle_plan": f" {value} "}}
                for spec, value in zip(methods, alternatives, strict=True)
            ],
        }),
        AgentToolCall(
            call_id="must-not-propose", name="project_delivery_plan_propose", arguments={},
        ),
    ]))
    thread = await world.service.open_thread(AgentThreadCreate())
    result = await submit(
        world, thread.id, AgentRequest(
            content="为石桥短片拟字幕", request_key="conflicting-methods", intent="create_goal",
            research_ref=ResearchDiscussionRef(
                result_id=uuid4(), revision_id=uuid4(), content_hash="a" * 64,
            ),
        ),
        model=model,
    )

    async with world.factory() as session:
        receipts = list(await session.scalars(
            select(DirectorToolCall).where(DirectorToolCall.turn_id == result.turn_id)
        ))
        [receipt] = [row for row in receipts if row.call_id == "conflicting-methods"]
        assert receipt.result["ok"] is False
        assert receipt.result["data"] is None
        error = receipt.result["error"]
        assert error["code"] == "SkillOutputConflict"
        assert error["retry_class"] == "none"
        assert len(receipts) == 1, "the unopened user choice must stop subsequent tools"
        evidence = error["details"]["conflict"]
        saved_turn = await session.get(DirectorTurn, result.turn_id)
        assert saved_turn is not None
        frozen_context = saved_turn.intent_snapshot["skills"]["context_hash"]
        assert evidence["source_context_hash"] == frozen_context
        [origin] = saved_turn.response_summary["source_basis"]["origins"]
        assert origin["kind"] == "research" and origin["turn_id"] == str(result.turn_id)
        assert receipt.result["observed_versions"][f"project:{world.service.project_id}"] == 1
        [conflict] = evidence["fields"]
        assert conflict["field"] == "subtitle_plan"
        assert [
            (row["skill_id"], row["skill_version"], row["contract_hash"], row["value"])
            for row in conflict["alternatives"]
        ] == [
            (spec.skill_key, spec.skill_version, spec.contract_hash, value)
            for spec, value in zip(methods, alternatives, strict=True)
        ]
        for entity in (
            DirectorProposal, DirectorProposalItem, DirectorMasterRunPlan,
            DirectorBusinessFlowInstance, NodeRun, ProviderOperation,
        ):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0

    public = await world.service.read_tools(result.turn_id)
    assert public["tools"][0]["error"]["details"] == {}
    assert all(value not in str(public) for value in alternatives)
    assert len(model.calls) == 1 and not result.proposal_ids and result.plan_id is None
    visible = (await world.service.read_thread(thread.id))["messages"]
    if revoked:
        assert result.status == "stale" and result.assistant_message_id is None
        assert all(value not in str(visible) for value in alternatives)
    else:
        assert result.status == "completed" and result.assistant_message_id is not None
        answer = visible[-1]
        assert answer["id"] == result.assistant_message_id
        assert answer["question"] is not None and len(answer["question"].options) == 2
        assert all(value in answer["content"] for value in alternatives)
        follow = await submit(
            world, thread.id, AgentRequest(
                content=answer["question"].options[0], request_key="ordinary-skill-choice",
                question_message_id=answer["id"], intent="conversation",
            ),
            model=ScriptedModel(AgentModelResponse(text="已记下草稿选择，继续讨论。")),
        )
        assert follow.status == "completed"
        assert follow.master_run_id is None and follow.plan_id is None and not follow.proposal_ids


async def test_project_turns_follow_verified_scope_and_never_copy_parent_notes(agent_world):
    world = agent_world
    project = await world.service.open_thread(AgentThreadCreate())
    async with world.factory.begin() as session:
        shot = await session.get(Shot, world.shot_id)
        scene = await session.get(Scene, shot.scene_id)
        sibling = Shot(project_id=shot.project_id, scene_id=scene.id, shot_number=2,
                       visual_description="Bridge at dusk")
        other = Scene(episode_id=scene.episode_id, scene_number=2, location_name="Market",
                      time_of_day="day")
        session.add_all([sibling, other])
    child = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=shot.id,
    ))
    global_rule, scene_rule = "全片不要苦情结尾", "本场只听脚步声"
    local_rule = "仅此镜破例加一声钟响"

    async def discuss(key, target, quote=None, *, parent=project, **extra):
        ui = {"episode_id": scene.episode_id, "selected_refs": [
            {"kind": "shot" if isinstance(target, Shot) else "scene", "id": target.id},
        ]} if target else None
        model = ScriptedModel(_memory_reply("已记录", [
            _note("constraint", "current_user", quote, **extra),
        ]) if quote else AgentModelResponse(text="继续"))
        result = await submit(world, parent.id, AgentRequest(
            content=quote or "回看要求", request_key=key, ui_context=ui,
        ), model=model)
        assert result.status == "completed"
        if quote:
            assert result.memory_status == "updated"
        return model

    await discuss("global", shot, global_rule)
    await discuss("scene", shot, scene_rule)
    page = await world.service.read_thread(project.id)
    first, second = page["memory"].items
    assert (first.scope_entity_id, second.scope_entity_id) == (shot.project_id, scene.id)
    await discuss("shot", shot, local_rule, exception_to=second.id)
    for key, target, expected in (("sibling", sibling, [global_rule, scene_rule]),
                                  ("away", other, [global_rule]),
                                  ("back", shot, [global_rule, scene_rule, local_rule])):
        model = await discuss(key, target)
        assert [i["quotes"][0] for i in _visible_memory(model)["items"]] == expected
        for excluded in {scene_rule, local_rule} - set(expected):
            assert all(excluded not in m.content for m in model.calls[0]["messages"])
    inherited = await discuss("child", None, "本镜采用逆光", parent=child)
    assert {i["quotes"][0] for i in _visible_memory(inherited)["items"]} == {
        global_rule, scene_rule, local_rule,
    }
    async with world.factory() as session:
        stored = await session.scalar(select(DirectorMessage).where(
            DirectorMessage.thread_id == child.id, DirectorMessage.role == "assistant",
        ))
        assert len(stored.metadata_json["conversation_memory"]["entries"]) == 1
    pending = ScriptedModel(AgentModelResponse(text="不应再发送"))
    acceptance = await accept_turn(world, child.id, AgentRequest(
        content="请回看", request_key="before-forget",
    ), model=pending)
    forgotten = (await world.service.read_thread(project.id))["memory"].items[-1]
    forget = "忘记钟声的例外"
    result = await submit(world, project.id, AgentRequest(
        content=forget, request_key="forget-bell", ui_context={"selected_refs": [
            {"kind": "shot", "id": shot.id},
        ]},
    ), model=ScriptedModel(_memory_reply("已忘记", forget=[{
        "item_id": forgotten.id, "evidence": {"source": "current_user", "quote": forget},
    }])))
    assert result.memory_status == "updated"
    assert (await execute(world, acceptance, model=pending)).status == "stale"
    assert not pending.calls
    for index, (thread, target) in enumerate(((child, None), (project, shot))):
        model = await discuss(f"forgotten-{index}", target, parent=thread)
        assert all(local_rule not in m.content for m in model.calls[0]["messages"])
        assert any(global_rule in m.content for m in model.calls[0]["messages"])

@pytest.mark.parametrize("damage", ["overflow", "corrupt", "legacy"])
async def test_untrusted_memory_never_reactivates_old_text(agent_world, damage):
    from app.director.memory_records import _hash

    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    original = "全片禁用旧地名红石桥"
    first = await submit(world, thread.id, AgentRequest(content=original, request_key="old"),
                         model=ScriptedModel(_memory_reply("已记录", [
                             _note("constraint", "current_user", original),
                         ])))
    async with world.factory.begin() as session:
        message = await session.get(DirectorMessage, first.assistant_message_id)
        turn = await session.get(DirectorTurn, first.turn_id)
        record = dict(message.metadata_json["conversation_memory"])
        identity = record["entries"][0]["id"]
        if damage == "overflow":
            keys = [f"{uuid4()}:{'0' * 64}" for _ in range(128)]
            # A consistent ordered record after its JSONB object keys have been reordered.
            record["suppression_order"] = keys
            record["suppressed"] = {key: [[0, 1]] for key in reversed(keys)}
        elif damage == "legacy":
            note = {k: v for k, v in record["entries"][0].items() if k not in {
                "scope_type", "scope_entity_id", "source_thread_id", "independent_of_profile",
                "stability", "id",
            }}
            record["entries"] = [dict(note, id=_hash(note))]
            record.pop("suppression_order")
        message.metadata_json = {"conversation_memory": record}
        turn.response_summary = {**turn.response_summary, "memory_update": {
            **turn.response_summary["memory_update"], "record_hash": _hash(record),
        }}
    if damage != "legacy":
        forgotten = await submit(world, thread.id, AgentRequest(
            content="别再记这个了", request_key="forget",
        ), model=ScriptedModel(_memory_reply("已忘记", forget=[{
            "item_id": identity, "evidence": {"source": "current_user", "quote": "别再记这个了"},
        }])))
        assert forgotten.memory_status == "updated"
        async with world.factory.begin() as session:
            row = await session.get(DirectorMessage, forgotten.assistant_message_id)
            if damage == "corrupt":
                row.metadata_json = {}
            else:
                saved = row.metadata_json["conversation_memory"]
                assert saved["historical_update_restricted"] and len(saved["suppressed"]) == 128
                assert saved["history_before"]
                assert saved["suppression_order"][:-1] == keys[1:]
                assert set(saved["suppressed"]) == set(saved["suppression_order"])
    model = ScriptedModel(AgentModelResponse(tool_calls=[
        AgentToolCall(name="history_search", call_id="search", arguments={"query": "红石桥"}),
        AgentToolCall(name="director_history_read", call_id="range", arguments={}),
    ]), AgentModelResponse(text="重新确认要求。"))
    result = await submit(world, thread.id, AgentRequest(content="回看要求", request_key="after"),
                          model=model)
    assert result.status == "completed" and len(model.calls) == 2
    assert all(original not in m.content for call in model.calls for m in call["messages"])
    assert not _visible_memory(model)["items"]
    transcript = await world.service.read_thread(thread.id)
    assert transcript["messages"][0]["content"] == original
    if damage == "legacy":
        assert transcript["memory"].items[0].stale_reason == "scope_unconfirmed"
    fresh = await submit(world, thread.id, AgentRequest(content=original, request_key="new"),
                         model=ScriptedModel(_memory_reply("重新记住", [
                             _note("constraint", "current_user", original),
                         ])))
    assert fresh.memory_status == "updated"
    new_page = await world.service.read_thread(thread.id)
    [current] = [note for note in new_page["memory"].items if note.status == "active"]
    assert current.evidence_message_ids == [new_page["messages"][-2]["id"]]
    assert current.id != identity


async def test_memory_capacity_and_ambiguous_target_do_not_displace_rules(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    focus = {"selected_refs": [{"kind": "shot", "id": world.shot_id}]}
    content = "改得轻松一点"
    ambiguous = await submit(world, thread.id, AgentRequest(
        content=content, request_key="incidental", ui_context=focus,
    ), model=ScriptedModel(_memory_reply("收到", [_note("preference", "current_user", content)])))
    assert ambiguous.memory_issue == "scope_unconfirmed"
    explicit = await submit(world, thread.id, AgentRequest(
        content=content, request_key="explicit", ui_context=focus, memory_scope="episode",
    ), model=ScriptedModel(_memory_reply("收到", [_note("preference", "current_user", content)])))
    assert explicit.memory_status == "updated"
    long_quotes = [str(index) + "桥" * 1050 for index in range(3)]
    over = await submit(world, thread.id, AgentRequest(
        content="，".join(long_quotes), request_key="too-large", memory_scope="project",
    ), model=ScriptedModel(_memory_reply("收到", [
        _note("constraint", "current_user", quote) for quote in long_quotes
    ])))
    assert over.memory_status == "invalid" and over.memory_issue == "memory_budget_exceeded"
    page = await world.service.read_thread(thread.id)
    [entry] = page["memory"].items
    assert entry.scope_type == "episode" and not entry.personal_skill_eligible
    assert entry.quotes == [content]

@pytest.mark.parametrize("revise_active", [False, True], ids=["pending", "active"])
async def test_ordinary_director_builds_and_revises_a_pending_film_from_the_same_chat(
    agent_world: AgentWorld, monkeypatch: pytest.MonkeyPatch, revise_active: bool,
) -> None:
    """Real Turn/plan/source/decision persistence; only the text model is scripted."""
    from hashlib import sha256

    from app.assets.models import ScriptDocument
    from app.director.agent_contracts import fingerprint
    from app.director.business_flow_models import DirectorBusinessFlowInstance
    from app.director.master_run_models import (
        DirectorMasterRun,
        DirectorMasterRunControlReceipt,
        DirectorMasterRunPlan,
    )
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.production.film_port import FilmProduction
    from app.storage import minio_store
    from tests.fixtures.film_narration import STORY, film_proposal, seed_narration_still

    world = agent_world
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    world.service = DirectorAgentService(
        world.factory, actor_id=world.service.actor_id, workspace_id=world.service.workspace_id,
        project_id=world.service.project_id, film_production_factory=FilmProduction,
    )
    async with world.factory() as session:
        project = await session.get(Project, world.service.project_id)
        actor = await session.get(User, world.service.actor_id)
        assert project and actor
        project.work_type, project.planned_episode_count = "single_comic", 1
        asset = await seed_narration_still(session, project, actor, store)
        session.add(ScriptDocument(
            project_id=project.id, imported_by=actor.id, filename="lantern.md", raw_text=STORY,
            content_hash=sha256(STORY.encode()).hexdigest(),
        ))
        await session.commit()

    thread = await world.service.open_thread(AgentThreadCreate())

    def ordinary(content: str, key: str) -> AgentRequest:
        return AgentRequest(content=content, request_key=key, intent="director")

    async def counts(*tables):
        async with world.factory() as session:
            return tuple([
                int(await session.scalar(select(func.count()).select_from(table)) or 0)
                for table in tables
            ])

    ask = ScriptedModel(AgentModelResponse(text="可以先讨论字幕和节奏。"))
    discussion = await submit(
        world, thread.id, ordinary("你有什么建议？", "natural-chat"), model=ask,
    )
    assert discussion.status == "completed" and discussion.master_run_id is None
    assert not discussion.proposal_ids
    assert await counts(DirectorMasterRun, DirectorMasterRunPlan) == (0, 0)

    args = film_proposal(asset)
    proposal_response = AgentModelResponse(tool_calls=[AgentToolCall(
        call_id="film-draft", name="project_delivery_plan_propose", arguments=args,
    )])
    old = await submit(
        world, thread.id,
        AgentRequest(content="用现有静图做短片", request_key="old-composer"),
        model=ScriptedModel(proposal_response, AgentModelResponse(text="没有可用的提案入口。")),
    )
    assert not old.proposal_ids and old.plan_id is None
    async with world.factory() as session:
        audit = await session.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == old.turn_id,
        ))
        assert audit and audit.result["error"]["code"] == "ToolNotFound"
    assert await counts(DirectorMasterRun, DirectorMasterRunPlan) == (0, 0)

    missing_asset = {**asset, "asset_version_reference_id": str(uuid4())}
    invalid = await submit(
        world, thread.id, ordinary("先用没有资格的图", "natural-invalid-draft"),
        model=ScriptedModel(
            AgentModelResponse(tool_calls=[AgentToolCall(
                call_id="invalid-film", name="project_delivery_plan_propose",
                arguments=film_proposal(missing_asset),
            )]),
            AgentModelResponse(text="没有符合要求的图。"),
        ),
    )
    assert invalid.plan_id is None and invalid.master_run_id is None
    assert await counts(DirectorMasterRun, DirectorMasterRunPlan) == (0, 0)

    initial_model = ScriptedModel(proposal_response)
    initial_request = ordinary("用静图做短片，我看一下完整方案。", "natural-draft")
    queued = await accept_turn(world, thread.id, initial_request, model=initial_model)
    assert queued.master_run_id is None
    assert await counts(DirectorMasterRun, DirectorMasterRunPlan) == (0, 0)
    first = await execute(world, queued, model=initial_model)
    assert first.status == "completed" and first.master_run_id and first.plan_id, first
    assert first.proposal_ids and first.proposal_item_ids
    assert await counts(DirectorMasterRun, DirectorMasterRunPlan) == (1, 1)
    assert await counts(DirectorBusinessFlowInstance, NodeRun, ProviderOperation) == (0, 0, 0)
    replayed = await execute(world, queued, model=initial_model)
    assert replayed.plan_id == first.plan_id and len(initial_model.calls) == 1
    replay_acceptance, accepted_again = await world.service.accept(thread.id, initial_request)
    receipt = await world.service.read_request(thread.id, initial_request.request_key)
    assert not accepted_again and replay_acceptance == queued == receipt.acceptance
    assert receipt.turn.master_run_id == first.master_run_id
    assert receipt.turn.plan_id == first.plan_id

    if revise_active:
        async with world.factory() as session:
            from app.access.guard import select_access_scope

            project = await session.get(Project, world.service.project_id)
            actor = await session.get(User, world.service.actor_id)
            assert project and actor
            await select_access_scope(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
            )
            service = ProposalService(session, actor=actor, film_production=FilmProduction(session))
            applied = await service.partial_apply(
                project=project, proposal_id=first.proposal_ids[0],
                apply_input=PartialApplyInput(decisions=[ProposalDecision(
                    item_id=first.proposal_item_ids[0], decision="accepted",
                )]),
            )
            assert applied.accepted and not applied.failed
            await session.commit()
    before_flows = await counts(DirectorBusinessFlowInstance, NodeRun, ProviderOperation)
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, first.master_run_id)
        assert run and run.current_plan_id == (first.plan_id if revise_active else None)
        before = (run.status, run.desired_state, run.revision, run.control_epoch)

    current_discussion = await submit(
        world, thread.id, ordinary("现在到哪一步了？", "natural-current-status"),
        model=ScriptedModel(AgentModelResponse(text="先核对目前的目标。")),
    )
    assert current_discussion.status == "completed" and current_discussion.master_run_id is None
    assert await counts(DirectorMasterRunControlReceipt) == (0,)

    class ReviseModel(ScriptedModel):
        def __init__(self, *, bad: bool = False) -> None:
            super().__init__()
            self.bad = bad

        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            messages = kwargs["messages"]
            results = {
                m.tool_call_id: json.loads(m.content) for m in messages if m.role == "tool"
            }
            if "revise-film" in results:
                assert self.bad and not results["revise-film"]["ok"]
                return AgentModelResponse(text="没有改变原方案。")
            if "read-film" not in results:
                facts = [
                    json.loads(m.content).get("recorded_facts", {})
                    for m in messages if m.role == "system" and m.content.startswith("{")
                ]
                base = next(base for part in facts for base in part.get("film_revision_bases", []))
                assert base["plan_id"] == str(first.plan_id)
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="read-film", name="project_film_plan_section_get",
                    arguments={
                        "base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 0,
                    },
                )])
            page = results["read-film"]["data"]
            [row] = page["items"]
            clip = json.loads(row["fragment"])
            return AgentModelResponse(tool_calls=[AgentToolCall(
                call_id="revise-film", name="project_delivery_plan_propose", arguments={
                    "revision": {"base": page["base"], "changes": [{
                        "kind": "replace_clip", "episode_number": 1, "clip_ordinal": 0,
                        "expected_hash": ("b" * 64 if self.bad else row["item_hash"]),
                        "clip": {**clip, "subtitle": "灯影映在水中。"},
                    }]},
                },
            )])

    refused = await submit(
        world, thread.id, ordinary("试着改错的版本", "natural-refused-revision"),
        model=ReviseModel(bad=True),
    )
    assert refused.plan_id is None and refused.master_run_id is None
    async with world.factory() as session:
        same = await session.get(DirectorMasterRun, first.master_run_id)
        assert same is not None
        assert (same.status, same.desired_state, same.revision, same.control_epoch) == before
    assert await counts(DirectorMasterRunControlReceipt) == (0,)

    revised = await submit(
        world, thread.id, ordinary("只把字幕改为灯影映在水中。", "natural-revise"),
        model=ReviseModel(),
    )
    assert revised.status == "completed" and revised.master_run_id == first.master_run_id, revised
    assert revised.plan_id and revised.plan_id != first.plan_id
    async with world.factory() as session:
        run = await session.get(DirectorMasterRun, first.master_run_id)
        original = await session.get(DirectorMasterRunPlan, first.plan_id)
        changed = await session.get(DirectorMasterRunPlan, revised.plan_id)
        turn = await session.get(DirectorTurn, revised.turn_id)
        assert run and original and changed and turn
        assert turn.context_hash == fingerprint(turn.intent_snapshot)
        assert run.current_plan_id == (first.plan_id if revise_active else None)
        assert run.status == ("paused" if revise_active else "planning")
        assert run.control_epoch == before[3] + int(revise_active)
        current_item = await session.get(DirectorProposalItem, changed.decision_ref)
        original_item = await session.get(DirectorProposalItem, original.decision_ref)
        assert current_item and current_item.status == "pending"
        assert original_item and original_item.status == ("accepted" if revise_active else "stale")
        [old_clip] = original.plan_data["complete_film"]["episodes"][0]["clips"]
        assert changed.plan_data["complete_film"]["episodes"][0]["clips"] == [
            {**old_clip, "subtitle": "灯影映在水中。"}
        ]
    assert await counts(DirectorMasterRun) == (1,)
    assert await counts(DirectorMasterRunControlReceipt) == (int(revise_active),)
    assert await counts(DirectorBusinessFlowInstance, NodeRun, ProviderOperation) == before_flows
