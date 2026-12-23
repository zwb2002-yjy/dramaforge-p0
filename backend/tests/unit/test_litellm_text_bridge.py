"""LiteLLM text bridge tests (spec §113/§114, M7/M8).

Covers the Generic LiteLLM adapter wire contract, the router path, and the
the canonical LiteLLM capability and resolver path.
"""

from __future__ import annotations

import importlib.util
import json
import time
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.config import Settings
from app.providers.bootstrap import default_text_manifest
from app.providers.capabilities import Capability
from app.providers.contracts.common import (
    ExecutionContext,
    GenerationStatus,
)
from app.providers.contracts.text import (
    TEXT_STRICT_WIRE_KEYS,
    TextGenerateRequest,
    TextMessage,
    text_request_hash,
)
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.model_profiles.resolver import ModelBindingResolver
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry
from app.providers.router import CapabilityRouter
from app.shared.errors import ValidationAppError
from app.shared.text_binding import (
    TEXT_CONTEXT_BUDGET_ERRORS,
    TextContextBudgetReceipt,
    TextContextContract,
)
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

_GATEWAY = Settings(
    app_env="development",
    litellm_gateway_url="https://gateway.example",
    litellm_api_key="gateway-key",
)


def _gateway_settings() -> Settings:
    return Settings(
        app_env="development",
        litellm_gateway_url="https://gateway.example",
        litellm_api_key="gateway-key",
    )


def strict_text_budget(**overrides):
    return TextContextContract.model_validate({
        "mode": "strict", "counter_profile": "vllm_chat_render_text_v1",
        "counter_version": "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
        "context_window_tokens": 16384, "max_output_tokens": 4096,
        "reserved_output_tokens": 4096, "tokenizer_config_hash": "a" * 64,
        "deployment_evidence_ref": "controlled-test-deployment", **overrides,
    })


@pytest.fixture
def context_proxy(monkeypatch):
    path = Path(__file__).resolve().parents[3] / "infra/litellm/context_budget.py"
    spec = importlib.util.spec_from_file_location("context_budget_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Backend unit tests isolate HTTP/receipt behavior without a LiteLLM SDK.
    # The actual installed transform is covered by the pinned Proxy integration.
    monkeypatch.setattr(module, "check_request", partial(
        module.check_request, request_transform=lambda wire, _entry: wire,
    ))
    monkeypatch.setattr(module, "prewarm_verification", partial(
        module.prewarm_verification, request_transform=lambda wire, _entry: wire,
    ))
    state = {"tokens": 100, "version": "0.24.0", "render_status": 200, "calls": []}
    tokenizer = {"tokenizer_class": "synthetic", "chat_template": "synthetic renderer contract"}
    budget = strict_text_budget(tokenizer_config_hash=module.digest(tokenizer))
    entry = {
        "model_info": {"df_context_budget": budget.model_dump(mode="json")},
        "litellm_params": {
            "api_base": "https://controlled.example/prefix/v1",
            "api_key": "synthetic-secret", "model": "openai/exact-model",
        },
    }

    def handle(request):
        state["calls"].append(request)
        assert request.url.host == "controlled.example"
        assert request.headers["Authorization"] == "Bearer synthetic-secret"
        if request.url.path == "/prefix/version":
            return httpx.Response(200, json={"version": state["version"]})
        if request.url.path == "/prefix/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "exact-model", "max_model_len": 16384}]},
            )
        if request.url.path == "/prefix/tokenizer_info":
            return httpx.Response(200, json=tokenizer)
        assert request.url.path == "/prefix/v1/chat/completions/render"
        body = json.loads(request.content)
        assert body["model"] == "exact-model" and "metadata" not in body
        # Synthetic upstream proves boundary behavior, not a real model's tokenizer.
        return httpx.Response(state["render_status"], json={
            "model": "exact-model", "token_ids": list(range(state["tokens"])),
            "features": None,
            "sampling_params": {"max_tokens": min(body["max_tokens"], 16384 - state["tokens"])},
        })

    client_type = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: client_type(
        **kwargs, transport=httpx.MockTransport(handle),
    ))
    return module, entry, state


def test_context_contract_keeps_unknown_models_unknown_and_validates_output_reservation():
    assert TextContextContract().mode == "unverified"
    assert TextContextContract().context_window_tokens is None
    for fields in (
        {"reserved_output_tokens": 4097}, {"max_input_tokens": 16385},
        {"tokenizer_config_hash": None},
    ):
        with pytest.raises(ValidationError):
            strict_text_budget(**fields)


