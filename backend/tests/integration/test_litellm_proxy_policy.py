"""Real locked Proxy + DB + kernel ACL + counted synthetic HTTP upstream."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

MASTER = "sk-quality-policy-master-key"


@pytest.fixture(scope="module")
def proxy() -> httpx.Client:
    url = os.environ.get("LITELLM_POLICY_URL", "")
    if not url:
        if os.environ.get("LITELLM_INTEGRATION_REQUIRED") == "1":
            pytest.fail("LITELLM_POLICY_URL is required for the Proxy security gate")
        pytest.skip("dedicated Proxy security environment not configured")
    with httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {MASTER}"}, timeout=20, trust_env=False
    ) as client:
        yield client


async def test_configured_embedding_uses_one_pinned_local_deployment(proxy):
    from app.assets.retrieval_embedding import configured_embedding
    from app.config import Settings

    model = "quality-local-embedding"
    revision = "0f044438-7aa4-4269-85f6-d1b7d49264ef"
    key = f"sk-quality-embedding-{uuid.uuid4().hex}"
    created = proxy.post("/model/new", json={
        "model_name": model,
        "model_info": {"mode": "embedding", "id": revision},
        "litellm_params": {
            "model": "openai/fixture-embedding",
            "api_base": "http://litellm-mock-quality:9000/embedding/v1",
            "api_key": "synthetic-key",
        },
    })
    assert created.status_code == 200, created.text
    issued = proxy.post("/key/generate", json={
        "key": key, "models": [model],
        "allowed_routes": ["/utils/dramaforge/embedding", "/v1/embeddings"],
    })
    assert issued.status_code == 200, issued.text
    runtime = configured_embedding(Settings(
        litellm_gateway_url=str(proxy.base_url), litellm_api_key=key,
        litellm_embedding_model=model, litellm_embedding_revision=revision,
        litellm_embedding_dimensions=3,
    ))
    assert runtime is not None and runtime.local_only
    assert await runtime.embed(["古桥碑记"]) == [[1.0, 4.0, 0.0]]
    rejected = proxy.post(
        "/v1/embeddings", headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "input": ["未核验请求"], "encoding_format": "float"},
    )
    assert rejected.status_code == 409


def deployment(
    proxy: httpx.Client,
    scenario: str = "success",
    *,
    base: str | None = None,
    alias: str | None = None,
) -> tuple[str, str]:
    identifier = str(uuid.uuid4())
    name = alias or f"quality-{scenario}-{identifier}"
    response = proxy.post(
        "/model/new",
        json={
            "model_name": name,
            "litellm_params": {
                "model": f"openai/{identifier}",
                "api_key": "synthetic-key",
                "api_base": base or f"http://litellm-mock-quality:9000/{scenario}/v1",
                "timeout": 0.4,
                "max_retries": 2,
                "num_retries": 2,
            },
            "model_info": {"id": identifier},
        },
    )
    assert response.status_code == 200, response.text
    return name, identifier


def event_count(identifier: str) -> int:
    mock_url = os.environ["LITELLM_MOCK_URL"]
    response = httpx.get(f"{mock_url}/events", trust_env=False)
    response.raise_for_status()
    return sum(row["model"] == identifier for row in response.json())


def _managed_payload(contract_profile: object, *, scenario: str = "tools") -> tuple[dict, dict]:
    identifier, workspace, connection = (str(uuid.uuid4()) for _ in range(3))
    params = {
        # Keep the upstream model distinct from the Proxy deployment UUID so
        # assertions cannot accidentally conflate routing and model identity.
        "model": f"openai/upstream-tools-{uuid.uuid4().hex}",
        "api_base": f"http://litellm-mock-quality:9000/{scenario}/v1",
        "api_key": "synthetic-upstream-tools-secret",
        "max_retries": 0,
    }
    config_hash = hashlib.sha256(json.dumps(
        {"model": params["model"], "api_base": params["api_base"]},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    frozen = {
        "deployment_id": identifier, "workspace_id": workspace,
        "connection_id": connection, "config_hash": config_hash, "key_revision": 1,
    }
    body = {
        "model_name": "df-" + uuid.UUID(identifier).hex,
        "litellm_params": params,
        "model_info": {
            "id": identifier, "df_managed": True,
            "df_workspace_id": workspace, "df_connection_id": connection,
            "df_config_hash": config_hash, "df_key_revision": 1,
            "df_request_id": str(uuid.uuid4()), "df_contract_profile": contract_profile,
        },
    }
    return body, frozen


@pytest.mark.parametrize(
    ("served_model", "stream"), [(None, False), (None, True), ("o1", False), ("gpt-5", False)],
)
def test_context_render_proof_is_same_wire_and_never_replayed_by_real_proxy(
    proxy, served_model, stream,
):
    from app.shared.text_binding import TextContextContract
    from tests.fixtures.mock_llm_server import CONTEXT_TOKENIZER, json_hash

    body, frozen = _managed_payload("chat_tools_v1")
    if served_model is not None:
        body["litellm_params"]["model"] = "openai/" + served_model
    upstream = body["litellm_params"]["model"].removeprefix("openai/")
    body["litellm_params"]["api_base"] = f"http://litellm-mock-quality:9000/context-budget/{upstream}/v1"
    config_hash = hashlib.sha256(json.dumps({
        "model": body["litellm_params"]["model"], "api_base": body["litellm_params"]["api_base"],
    }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    budget = TextContextContract(
        mode="strict", counter_profile="vllm_chat_render_text_v1",
        counter_version="vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
        context_window_tokens=16384, max_output_tokens=4096, reserved_output_tokens=4096,
        tokenizer_config_hash=json_hash(CONTEXT_TOKENIZER),
        deployment_evidence_ref="isolated-quality-deployment",
    )
    body["model_info"].update({
        "df_config_hash": config_hash, "df_context_budget": budget.model_dump(mode="json"),
    })
    frozen.update({"config_hash": config_hash, "context_budget_hash": budget.fingerprint()})
    created = proxy.post("/model/new", json=body)
    assert created.status_code == 200, created.text
    data_key = "sk-context-data-" + uuid.uuid4().hex
    chat_only_key = "sk-context-chat-only-" + uuid.uuid4().hex
    other_model_key = "sk-context-other-model-" + uuid.uuid4().hex
    other_body, _ = _managed_payload("chat_tools_v1")
    other_created = proxy.post("/model/new", json=other_body)
    assert other_created.status_code == 200, other_created.text
    for key, routes, allowed_model in (
        (data_key, ["/utils/dramaforge/context-check", "/v1/chat/completions"], body["model_name"]),
        (chat_only_key, ["/v1/chat/completions"], body["model_name"]),
        (other_model_key, ["/utils/dramaforge/context-check"], other_body["model_name"]),
    ):
        issued = proxy.post("/key/generate", json={
            "key": key, "models": [allowed_model], "allowed_routes": routes,
        })
        assert issued.status_code == 200, issued.text
    headers = {"Authorization": "Bearer " + data_key}
    wire = {
        "model": body["model_name"], "max_tokens": 4096,
        "messages": [
            {"role": "system", "content": "中文🏮"},
            {"role": "user", "content": "Inspect then return JSON"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "exact-read", "type": "function",
                "function": {"name": "inspect", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "exact-read", "content": "{}"},
            {"role": "user", "content": "Return the inspected result as JSON"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "inspect", "parameters": {"type": "object", "properties": {}},
        }}],
        "tool_choice": "auto", "parallel_tool_calls": False,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "answer", "strict": True,
            "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        }},
        "metadata": {"dramaforge_execution": frozen},
    }
    assert proxy.post(
        "/utils/dramaforge/context-check", json=wire, headers={"Authorization": ""},
    ).status_code in {401, 403}
    assert proxy.post(
        "/utils/dramaforge/context-check", json=wire,
        headers={"Authorization": "Bearer " + chat_only_key},
    ).status_code == 403
    assert proxy.post(
        "/utils/dramaforge/context-check", json=wire,
        headers={"Authorization": "Bearer " + other_model_key},
    ).status_code == 403
    wrong_identity = {**wire, "metadata": {"dramaforge_execution": {
        **frozen, "connection_id": str(uuid.uuid4()),
    }}}
    assert proxy.post(
        "/utils/dramaforge/context-check", json=wrong_identity, headers=headers,
    ).status_code == 409
    assert event_count(upstream) == 0
    assert proxy.post("/v1/chat/completions", json=wire, headers=headers).status_code == 409
    counted = proxy.post("/utils/dramaforge/context-check", json=wire, headers=headers)
    if served_model is not None:
        assert counted.status_code == 422, counted.text
        assert counted.json()["detail"]["code"] == "DIRECTOR_TOKEN_COUNTER_UNVERIFIED"
        assert event_count(upstream) == 0
        return
    assert counted.status_code == 200, counted.text
    receipt = counted.json()
    assert receipt["counting_mode"] == "exact" and receipt["input_tokens"] == 100
    wire["metadata"]["dramaforge_context_budget"] = receipt["proof"]
    if stream:
        wire.update(stream=True, stream_options={"include_usage": True})
    result = proxy.post("/v1/chat/completions", json=wire, headers=headers)
    assert result.status_code == 200, result.text
    if stream:
        assert result.headers["content-type"].startswith("text/event-stream")
        assert "data: [DONE]" in result.text
    assert proxy.post("/v1/chat/completions", json=wire, headers=headers).status_code == 409
    events = httpx.get(os.environ["LITELLM_MOCK_URL"] + "/events", trust_env=False).json()
    calls = [event for event in events if event["model"] == upstream]
    assert [event["kind"] for event in calls] == ["context_render", "generation"]
    assert calls[0]["input_hash"] == calls[1]["input_hash"], {
        "render": calls[0]["input_summary"], "generation": calls[1]["input_summary"],
    }
    for call in calls:
        assert call["input_summary"]["message_shapes"][2]["keys"] == ["role", "tool_calls"]


def _strict_managed_payload(
    budget: dict, budget_hash: str, *, upstream: str, base: str,
) -> tuple[dict, dict]:
    identifier, workspace, connection = (str(uuid.uuid4()) for _ in range(3))
    params = {
        "model": f"openai/{upstream}",
        "api_base": base,
        "api_key": "synthetic-upstream-context-secret",
        "max_retries": 0,
    }
    config_hash = hashlib.sha256(json.dumps(
        {"model": params["model"], "api_base": params["api_base"]},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    frozen = {
        "deployment_id": identifier, "workspace_id": workspace,
        "connection_id": connection, "config_hash": config_hash, "key_revision": 1,
        "context_budget_hash": budget_hash,
    }
    body = {
        "model_name": "df-" + uuid.UUID(identifier).hex,
        "litellm_params": params,
        "model_info": {
            "id": identifier, "df_managed": True,
            "df_workspace_id": workspace, "df_connection_id": connection,
            "df_config_hash": config_hash, "df_key_revision": 1,
            "df_request_id": str(uuid.uuid4()), "df_contract_profile": "chat_tools_v1",
            "df_context_budget": budget,
        },
    }
    return body, frozen


def test_context_verification_cache_never_authorizes_a_different_frozen_contract(
    proxy: httpx.Client,
) -> None:
    """The static deployment read is cached per contract, never per base URL."""
    from app.shared.text_binding import TextContextContract
    from tests.fixtures.mock_llm_server import CONTEXT_TOKENIZER, json_hash

    upstream = "contract-" + uuid.uuid4().hex
    base = f"http://litellm-mock-quality:9000/context-budget/{upstream}/v1"
    verified = TextContextContract(
        mode="strict", counter_profile="vllm_chat_render_text_v1",
        counter_version="vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
        context_window_tokens=16384, max_output_tokens=4096, reserved_output_tokens=4096,
        tokenizer_config_hash=json_hash(CONTEXT_TOKENIZER),
        deployment_evidence_ref="isolated-quality-deployment",
    )
    # Same physical deployment and base URL, different frozen tokenizer hash.
    rejected = verified.model_copy(update={"tokenizer_config_hash": "b" * 64})
    accepted_body, accepted_frozen = _strict_managed_payload(
        verified.model_dump(mode="json"), verified.fingerprint(),
        upstream=upstream, base=base,
    )
    rejected_body, rejected_frozen = _strict_managed_payload(
        rejected.model_dump(mode="json"), rejected.fingerprint(),
        upstream=upstream, base=base,
    )
    assert proxy.post("/model/new", json=accepted_body).status_code == 200
    assert proxy.post("/model/new", json=rejected_body).status_code == 200
    wire = {
        "model": accepted_body["model_name"], "max_tokens": 4096,
        "messages": [{"role": "user", "content": "synthetic"}],
        "metadata": {"dramaforge_execution": accepted_frozen},
    }
    accepted = proxy.post("/utils/dramaforge/context-check", json=wire)
    assert accepted.status_code == 200, accepted.text
    assert event_count(upstream) == 1
    rejected_wire = {
        **wire, "model": rejected_body["model_name"],
        "metadata": {"dramaforge_execution": rejected_frozen},
    }
    wrong_identity = proxy.post("/utils/dramaforge/context-check", json={
        **rejected_wire, "metadata": {"dramaforge_execution": accepted_frozen},
    })
    assert wrong_identity.status_code == 409, wrong_identity.text
    assert wrong_identity.json()["detail"] == "Frozen deployment reference no longer matches"
    issued = proxy.post("/key/generate", json={
        "models": [accepted_body["model_name"]],
        "allowed_routes": ["/utils/dramaforge/context-check"],
    })
    assert issued.status_code == 200, issued.text
    forbidden = proxy.post(
        "/utils/dramaforge/context-check", json=rejected_wire,
        headers={"Authorization": f'Bearer {issued.json()["key"]}'},
    )
    assert forbidden.status_code == 403, forbidden.text
    stale = proxy.post("/utils/dramaforge/context-check", json=rejected_wire)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "DIRECTOR_CONTEXT_CONTRACT_STALE"
    # The second contract was re-verified and refused before any render call.
    assert event_count(upstream) == 1


def test_strict_proxy_rejects_request_fields_outside_the_counted_contract(
    proxy: httpx.Client,
) -> None:
    from app.providers.contracts.text import TEXT_STRICT_WIRE_KEYS
    from app.shared.text_binding import TextContextContract
    from tests.fixtures.mock_llm_server import CONTEXT_TOKENIZER, json_hash

    upstream = "whitelist-" + uuid.uuid4().hex
    budget = TextContextContract(
        mode="strict", counter_profile="vllm_chat_render_text_v1",
        counter_version="vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
        context_window_tokens=16384, max_output_tokens=4096, reserved_output_tokens=4096,
        tokenizer_config_hash=json_hash(CONTEXT_TOKENIZER),
        deployment_evidence_ref="isolated-quality-deployment",
    )
    body, frozen = _strict_managed_payload(
        budget.model_dump(mode="json"), budget.fingerprint(),
        upstream=upstream, base=f"http://litellm-mock-quality:9000/context-budget/{upstream}/v1",
    )
    assert proxy.post("/model/new", json=body).status_code == 200
    wire = {
        "model": body["model_name"], "max_tokens": 4096,
        "messages": [{"role": "user", "content": "synthetic"}],
        "metadata": {"dramaforge_execution": frozen},
    }
    assert set(wire) <= TEXT_STRICT_WIRE_KEYS
    # A native option the exact renderer cannot account for never reaches it.
    refused = proxy.post("/utils/dramaforge/context-check", json={**wire, "top_p": 0.5})
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED"
    assert event_count(upstream) == 0


async def test_strict_adapter_rejects_unverifiable_native_options_without_proxy_call(
    proxy: httpx.Client,
) -> None:
    from app.config import Settings
    from app.providers.contracts.text import TextGenerateRequest, TextMessage
    from app.providers.litellm_adapter import LiteLLMModelAdapter
    from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
    from app.shared.errors import ValidationAppError
    from app.shared.text_binding import TextContextContract
    from tests.fixtures.mock_llm_server import CONTEXT_TOKENIZER, json_hash

    upstream = "options-" + uuid.uuid4().hex
    budget = TextContextContract(
        mode="strict", counter_profile="vllm_chat_render_text_v1",
        counter_version="vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389",
        context_window_tokens=16384, max_output_tokens=4096, reserved_output_tokens=4096,
        tokenizer_config_hash=json_hash(CONTEXT_TOKENIZER),
        deployment_evidence_ref="isolated-quality-deployment",
    )
    body, frozen = _strict_managed_payload(
        budget.model_dump(mode="json"), budget.fingerprint(),
        upstream=upstream, base=f"http://litellm-mock-quality:9000/context-budget/{upstream}/v1",
    )
    assert proxy.post("/model/new", json=body).status_code == 200
    key = proxy.post("/key/generate", json={
        "models": [body["model_name"]],
        "allowed_routes": ["/utils/dramaforge/context-check"],
    })
    assert key.status_code == 200, key.text
    manifest = litellm_logical_manifest(body["model_name"])
    manifest.metadata.update({
        "gateway_reference": frozen, "contract_profile": "chat_tools_v1",
        "text_context_budget": budget.model_dump(mode="json"),
    })
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=Settings(
            _env_file=None, litellm_gateway_url=str(proxy.base_url),
            litellm_api_key=key.json()["key"],
        ),
    )
    request = TextGenerateRequest(
        messages=[TextMessage(role="user", content="synthetic")], max_tokens=4096,
        native_options={"top_p": 0.5},
    )
    with pytest.raises(ValidationAppError) as refused:
        await adapter.preflight_context(request)
    assert refused.value.details["code"] == "DIRECTOR_TOKEN_OPTION_UNSUPPORTED"
    assert refused.value.details["unsupported_options"] == ["top_p"]
    assert event_count(upstream) == 0
    # The same strict deployment still counts exactly once the option is gone.
    allowed = await adapter.preflight_context(
        request.model_copy(update={"native_options": {}}),
    )
    assert allowed.counting_mode == "exact" and allowed.proof
    assert event_count(upstream) == 1


@pytest.mark.parametrize("contract_profile", ["chat_tools_v2", "", None, ["chat_tools_v1"]])
def test_managed_create_rejects_unknown_protocol_contracts_without_upstream(
    proxy: httpx.Client, contract_profile: object,
) -> None:
    body, _frozen = _managed_payload(contract_profile)
    response = proxy.post("/model/new", json=body)
    assert response.status_code == 400, response.text
    assert event_count(body["litellm_params"]["model"].removeprefix("openai/")) == 0


async def test_managed_tools_round_trip_preserves_protocol_through_real_proxy(
    proxy: httpx.Client,
) -> None:
    from app.config import Settings
    from app.providers.capabilities import Capability
    from app.providers.contracts.common import ExecutionContext, GenerationStatus
    from app.providers.contracts.text import TextGenerateRequest, TextMessage
    from app.providers.litellm_adapter import LiteLLMModelAdapter
    from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest

    body, frozen = _managed_payload("chat_tools_v1")
    created = proxy.post("/model/new", json=body)
    assert created.status_code == 200, created.text
    alias, identifier = body["model_name"], frozen["deployment_id"]
    deployment_model = body["litellm_params"]["model"]
    upstream_model = deployment_model.removeprefix("openai/")
    key = proxy.post("/key/generate", json={"models": [alias], "key_type": "llm_api"})
    assert key.status_code == 200
    data_key = key.json()["key"]
    manifest = litellm_logical_manifest(alias)
    manifest.metadata.update({"gateway_reference": frozen, "contract_profile": "chat_tools_v1"})
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=Settings(
            _env_file=None, litellm_gateway_url=str(proxy.base_url), litellm_api_key=data_key,
        ),
    )
    arguments = {
        "shot_id": "shot-fixture-1", "language": "中文", "options": {"detail": "summary"},
    }
    parameters = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "shot_id": {"type": "string"}, "language": {"type": "string"},
            "options": {
                "type": "object", "properties": {"detail": {"type": "string"}},
                "required": ["detail"], "additionalProperties": False,
            },
        },
        "required": ["shot_id", "language", "options"],
    }
    tools = [{"type": "function", "function": {
        "name": "inspect_shot", "description": "Inspect the synthetic shot.",
        "parameters": parameters,
    }}]
    messages = [
        TextMessage(role="system", content="synthetic-system-content-canary"),
        TextMessage(role="user", content="synthetic-user-content-canary"),
    ]
    context = ExecutionContext(
        trace_id="managed-tools", workspace_id=frozen["workspace_id"],
    )
    first = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(
            messages=messages, tools=tools, tool_choice="auto", parallel_tool_calls=False,
        ),
        context,
    )
    assert first.status == GenerationStatus.SUCCEEDED, first.provider_metadata
    assert first.provider_metadata["text"] == ""
    assert first.provider_metadata["stop_reason"] == "tool_calls"
    assert first.provider_metadata["usage"] == {
        "prompt_tokens": 13, "completion_tokens": 3, "total_tokens": 16,
    }
    assert first.provider_metadata["tool_calls"] == [{
        "call_id": "call-" + upstream_model, "name": "inspect_shot", "arguments": arguments,
    }]
    call = first.provider_metadata["tool_calls"][0]
    tool_result = json.dumps({"ok": True, "data": {"version": 3, "title": "古桥"}})
    messages.extend([
        TextMessage.model_validate({
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": call["call_id"], "type": "function",
                "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])},
            }],
        }),
        TextMessage(role="tool", tool_call_id=call["call_id"], content=tool_result),
    ])
    second = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(
            messages=messages, tools=tools, tool_choice="auto", parallel_tool_calls=False,
        ),
        context,
    )
    assert second.status == GenerationStatus.SUCCEEDED, second.provider_metadata
    assert second.provider_metadata["text"] == "synthetic tools completed"
    assert second.provider_metadata["tool_calls"] == []
    assert second.provider_metadata["stop_reason"] == "stop"
    assert second.provider_metadata["usage"] == {
        "prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24,
    }
    response = httpx.get(f"{os.environ['LITELLM_MOCK_URL']}/events", trust_env=False)
    response.raise_for_status()
    events = [event for event in response.json() if event["model"] == upstream_model]
    assert len(events) == 2, "one upstream POST per model turn; no hidden retries"
    assert all(event["path"] == "/tools/v1/chat/completions" for event in events)
    assert all(event["port"] == 9000 for event in events)

    def fingerprint(value):
        return hashlib.sha256(json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()

    for event in events:
        protocol = event["protocol"]
        assert protocol["tools"] == [{
            "type": "function", "name": "inspect_shot",
            "parameters_hash": fingerprint(parameters),
        }]
        assert protocol["tool_choice"] == "auto"
        assert protocol["parallel_tool_calls"] is False
        assert protocol["messages"][:2] == [{
            "role": message.role, "content_hash": fingerprint(message.content),
        } for message in messages[:2]]
    received = events[1]["protocol"]["messages"]
    assert [message["role"] for message in received] == ["system", "user", "assistant", "tool"]
    assert received[2]["tool_calls"] == [{
        "id": call["call_id"], "type": "function", "name": "inspect_shot",
        "arguments_hash": fingerprint(arguments),
    }]
    assert received[3] == {
        "role": "tool", "tool_call_id": call["call_id"], "content_hash": fingerprint(tool_result),
    }
    # The pinned Proxy's _override_openai_response_model deliberately returns
    # the requested alias in response.model. Its identity headers retain the
    # deployment UUID and underlying deployment model; upstream events above
    # independently prove the model actually received by the synthetic server.
    assert len({alias, identifier, upstream_model}) == 3
    for completion in (first, second):
        assert completion.provider_metadata["model"] == alias
        assert completion.provider_metadata["litellm_model_id"] == identifier
        assert completion.provider_metadata["litellm_model_name"] == deployment_model
    inspected = proxy.get("/model/info", params={"litellm_model_id": identifier})
    assert inspected.status_code == 200
    saved = next(row for row in inspected.json()["data"] if row["model_info"]["id"] == identifier)
    assert saved["model_name"] == alias
    assert saved["litellm_params"]["model"] == deployment_model
    assert saved["model_info"]["df_contract_profile"] == "chat_tools_v1"
    assert saved["model_info"]["df_connection_id"] == frozen["connection_id"]
    assert saved["model_info"]["df_workspace_id"] == frozen["workspace_id"]
    safe_evidence = json.dumps(events)
    for forbidden in (
        data_key, MASTER, "synthetic-upstream-tools-secret", "synthetic-system-content-canary",
        "synthetic-user-content-canary", "Authorization", "api_key",
    ):
        assert forbidden not in safe_evidence


def reject_count() -> int:
    rules = subprocess.run(["iptables-save", "-c"], check=True, capture_output=True, text=True)
    match = re.search(r"\[(\d+):\d+\] -A OUTPUT -j REJECT", rules.stdout)
    assert match is not None, "the dedicated namespace must have a final REJECT rule"
    return int(match.group(1))


@pytest.mark.parametrize("scenario", ["rate-limit", "unavailable", "disconnect", "timeout"])
def test_request_and_deployment_cannot_reenable_unknown_outcome_replay(
    proxy: httpx.Client, scenario: str
) -> None:
    alias, identifier = deployment(proxy, scenario)
    response = proxy.post(
        "/v1/chat/completions",
        headers={"x-litellm-num-retries": "2"},
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
            "num_retries": 2,
            "max_retries": 2,
        },
    )
    assert response.status_code >= 400
    assert event_count(identifier) == 1


def test_same_origin_redirect_is_not_followed(proxy: httpx.Client) -> None:
    alias, identifier = deployment(proxy, "redirect")
    response = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
        },
    )
    assert response.status_code >= 400
    assert event_count(identifier) == 1


@pytest.mark.parametrize(
    "base", ["http://litellm-mock-quality:9001/v1", "http://169.254.169.254/v1"]
)
def test_real_proxy_process_cannot_reach_ungranted_destinations(
    proxy: httpx.Client, base: str
) -> None:
    alias, identifier = deployment(proxy, base=base)
    before = reject_count()
    response = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
        },
    )
    assert response.status_code >= 400
    assert event_count(identifier) == 0
    assert reject_count() > before, "failure must come from the kernel ACL, not a remote HTTP error"


def test_duplicate_alias_is_rejected_without_any_upstream_request(proxy: httpx.Client) -> None:
    alias, first = deployment(proxy)
    duplicate = proxy.post(
        "/model/new",
        json={
            "model_name": alias,
            "litellm_params": {"model": "openai/synthetic-duplicate"},
            "model_info": {"id": str(uuid.uuid4())},
        },
    )
    assert duplicate.status_code == 409
    response = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
        },
    )
    assert response.status_code == 200
    assert event_count(first) == 1


@pytest.mark.parametrize(
    ("override", "expected_status"),
    [
        ({"api_base": "http://litellm-mock-quality:9000/other/v1"}, 401),
        ({"api_key": "synthetic-other-account"}, 400),
        ({"custom_llm_provider": "openai"}, 400),
        ({"extra_body": {"model": "another-model"}}, 400),
        ({"extra_headers": {"Authorization": "synthetic"}}, 400),
        ({"headers": {"Authorization": "synthetic"}}, 400),
        ({"extra_body": {"headers": {"Authorization": "synthetic"}}}, 400),
        ({"mock_response": "synthetic-bypass"}, 400),
    ],
)
def test_request_cannot_replace_frozen_deployment_transport(
    proxy: httpx.Client, override: dict[str, object], expected_status: int
) -> None:
    alias, identifier = deployment(proxy)
    response = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
            **override,
        },
    )
    # This pinned Proxy rejects api_base at authentication before our hook.
    assert response.status_code == expected_status, response.text
    assert event_count(identifier) == 0


def test_model_create_cannot_enable_silent_shadow_requests(proxy: httpx.Client) -> None:
    alias, identifier = deployment(proxy)
    response = proxy.post(
        "/model/new",
        json={
            "model_name": str(uuid.uuid4()),
            "litellm_params": {"model": "openai/synthetic-shadow", "silent_model": alias},
            "model_info": {"id": str(uuid.uuid4())},
        },
    )
    assert response.status_code == 400, response.text
    assert event_count(identifier) == 0


def test_failed_deployment_cannot_route_to_request_fallback(proxy: httpx.Client) -> None:
    alias, identifier = deployment(proxy, "unavailable")
    other, other_id = deployment(proxy)
    response = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
            "fallbacks": [{alias: [other]}],
            "num_retries": 2,
        },
    )
    assert response.status_code == 503
    assert event_count(identifier) == 1
    assert event_count(other_id) == 0


def test_yaml_alias_cannot_be_shadowed_by_a_db_model(proxy: httpx.Client) -> None:
    created = proxy.post(
        "/model/new",
        json={
            "model_name": "quality-legacy",
            "litellm_params": {"model": "openai/synthetic-new"},
            "model_info": {"id": str(uuid.uuid4())},
        },
    )
    assert created.status_code == 409
    result = proxy.post(
        "/v1/chat/completions",
        json={
            "model": "quality-legacy",
            "messages": [{"role": "user", "content": "synthetic"}],
        },
    )
    assert result.status_code == 200
    assert result.json()["choices"][0]["message"]["content"] == "historical-alias"


def test_concurrent_creation_cannot_race_into_duplicate_aliases(proxy: httpx.Client) -> None:
    alias = "quality-race-" + str(uuid.uuid4())

    def create(_: int) -> int:
        response = proxy.post(
            "/model/new",
            json={
                "model_name": alias,
                "litellm_params": {"model": "openai/synthetic-race"},
                "model_info": {"id": str(uuid.uuid4())},
            },
        )
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(create, range(2)))
    assert sorted(statuses) == [200, 409]


@pytest.mark.asyncio
async def test_requests_and_aiohttp_cannot_follow_same_origin_redirect() -> None:
    import importlib.util

    import aiohttp
    import requests

    path = Path(__file__).resolve().parents[3] / "infra/litellm/transport_policy.py"
    spec = importlib.util.spec_from_file_location("gateway_transport_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install_no_redirects()
    target = os.environ["LITELLM_MOCK_URL"] + "/redirect/v1/chat/completions"
    identifier = str(uuid.uuid4())
    response = requests.post(target, json={"model": identifier}, timeout=3, allow_redirects=True)
    assert response.status_code == 307
    assert event_count(identifier) == 1
    identifier = str(uuid.uuid4())
    async with (
        aiohttp.ClientSession(trust_env=False) as client,
        client.post(target, json={"model": identifier}, allow_redirects=True) as result,
    ):
        assert result.status == 307
    assert event_count(identifier) == 1


def test_data_key_cannot_manage_models_or_cross_model_scope(proxy: httpx.Client) -> None:
    alias, identifier = deployment(proxy)
    other, _ = deployment(proxy)
    created = proxy.post("/key/generate", json={"models": [alias], "key_type": "llm_api"})
    assert created.status_code == 200
    headers = {"Authorization": f"Bearer {created.json()['key']}"}
    assert (
        proxy.post("/model/delete", json={"id": str(uuid.uuid4())}, headers=headers).status_code
        == 403
    )
    assert (
        proxy.post(
            "/v1/chat/completions",
            json={
                "model": other,
                "messages": [{"role": "user", "content": "synthetic"}],
            },
            headers=headers,
        ).status_code
        == 403
    )
    result = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "messages": [{"role": "user", "content": "synthetic"}],
        },
        headers=headers,
    )
    assert result.status_code == 409, result.text
    assert event_count(identifier) == 0


async def test_managed_reference_cannot_change_target_and_stale_key_revision_is_rejected(
    proxy: httpx.Client,
) -> None:
    identifier, workspace, connection = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    alias = "df-" + uuid.UUID(identifier).hex
    params = {
        "model": f"openai/{identifier}",
        "api_base": "http://litellm-mock-quality:9000/success/v1",
        "api_key": "synthetic-managed-key",
        "max_retries": 0,
    }
    config_hash = hashlib.sha256(
        json.dumps(
            {"model": params["model"], "api_base": params["api_base"]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    info = {
        "id": identifier,
        "df_managed": True,
        "df_workspace_id": workspace,
        "df_connection_id": connection,
        "df_config_hash": config_hash,
        "df_key_revision": 1,
        "df_request_id": str(uuid.uuid4()),
        "df_contract_profile": "chat_text_v1",
    }
    created = proxy.post(
        "/model/new", json={"model_name": alias, "litellm_params": params, "model_info": info}
    )
    assert created.status_code == 200, created.text
    frozen = {
        "deployment_id": identifier,
        "workspace_id": workspace,
        "connection_id": connection,
        "config_hash": config_hash,
        "key_revision": 1,
    }
    payload = {
        "model": alias,
        "messages": [{"role": "user", "content": "synthetic"}],
        "metadata": {"dramaforge_execution": frozen},
    }
    from app.config import Settings
    from app.providers.capabilities import Capability
    from app.providers.contracts.common import ExecutionContext
    from app.providers.contracts.text import TextGenerateRequest, TextMessage
    from app.providers.litellm_adapter import LiteLLMModelAdapter
    from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest

    key = proxy.post("/key/generate", json={"models": [alias], "key_type": "llm_api"})
    assert key.status_code == 200
    manifest = litellm_logical_manifest(alias)
    manifest.metadata["gateway_reference"] = frozen
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=Settings(
            _env_file=None,
            litellm_gateway_url=str(proxy.base_url),
            litellm_api_key=key.json()["key"],
        ),
    )
    result = await adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(messages=[TextMessage(role="user", content="synthetic")]),
        ExecutionContext(trace_id="canary"),
    )
    assert result.status.value == "succeeded", result.provider_metadata
    for change in (
        {"model": "openai/another-weight"},
        {"api_base": "http://litellm-mock-quality:9000/other/v1"},
    ):
        result = proxy.post(
            "/model/update", json={"model_info": {"id": identifier}, "litellm_params": change}
        )
        assert result.status_code == 409
    assert (
        proxy.patch(
            f"/model/{identifier}/update", json={"litellm_params": {"model": "openai/other"}}
        ).status_code
        == 409
    )
    assert proxy.post("/model/delete", json={"id": identifier}).status_code == 409
    invalid = {
        **payload,
        "metadata": {"dramaforge_execution": {**frozen, "workspace_id": str(uuid.uuid4())}},
    }
    assert proxy.post("/v1/chat/completions", json=invalid).status_code == 409
    assert event_count(identifier) == 1
    rotated = proxy.patch(
        f"/model/{identifier}/update",
        json={
            "model_info": {
                "id": identifier,
                "df_key_revision": 2,
                "df_request_id": str(uuid.uuid4()),
            },
            "litellm_params": {"api_key": "synthetic-key-two"},
        },
    )
    assert rotated.status_code == 200, rotated.text
    assert proxy.post("/v1/chat/completions", json=payload).status_code == 409
    assert event_count(identifier) == 1
    payload["metadata"]["dramaforge_execution"] = {**frozen, "key_revision": 2}
    result = proxy.post("/v1/chat/completions", json=payload)
    assert result.status_code == 200, result.text
    assert event_count(identifier) == 2


def test_bootstrap_uses_scoped_keys_without_secret_output_and_is_idempotent(
    proxy: httpx.Client,
) -> None:
    import sys

    script = Path(__file__).resolve().parents[3] / "infra/litellm/bootstrap_keys.py"
    data_key, admin_key = "sk-quality-bootstrap-data-key", "sk-quality-bootstrap-model-admin-key-v4"
    env = {
        **os.environ,
        "LITELLM_MASTER_KEY": MASTER,
        "LITELLM_API_KEY": data_key,
        "LITELLM_MODEL_ADMIN_KEY": admin_key,
        "LITELLM_BOOTSTRAP_PROXY_URL": str(proxy.base_url).rstrip("/"),
    }
    for _ in range(2):
        completed = subprocess.run(
            [sys.executable, str(script)], env=env, capture_output=True, text=True, check=True
        )
        assert data_key not in completed.stdout + completed.stderr
        assert admin_key not in completed.stdout + completed.stderr
    admin_headers = {"Authorization": "Bearer " + admin_key}
    data_headers = {"Authorization": "Bearer " + data_key}
    assert proxy.get("/model/info", headers=admin_headers).status_code == 200
    assert (
        proxy.post("/key/generate", json={"models": []}, headers=admin_headers).status_code == 403
    )
    assert proxy.get("/v1/models", headers=data_headers).status_code == 200
    _, identifier = deployment(proxy)
    updated = proxy.patch(
        f"/model/{identifier}/update",
        json={
            "model_info": {"id": identifier},
            "litellm_params": {"api_key": "synthetic-scoped-update"},
        },
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    assert (
        proxy.post(
            "/model/new",
            json={"model_name": "denied", "litellm_params": {"model": "openai/denied"}},
            headers=data_headers,
        ).status_code
        == 403
    )


def test_legacy_patch_cannot_promote_or_collide_with_reserved_managed_identity(
    proxy: httpx.Client,
) -> None:
    _, identifier = deployment(proxy)
    for body in (
        {"model_name": "df-" + uuid.uuid4().hex},
        {"model_info": {"id": identifier, "df_managed": True}},
    ):
        response = proxy.patch(f"/model/{identifier}/update", json=body)
        assert response.status_code == 409
    other, other_id = deployment(proxy)
    response = proxy.patch(f"/model/{identifier}/update", json={"model_name": other})
    assert response.status_code == 409
    assert event_count(identifier) == event_count(other_id) == 0


@pytest.mark.parametrize(
    "profile,allowed", [("chat_tools_v1", False), ("chat_tools_vision_v1", True)]
)
def test_frozen_profile_controls_image_delivery_through_real_proxy(proxy, profile, allowed):
    body, frozen = _managed_payload(profile, scenario="vision")
    assert proxy.post("/model/new", json=body).status_code == 200
    alias = body["model_name"]
    upstream = body["litellm_params"]["model"].removeprefix("openai/")
    key = proxy.post("/key/generate", json={"models": [alias], "key_type": "llm_api"})
    assert key.status_code == 200
    content = [
        {"type": "text", "text": "fixture"},
        {
            "type": "image_url",
            "image_url": {
                "url": (
                    "data:image/png;base64,"
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lE"
                    "QVR42mP8/x8AAwMCAO+a5xkAAAAASUVORK5CYII="
                )
            },
        },
    ]
    r = proxy.post(
        "/v1/chat/completions",
        json={
            "model": alias,
            "metadata": {"dramaforge_execution": frozen},
            "messages": [{"role": "user", "content": content}],
        },
        headers={"Authorization": "Bearer " + key.json()["key"]},
    )
    assert r.status_code == (200 if allowed else 422), r.text
    if allowed:
        for rejected in (
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}
                ],
            },
            {"role": "tool", "content": content},
            {"role": "user", "content": [content[1]] * 5},
        ):
            denied = proxy.post(
                "/v1/chat/completions",
                json={
                    "model": alias,
                    "metadata": {"dramaforge_execution": frozen},
                    "messages": [rejected],
                },
                headers={"Authorization": "Bearer " + key.json()["key"]},
            )
            assert denied.status_code == 422
    events = httpx.get(f"{os.environ['LITELLM_MOCK_URL']}/events", trust_env=False).json()
    observed = [e for e in events if e["model"] == upstream]
    assert len(observed) == int(allowed)
    if allowed:
        assert observed[0]["protocol"]["messages"] == [
            {
                "role": "user",
                "content_hash": hashlib.sha256(
                    json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            }
        ]
