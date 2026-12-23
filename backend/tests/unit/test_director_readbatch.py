"""Frozen project read grants, real tool sessions and a synthetic chat transport."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Asset
from app.config import Settings
from app.contracts.agent import AgentMessage
from app.director import agent_tools, text_admission
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.assistant_models import DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.text_admission import ResolvedAgentTextModel
from app.director.turn_models import DirectorTurn
from app.providers.capabilities import Capability
from app.providers.contracts.text import TextGenerateRequest, TextMessage, text_request_hash
from app.providers.errors import InvalidOptionCombinationError
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.registry import ModelRegistry
from app.providers.text_model import CapabilityTextModel
from app.shared.errors import ConflictError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from tests.unit.test_director_agent_service import accept_turn, execute
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_litellm_text_bridge import strict_text_budget

READS = ("project_get", "assets_list", "scenes_list")


class Chat:
    def __init__(self, *, parallel=True, outcome="success", shot_id=None, single=False):
        self.outcome = outcome
        self.single = single
        self.reads = (*READS[:2], "shot_get") if shot_id else READS
        self.shot_id = shot_id
        self.checked = []
        self.sent = []
        self.budget = strict_text_budget(context_window_tokens=128000)
        manifest = litellm_logical_manifest("synthetic-read-model")
        capabilities = {"tool_calling": True, "tool_results": True}
        if parallel is not None:
            capabilities["parallel_calls"] = parallel
        resolution = {
            "model_id": manifest.id, "connection_revision_id": "revision-one",
            "text_context_budget": self.budget.model_dump(mode="json"),
            "text_capabilities": capabilities,
        }
        manifest.metadata.update(resolution)
        self.adapter = LiteLLMModelAdapter(
            manifest, transport=httpx.MockTransport(self.respond),
            settings=Settings(_env_file=None, litellm_gateway_url="https://synthetic.invalid",
                              litellm_api_key="fixture"),
        )
        registry = ModelRegistry()
        registry.register(manifest, self.adapter)
        self.model = ResolvedAgentTextModel(
            manifest.id, resolution, CapabilityTextModel(registry, model_id=manifest.id), {},
        )

    async def resolve(self, _session, *, project):
        return self.model

    def respond(self, request):
        body = json.loads(request.content)
        if request.url.path.endswith("/context-check"):
            self.checked.append(body)
            estimated = body.get("metadata", {}).get("dramaforge_context_estimate")
            return httpx.Response(200, json={
                "counting_mode": "estimated" if estimated else "exact",
                "contract_hash": self.budget.fingerprint(), "input_tokens": 500,
                "request_hash": text_request_hash(body["model"], body),
                "reserved_output_tokens": self.budget.reserved_output_tokens,
                "context_window_tokens": self.budget.context_window_tokens,
                "counter_version": self.budget.counter_version, "proof": "mock-proof",
            })
        self.sent.append(body)
        if self.outcome == "unknown":
            raise httpx.ReadTimeout("simulated lost response", request=request)
        if self.outcome == "funding":
            return httpx.Response(402, json={"error": {"code": "insufficient_balance"}})
        index = len(self.sent) - 1
        names = self.reads[index:index + 1] if self.single else self.reads if index == 0 else ()
        if names:
            calls = [{
                "id": name, "type": "function", "function": {
                    "name": name, "arguments": json.dumps(
                        {"shot_id": str(self.shot_id)} if name == "shot_get" else {},
                    ),
                },
            } for name in names]
            return httpx.Response(200, json={"choices": [{
                "message": {"tool_calls": calls}, "finish_reason": "tool_calls",
            }]})
        return httpx.Response(200, json={"choices": [{
            "message": {"content": "Ready"}, "finish_reason": "stop",
        }]})


@pytest.mark.parametrize("parallel", [None, False, 1, "true"])
async def test_unverified_capability_cannot_enable_parallel_on_the_wire(parallel):
    chat = Chat(parallel=parallel)
    tools = [{"type": "function", "function": {"name": name}} for name in READS]
    model = chat.model.for_turn_tools(tools, allow_parallel=True)
    messages = [AgentMessage(role="user", content="read")]
    payload = model.prepare_request(messages=messages, tools=tools).payload
    assert payload.parallel_tool_calls is False
    assert model.prepare_request(messages=messages, tools=[]).payload.parallel_tool_calls is None
    with pytest.raises(InvalidOptionCombinationError):
        await chat.adapter.translate(Capability.TEXT_GENERATE, TextGenerateRequest(
            messages=[TextMessage(role="user", content="read")], tools=tools,
            parallel_tool_calls=True,
        ), [])
    assert not chat.sent and not chat.checked


def test_parallel_grant_is_local_to_the_exact_admitted_tools():
    chat = Chat()
    tools = [{"type": "function", "function": {"name": name}} for name in READS]
    messages = [AgentMessage(role="user", content="read")]
    model = chat.model.for_turn_tools(tools, allow_parallel=True)
    assert model.parallel_enabled and not chat.model.parallel_enabled
    assert model.resolution == chat.model.resolution
    parallel = model.prepare_request(messages=messages, tools=tools)
    serial = chat.model.prepare_request(messages=messages, tools=tools)
    assert parallel.wire_identity() != serial.wire_identity()
    tools[0]["function"]["name"] = "shot_prompt_propose"
    with pytest.raises(ConflictError):
        model.prepare_request(messages=messages, tools=tools)
    assert not chat.sent and not chat.checked


@pytest.mark.parametrize("case", [
    "parallel", "mixed", "scope", "undeclared", "revoked", "timeout",
])
async def test_frozen_turn_controls_wire_and_concurrency(agent_world, monkeypatch, case):
    world = agent_world
    chat = Chat(parallel=None if case == "undeclared" else True,
                shot_id=world.shot_id if case == "scope" else None)
    monkeypatch.setattr(text_admission, "resolve_agent_text_model", chat.resolve)
    enabled = case in {"parallel", "revoked", "timeout"}
    thread = await world.service.open_thread(
        AgentThreadCreate(scope_type="shot", scope_entity_id=world.shot_id)
        if case == "scope" else AgentThreadCreate()
    )
    async with world.factory() as session:
        asset = Asset(project_id=world.service.project_id, kind="character", name="Guide",
                      description="Synthetic blue jacket", allow_ai=True)
        session.add(asset)
        await session.commit()
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="Read the project", request_key="batch",
        resume_policy="manual" if case == "mixed" else "auto_on_checkpoint",
    ), model=chat.model)

    bridge = world.service._lifecycle._proposals
    original_step = bridge.tool_step
    in_flight = dispatch_peak = 0

    async def dispatch(*args, **kwargs):
        nonlocal in_flight, dispatch_peak
        in_flight += 1
        dispatch_peak = max(in_flight, dispatch_peak)
        try:
            await asyncio.sleep(0)
            return await original_step(*args, **kwargs)
        finally:
            in_flight -= 1

    monkeypatch.setattr(bridge, "tool_step", dispatch)
    # SQLite has no SELECT FOR UPDATE. Serialize only the durable journal sections,
    # leaving the actual ToolExecutor sessions and scope checks independent.
    transaction = bridge._tool_transaction
    journal_lock = asyncio.Lock()

    @asynccontextmanager
    async def journal():
        async with journal_lock, transaction() as pair:
            yield pair

    monkeypatch.setattr(bridge, "_tool_transaction", journal)
    sessions = []
    readers = asyncio.Barrier(3)
    active = peak = 0
    retry = case == "parallel"

    class Reader(AgentReadService):
        async def assets(self, **kwargs):
            if case == "timeout":
                raise TimeoutError
            return await super().assets(**kwargs)

        async def project(self):
            nonlocal active, peak, retry
            if self._session in sessions:
                return await super().project()
            sessions.append(self._session)
            active += 1
            peak = max(peak, active)
            try:
                if enabled and len(sessions) <= 3:
                    await readers.wait()
                result = await super().project()
                if retry:
                    retry = False
                    raise DBAPIError(None, None, ConnectionError(), connection_invalidated=True)
                return result
            finally:
                active -= 1

    monkeypatch.setattr(agent_tools, "AgentReadService", Reader)
    # Give the shared in-memory SQLite connection back before publishing receipts.
    if enabled:
        read = agent_tools.ToolExecutor.execute
        released = asyncio.Barrier(3)

        async def wait_for_readers(self, **kwargs):
            result = await read(self, **kwargs)
            await released.wait()
            return result

        monkeypatch.setattr(agent_tools.ToolExecutor, "execute", wait_for_readers)

    if case == "revoked":
        original = world.service._model_calls.model_step

        async def revoke_before_next_send(*args, **kwargs):
            if chat.sent:
                async with world.factory() as session:
                    stored = await session.get(Asset, asset.id)
                    stored.allow_ai = False
                    await session.commit()
            return await original(*args, **kwargs)

        monkeypatch.setattr(world.service._model_calls, "model_step", revoke_before_next_send)

    async with asyncio.timeout(10):
        result = await execute(world, accepted, model=chat.model)
    if case == "parallel":
        replay = await execute(world, accepted, model=chat.model)
        assert replay == result
    assert dispatch_peak == peak == (3 if enabled else 1)
    assert len(sessions) == (4 if case == "parallel" else 3)
    assert len(chat.checked) == len(chat.sent) == (1 if case == "revoked" else 2)
    for checked, sent in zip(chat.checked, chat.sent, strict=True):
        assert checked["parallel_tool_calls"] is sent["parallel_tool_calls"] is enabled
        expected = text_request_hash(checked["model"], checked)
        assert text_request_hash(sent["model"], sent) == expected
    async with world.factory() as session:
        audits = list(await session.scalars(
            select(DirectorToolCall).order_by(DirectorToolCall.step),
        ))
        assert [row.call_id for row in audits] == list(chat.reads)
        assert [row.result["ok"] for row in audits] == [True, case != "timeout", True]
        assert sum(row.result["provenance"].get("read_attempts") == "2" for row in audits) == (
            1 if case == "parallel" else 0
        )
        invocations = list(await session.scalars(select(DirectorInvocation)))
        assert len(invocations) == len(chat.sent)
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert turn.model_resolution == chat.model.resolution
        assert set(turn.response_summary["tool_source_bases"]) == {
            row.call_id for row in audits if row.result["ok"]
        }
    if case == "revoked":
        assert result.stop_reason == "context_stale" and result.assistant_message_id is None
        assert "Synthetic blue jacket" not in json.dumps(chat.sent)
    else:
        assert result.status == "completed" and not result.proposal_ids
        messages = chat.sent[1]["messages"]
        assert [row["id"] for row in messages[-4]["tool_calls"]] == list(chat.reads)
        assert [row["tool_call_id"] for row in messages[-3:]] == list(chat.reads)
        if case == "timeout":
            error = json.loads(messages[-2]["content"])["error"]
            assert error["code"] == "ToolTimeout" and error["retry_class"] == "transient"
        else:
            assert "Synthetic blue jacket" in messages[-2]["content"]


@pytest.mark.parametrize("outcome", ["drift", "unknown", "funding"])
async def test_capability_drift_and_retry_never_upgrade_or_replay_a_turn(
    agent_world, monkeypatch, outcome,
):
    world = agent_world
    chat = Chat(outcome=outcome)
    monkeypatch.setattr(text_admission, "resolve_agent_text_model", chat.resolve)
    thread = await world.service.open_thread(AgentThreadCreate())
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="Read", request_key="original", resume_policy="auto_on_checkpoint",
    ), model=chat.model)
    different = replace(chat.model, resolution={
        **chat.model.resolution, "text_capabilities": {"tool_calling": True, "tool_results": True},
    })
    if outcome == "drift":
        chat.model = different
    result = await execute(world, accepted, model=chat.model)
    if outcome == "drift":
        assert result.stop_reason == "context_stale" and not chat.sent and not chat.checked
        return
    assert len(chat.sent) == 1 and chat.sent[0]["parallel_tool_calls"] is True
    if outcome == "unknown":
        assert result.transport_status == "unknown_submission"
        await execute(world, accepted, model=chat.model)
        assert len(chat.sent) == len(chat.checked) == 1
        return
    assert result.stop_reason == "insufficient_balance" and result.retry_candidate
    with pytest.raises(ConflictError) as error:
        await world.service.retry_failed(
            accepted.turn_id, expected_revision=result.version, request_key="drift",
            model=different,
        )
    assert error.value.details["code"] == "DIRECTOR_AGENT_RETRY_MODEL_CHANGED"
    retry, created = await world.service.retry_failed(
        accepted.turn_id, expected_revision=result.version, request_key="retry", model=chat.model,
    )
    assert created and retry.turn_id != accepted.turn_id
    chat.outcome = "success"
    assert (await execute(world, retry, model=chat.model)).status == "completed"
    assert len(chat.sent) == 2 and chat.sent[1]["parallel_tool_calls"] is True