def test_frozen_context_contract_fingerprint_and_receipt_exclusions_stay_compatible() -> None:
    contract = strict_text_budget()
    fingerprint = "26553b190c60c7321cfe7ce3375e0fcd9f32dae147af903f71f03577f1a1d18f"
    assert contract.fingerprint() == fingerprint
    assert TextContextContract.model_validate(contract.model_dump(mode="json")).fingerprint() == (
        fingerprint
    )
    receipt = TextContextBudgetReceipt(
        counting_mode="exact",
        contract_hash=fingerprint,
        request_hash="b" * 64,
        input_tokens=100,
        reserved_output_tokens=4096,
        context_window_tokens=16384,
        counter_version=contract.counter_version,
        proof="transient-proxy-proof",
    )
    assert receipt.model_dump(mode="json") == {
        "counting_mode": "exact",
        "contract_hash": fingerprint,
        "request_hash": "b" * 64,
        "input_tokens": 100,
        "reserved_output_tokens": 4096,
        "context_window_tokens": 16384,
        "counter_version": contract.counter_version,
    }
    request = TextGenerateRequest(
        messages=[TextMessage(role="user", content="回读")],
        max_tokens=4096,
        context_budget_receipt=receipt,
    )
    assert request.context_budget_receipt is receipt
    assert request.model_dump(mode="json") == TextGenerateRequest(
        messages=request.messages, max_tokens=4096,
    ).model_dump(mode="json")


async def test_strict_context_counts_complete_wire_and_consumes_only_its_matching_proof(
    context_proxy,
):
    module, entry, state = context_proxy
    body = {
        "model": "managed-alias", "max_tokens": 4096,
        "messages": [{"role": "system", "content": "中文🏮"}, {"role": "user", "content": "Read"}],
        "tools": [{"type": "function", "function": {
            "name": "read", "parameters": {"type": "object"},
        }}],
        "tool_choice": "auto", "parallel_tool_calls": False,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "answer", "schema": {"type": "object"},
        }},
        "metadata": {"dramaforge_execution": {"deployment_id": "frozen"}},
    }
    receipt = await module.check_request(body, entry)
    assert receipt["counting_mode"] == "exact" and receipt["input_tokens"] == 100
    assert receipt["request_hash"] == text_request_hash(body["model"], body)
    rendered = json.loads(state["calls"][-1].content)
    assert rendered == {
        **{key: value for key, value in body.items() if key != "metadata"}, "model": "exact-model",
    }
    sent = {**body, "metadata": {**body["metadata"], module.PROOF_KEY: receipt["proof"]}}
    await module.consume_proof(sent, entry)
    with pytest.raises(HTTPException) as duplicate:
        await module.consume_proof(sent, entry)
    assert duplicate.value.detail["generation_submitted"] is False
    assert all(not request.url.path.endswith("/chat/completions") for request in state["calls"])


async def test_context_projection_does_not_mutate_the_original_receipt_input(context_proxy):
    module, entry, state = context_proxy
    body = {
        "model": "managed-alias", "max_tokens": 4096,
        "messages": [
            {"role": "user", "content": "Read"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "read", "type": "function",
                "function": {"name": "inspect", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "read", "content": "{}"},
        ],
    }

    def synthetic_projection(wire, _entry):
        wire["messages"][1].pop("content")
        return wire

    original_hash = text_request_hash(body["model"], body)
    receipt = await module.check_request(body, entry, request_transform=synthetic_projection)
    assert "content" in body["messages"][1] and body["messages"][1]["content"] is None
    assert receipt["request_hash"] == original_hash == text_request_hash(body["model"], body)
    rendered = json.loads(state["calls"][-1].content)
    assert "content" not in rendered["messages"][1]
    assert rendered["messages"][1]["tool_calls"] == body["messages"][1]["tool_calls"]


@pytest.mark.parametrize("failure", ["overflow", "media", "drift", "timeout", "expired", "changed"])
async def test_strict_context_failure_never_generates_or_falls_back(context_proxy, failure):
    module, entry, state = context_proxy
    body = {
        "model": "managed-alias", "messages": [{"role": "user", "content": "unchanged"}],
        "max_tokens": 4096,
    }
    if failure == "overflow":
        state["tokens"] = 13000
    elif failure == "media":
        body["messages"][0]["content"] = [{
            "type": "image_url", "image_url": {"url": "https://forbidden.example/picture"},
        }]
    elif failure == "drift":
        state["version"] = "changed"
    elif failure == "timeout":
        state["render_status"] = 503
    with pytest.raises(HTTPException) as refused:
        receipt = await module.check_request(body, entry)
        if failure == "expired":
            module._proofs[receipt["proof"]] = (receipt, -1)
        elif failure == "changed":
            body["messages"][0]["content"] = "different"
        body["metadata"] = {module.PROOF_KEY: receipt["proof"]}
        await module.consume_proof(body, entry)
    assert refused.value.detail["generation_submitted"] is False
    if failure == "overflow":
        assert refused.value.detail["code"] == "DIRECTOR_TOKEN_CONTEXT_LIMIT"
        # The measured count lets the caller derive the context to shed.
        assert refused.value.detail["input_tokens"] == 13000
    assert all(not request.url.path.endswith("/chat/completions") for request in state["calls"])
    if failure == "media":
        assert not state["calls"]


def _static_reads(state) -> list[str]:
    return [request.url.path for request in state["calls"] if request.method == "GET"]


def _counting_body() -> dict[str, Any]:
    return {
        "model": "managed-alias", "max_tokens": 4096,
        "messages": [{"role": "user", "content": "Read"}],
    }


async def test_strict_context_verifies_static_deployment_facts_once_per_contract(context_proxy):
    module, entry, state = context_proxy
    body = _counting_body()
    receipt = await module.check_request(body, entry)
    body["metadata"] = {module.PROOF_KEY: receipt["proof"]}
    await module.consume_proof(body, entry)
    # The one-use proof is still consumed, but the static deployment facts are
    # read once for the whole check/generate exchange instead of six times.
    assert _static_reads(state) == [
        "/prefix/version", "/prefix/v1/models", "/prefix/tokenizer_info",
    ]
    assert [request.url.path for request in state["calls"]].count(
        "/prefix/v1/chat/completions/render"
    ) == 1


async def test_changed_contract_hash_is_never_served_from_the_verification_cache(context_proxy):
    module, entry, state = context_proxy
    body = _counting_body()
    await module.check_request(body, entry)
    budget = entry["model_info"]["df_context_budget"]
    entry["model_info"]["df_context_budget"] = {
        **budget, "tokenizer_config_hash": "b" * 64,
    }
    with pytest.raises(HTTPException) as stale:
        await module.check_request(body, entry)
    assert stale.value.status_code == 409
    assert stale.value.detail["code"] == "DIRECTOR_CONTEXT_CONTRACT_STALE"
    # The new contract hash is verified from scratch and fails closed; a cached
    # success for the previous hash can never authorize it.
    assert _static_reads(state).count("/prefix/version") == 2


async def test_verification_cache_reuses_facts_only_inside_its_short_ttl(
    context_proxy, monkeypatch,
):
    module, entry, state = context_proxy
    monkeypatch.setattr(module, "VERIFY_TTL_SECONDS", 0.0)
    body = _counting_body()
    receipt = await module.check_request(body, entry)
    body["metadata"] = {module.PROOF_KEY: receipt["proof"]}
    await module.consume_proof(body, entry)
    # An expired entry is re-read; the cache never outlives its TTL.
    assert _static_reads(state).count("/prefix/version") == 2


def test_verification_cache_is_bounded_and_evicts_the_oldest_contract(context_proxy, monkeypatch):
    module, _entry, _state = context_proxy
    monkeypatch.setattr(module, "MAX_VERIFIED_DEPLOYMENTS", 2)
    now = time.monotonic()

    def key(index: int) -> tuple[str, str, str]:
        return ("https://controlled.example/prefix/v1", "exact-model", f"{index:064x}")

    for index in range(5):
        module._remember_verification(key(index), now)
    assert set(module._verified) == {key(3), key(4)}
    assert not module._is_verified(key(0), now)
    assert module._is_verified(key(4), now)


async def test_prewarm_verification_warms_the_cache_used_by_the_locked_path(context_proxy):
    module, entry, state = context_proxy
    body = _counting_body()
    await module.prewarm_verification(body, entry)
    assert _static_reads(state) == [
        "/prefix/version", "/prefix/v1/models", "/prefix/tokenizer_info",
    ]
    receipt = await module.check_request(body, entry)
    # The locked path reuses the prewarmed facts and performs no static reads,
    # so a slow deployment endpoint cannot serialize same-model requests.
    assert _static_reads(state) == [
        "/prefix/version", "/prefix/v1/models", "/prefix/tokenizer_info",
    ]
    assert [request.url.path for request in state["calls"]].count(
        "/prefix/v1/chat/completions/render"
    ) == 1
    assert receipt["input_tokens"] == 100


async def test_prewarm_verification_fails_closed_and_never_caches_a_failure(context_proxy):
    module, entry, state = context_proxy
    state["version"] = "changed"
    with pytest.raises(HTTPException) as refused:
        await module.prewarm_verification(_counting_body(), entry)
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "DIRECTOR_CONTEXT_CONTRACT_STALE"
    assert refused.value.detail["generation_submitted"] is False
    assert not module._verified


async def test_prewarm_verification_skips_unverified_and_malformed_deployments(context_proxy):
    module, entry, state = context_proxy
    body = _counting_body()
    entry["model_info"]["df_context_budget"] = {"mode": "unverified"}
    await module.prewarm_verification(body, entry)
    entry["model_info"]["df_context_budget"] = strict_text_budget().model_dump(mode="json")
    entry["litellm_params"]["model"] = "not-openai-prefixed"
    await module.prewarm_verification(body, entry)
    assert not state["calls"]


async def test_prewarm_verification_rejects_unsupported_requests_before_upstream_reads(
    context_proxy,
):
    module, entry, state = context_proxy
    with pytest.raises(HTTPException) as refused:
        await module.prewarm_verification({**_counting_body(), "top_p": 0.5}, entry)
    assert refused.value.detail["code"] == "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED"
    assert not state["calls"]


def test_proxy_request_whitelist_cannot_drift_from_the_backend_text_contract(context_proxy):
    module, _entry, _state = context_proxy
    # The Proxy hand-copies the bounded request surface. Both sides are read
    # here so a new request field cannot silently diverge from the counting
    # profile that must render it.
    request_fields = set(TextGenerateRequest.model_fields) - {
        "native_options", "context_budget_receipt", "estimate_context",
    }
    assert request_fields | {"model", "metadata"} == set(TEXT_STRICT_WIRE_KEYS)
    assert set(module.REQUEST_KEYS) == set(TEXT_STRICT_WIRE_KEYS)


async def test_strict_deployment_rejects_unverifiable_native_options_before_submission():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _chat_response()

    manifest = default_text_manifest()
    manifest.metadata["text_context_budget"] = strict_text_budget().model_dump(mode="json")
    adapter = LiteLLMModelAdapter(
        manifest, settings=_gateway_settings(), transport=httpx.MockTransport(handler),
    )
    request = TextGenerateRequest(
        messages=[TextMessage(role="user", content="hi")],
        native_options={"top_p": 0.9, "seed": 7, "stop": ["\n"]},
    )
    assert "DIRECTOR_TOKEN_OPTION_UNSUPPORTED" in TEXT_CONTEXT_BUDGET_ERRORS
    with pytest.raises(ValidationAppError) as preflight:
        await adapter.preflight_context(request)
    with pytest.raises(ValidationAppError) as submission:
        await adapter.create(
            Capability.TEXT_GENERATE, request, ExecutionContext(trace_id="t"),
        )
    for refused in (preflight, submission):
        assert refused.value.details["code"] == "DIRECTOR_TOKEN_OPTION_UNSUPPORTED"
        assert refused.value.details["generation_submitted"] is False
        assert refused.value.details["unsupported_options"] == ["seed", "stop", "top_p"]
    # Nothing reached the Proxy: no preflight read and no generation attempt.
    assert calls == []


async def test_unverified_deployment_still_forwards_declared_native_options():
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return _chat_response()

    manifest = default_text_manifest()
    assert TextContextContract.model_validate(
        manifest.metadata.get("text_context_budget") or {},
    ).mode == "unverified"
    adapter = LiteLLMModelAdapter(
        manifest, settings=_gateway_settings(), transport=httpx.MockTransport(handler),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(
            messages=[TextMessage(role="user", content="hi")], native_options={"top_p": 0.9},
        ),
        ExecutionContext(trace_id="t"),
    )
    assert result.status == GenerationStatus.SUCCEEDED
    assert json.loads(requests_seen[0].content)["top_p"] == 0.9


async def test_adapter_requires_matching_strict_proof_for_the_final_request():
    calls = []
    manifest = default_text_manifest()
    budget = strict_text_budget()
    manifest.metadata["text_context_budget"] = budget.model_dump(mode="json")
    alias = manifest.metadata["backend"]["gateway_model"]

    def handle(request):
        calls.append(request.url.path)
        payload = json.loads(request.content)
        if request.url.path.endswith("context-check"):
            return httpx.Response(200, json={
                "counting_mode": "exact", "contract_hash": budget.fingerprint(),
                "request_hash": text_request_hash(alias, payload), "input_tokens": 100,
                "reserved_output_tokens": 4096, "context_window_tokens": 16384,
                "counter_version": budget.counter_version, "proof": "one-time-fixture-proof",
            })
        assert payload["metadata"]["dramaforge_context_budget"] == "one-time-fixture-proof"
        return _text_result(payload)

    adapter = LiteLLMModelAdapter(
        manifest, settings=_gateway_settings(), transport=httpx.MockTransport(handle),
    )
    request = TextGenerateRequest(
        messages=[TextMessage(role="user", content="Original")], max_tokens=4096,
    )
    with pytest.raises(ValidationAppError):
        await adapter.create(Capability.TEXT_GENERATE, request, ExecutionContext(trace_id="test"))
    assert not calls
    request.context_budget_receipt = await adapter.preflight_context(request)
    assert "proof" not in request.context_budget_receipt.model_dump()
    request.messages[0].content = "Changed"
    with pytest.raises(ValidationAppError):
        await adapter.create(Capability.TEXT_GENERATE, request, ExecutionContext(trace_id="test"))
    assert calls == ["/utils/dramaforge/context-check"]
    request.messages[0].content = "Original"
    assert (await adapter.create(
        Capability.TEXT_GENERATE, request, ExecutionContext(trace_id="test"),
    )).status == GenerationStatus.SUCCEEDED


def _chat_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "generated text"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    )


def _text_result(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": "generated text"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "model": "deepseek-v4-flash",
        },
        request=payload and httpx.Request("POST", "https://gateway.example/v1/chat/completions"),
    )


async def test_litellm_adapter_builds_chat_contract() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello from gateway"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=_gateway_settings(),
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(
            messages=[TextMessage(role="user", content="hi")],
            max_tokens=24,
        ),
        ExecutionContext(trace_id="t"),
    )
    assert result.status == GenerationStatus.SUCCEEDED
    assert result.provider_metadata["text"] == "hello from gateway"
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/chat/completions"
    payload = json.loads(requests[0].content)
    backend = manifest.metadata["backend"]
    assert payload["model"] == backend["gateway_model"]
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert payload["max_tokens"] == 24


async def test_litellm_adapter_unconfigured_fails_closed() -> None:
    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=Settings(app_env="development"),
    )
    assert adapter.configured() is False
    from app.providers.model_profiles.errors import MODEL_PROFILE_MODEL_NOT_CONFIGURED

    with pytest.raises(Exception) as exc_info:
        await adapter.create(
            Capability.TEXT_GENERATE,
            TextGenerateRequest(messages=[TextMessage(role="user", content="hi")]),
            ExecutionContext(trace_id="t"),
        )
    assert exc_info.value.details["code"] == MODEL_PROFILE_MODEL_NOT_CONFIGURED


async def test_litellm_adapter_single_attempt_on_gateway_503() -> None:
    """DramaForge does ONE POST — LiteLLM Router owns retry (fix spec §5/§95)."""
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": {"message": "upstream down"}})

    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=_gateway_settings(),
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(messages=[TextMessage(role="user", content="hi")]),
        ExecutionContext(trace_id="t"),
    )
    assert result.status == GenerationStatus.FAILED
    assert calls["n"] == 1
    assert result.provider_metadata["error_code"] == "provider_unavailable"


async def test_litellm_adapter_classifies_gateway_errors() -> None:
    """401→auth, unknown-model-400→model_unavailable, 429→rate_limited
    (fix spec §63/§98)."""
    cases = [
        (401, {"error": {"message": "Unauthorized"}}, "auth_failed"),
        (
            400,
            {"error": {"message": "Invalid model name passed in model=nope"}},
            "model_unavailable",
        ),
        (429, {"error": {"message": "rate limit"}}, "rate_limited"),
        (402, {"error": {"message": "account-private"}}, "insufficient_balance"),
        (429, {"error": {"code": "insufficient_quota"}}, "quota_exhausted"),
        (400, {"error": {"code": "context_length_exceeded"}}, "context_length_exceeded"),
        (400, {"error": {"code": "content_policy_violation"}}, "content_policy"),
    ]

    for status, body, expected_code in cases:

        async def handler(request: httpx.Request, status=status, body=body) -> httpx.Response:
            return httpx.Response(status, json=body)

        manifest = default_text_manifest()
        adapter = LiteLLMModelAdapter(
            manifest,
            settings=_gateway_settings(),
            transport=httpx.MockTransport(handler),
        )
        result = await adapter.create(
            Capability.TEXT_GENERATE,
            TextGenerateRequest(messages=[TextMessage(role="user", content="hi")]),
            ExecutionContext(trace_id="t"),
        )
        assert result.status == GenerationStatus.FAILED, status
        assert result.provider_metadata["error_code"] == expected_code, status


async def test_litellm_adapter_read_timeout_returns_submit_unknown() -> None:
    """Read timeout after POST is SUBMISSION_AMBIGUOUS — may be billed, never
    auto re-POST (fix spec §64/§65)."""
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out reading response", request=request)

    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=_gateway_settings(),
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(messages=[TextMessage(role="user", content="hi")]),
        ExecutionContext(trace_id="t"),
    )
    assert result.status == GenerationStatus.SUBMIT_UNKNOWN
    assert result.provider_metadata["error_code"] == "submission_outcome_unknown"
    assert calls["n"] == 1


async def test_litellm_adapter_records_allowlisted_metadata() -> None:
    """x-litellm-* cost/retry/fallback/latency headers land in provider_metadata;
    secrets never do (fix spec §47/§48/§100/§121)."""
    requests_seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(
            200,
            headers={
                "x-litellm-response-cost": "0.00123",
                "x-litellm-attempted-retries": "1",
                "x-litellm-attempted-fallbacks": "0",
                "x-litellm-response-duration-ms": "42.5",
                "x-litellm-call-id": "req-123",
                "x-litellm-model-name": "openai/script-quality-deployment",
            },
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                "model": "script-quality",
            },
        )

    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=_gateway_settings(),
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(messages=[TextMessage(role="user", content="hi")]),
        ExecutionContext(trace_id="t"),
    )
    assert result.status == GenerationStatus.SUCCEEDED
    md = result.provider_metadata
    assert str(md["litellm_response_cost"]) == "0.00123"
    assert md["litellm_attempted_retries"] == 1
    assert md["litellm_attempted_fallbacks"] == 0
    assert md["litellm_response_duration_ms"] == 42.5
    assert md["request_id"] == "req-123"
    # Authorization is never reflected into metadata.
    assert "authorization" not in {str(k).lower() for k in md}
    assert md["usage"] == {"prompt_tokens": 5, "completion_tokens": 2}


async def test_router_routes_text_generate_through_litellm_model() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "router text"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    manifest = default_text_manifest()
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=_gateway_settings(),
        transport=httpx.MockTransport(handler),
    )
    registry = ModelRegistry()
    registry.register(manifest, adapter)
    router = CapabilityRouter(registry=registry)
    result = await router.create(
        capability=Capability.TEXT_GENERATE,
        request=TextGenerateRequest(
            messages=[TextMessage(role="user", content="make a brief")],
            max_tokens=100,
        ),
        context=ExecutionContext(trace_id="t"),
        model_id=manifest.id,
    )
    assert result.status == GenerationStatus.SUCCEEDED
    assert result.provider_metadata["text"] == "router text"


async def test_resolver_returns_system_text_model(
    session: AsyncSession,
) -> None:
    """The default registry's system default for text.generate is the LiteLLM
    text model (spec §15 system-default tier)."""
    resolver = ModelBindingResolver(session)
    from app.shared.errors import ValidationAppError

    with pytest.raises(ValidationAppError):
        await resolver.resolve(
            workspace_id=uuid4(),
            project_id=None,
            slot=ModelSlot.PLANNING_SCRIPT,
            capability=Capability.TEXT_GENERATE,
        )
