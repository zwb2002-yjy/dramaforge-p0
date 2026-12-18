"""New text execution uses immutable owned Proxy references; retries prove the send boundary."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from app.providers.bootstrap import default_v3_registry
from app.providers.capabilities import Capability
from app.providers.capability_inspection import inspect_manifest
from app.providers.contracts.common import ExecutionContext
from app.providers.contracts.text import TextGenerateRequest, TextMessage
from app.providers.errors import ProviderError, SubmissionOutcomeUnknownError
from app.providers.litellm_gateway.client import LiteLLMGatewayClient
from app.providers.litellm_gateway.management import (
    GatewayKeyWrite,
    GatewayModelWrite,
    GatewayReference,
)
from app.providers.litellm_gateway.workspace_registry import workspace_model_registry
from app.providers.registry import ModelRegistry
from app.providers.selector import DefaultModelSelector
from app.providers.workspace_credentials import (
    WorkspaceCredentialConfigurationError,
    runtime_text_gateway_settings,
)
from app.shared.errors import ConflictError
from pydantic import ValidationError
from tests.fixtures.gateway_model_management import fixture, model


async def test_managed_selection_has_no_discovery_or_external_transport(session, monkeypatch):
    actor, workspace, cfg, remote, manager = await fixture(session)
    connection = await manager.register(workspace_id=workspace.id, actor=actor, body=model())
    monkeypatch.setattr("app.providers.workspace_credentials.get_settings", lambda: cfg)
    registry = await workspace_model_registry(
        session, workspace_id=workspace.id, base_registry=default_v3_registry()[0]
    )
    text = registry.find_by_capability(Capability.TEXT_GENERATE)
    assert len(text) == 1
    selected = DefaultModelSelector().select(
        capability=Capability.TEXT_GENERATE, requested_model=None, registry=registry
    )
    reference = GatewayReference.model_validate(connection.gateway_ref)
    assert selected.manifest.metadata["gateway_reference"] == reference.execution_reference()
    sent = []

    async def send(request):
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    selected.adapter._client_override = LiteLLMGatewayClient(
        settings=cfg, transport=httpx.MockTransport(send)
    )
    result = await selected.adapter.create(
        Capability.TEXT_GENERATE,
        TextGenerateRequest(messages=[TextMessage(role="user", content="synthetic")]),
        ExecutionContext(trace_id="frozen"),
    )
    assert result.status.value == "succeeded" and len(sent) == 1
    assert str(sent[0].url) == cfg.litellm_gateway_url + "/v1/chat/completions"
    assert (
        json.loads(sent[0].content)["metadata"]["dramaforge_execution"]
        == reference.execution_reference()
    )
    assert remote.creates == 1
    other = await workspace_model_registry(
        session, workspace_id=uuid4(), base_registry=ModelRegistry()
    )
    assert not other.find_by_capability(Capability.TEXT_GENERATE)
    for native in ({"metadata": {}}, {"api_base": "https://external.example"}, {"stream": True}):
        with pytest.raises(ProviderError):
            await selected.adapter.create(
                Capability.TEXT_GENERATE,
                TextGenerateRequest(
                    messages=[TextMessage(role="user", content="synthetic")], native_options=native
                ),
                ExecutionContext(trace_id="reject"),
            )
    assert len(sent) == 1
    connection.base_url = "https://external.example/v1"
    with pytest.raises(WorkspaceCredentialConfigurationError):
        await runtime_text_gateway_settings(session, connection=connection, settings=cfg)


async def test_tools_require_explicit_versioned_contract_without_upgrading_existing_models(
    session, monkeypatch,
):
    actor, workspace, cfg, remote, manager = await fixture(session)
    connection = await manager.register(workspace_id=workspace.id, actor=actor, body=model())
    before = GatewayReference.model_validate(connection.gateway_ref)
    monkeypatch.setattr("app.providers.workspace_credentials.get_settings", lambda: cfg)
    original_registry = await workspace_model_registry(
        session, workspace_id=workspace.id, base_registry=ModelRegistry(),
    )
    original = original_registry.find_by_capability(Capability.TEXT_GENERATE)[0]
    assert "text_capabilities" not in original.manifest.metadata
    assert inspect_manifest(original.manifest).controls["tool_calling"] == "unknown"
    changed = model().model_copy(update={"contract_profile": "chat_tools_v1"})
    updated = await manager.register(
        workspace_id=workspace.id, actor=actor, body=changed, connection_id=connection.id,
    )
    after = GatewayReference.model_validate(updated.gateway_ref)
    assert after.deployment_id != before.deployment_id
    assert after.contract_profile == "chat_tools_v1" and before.contract_profile == "chat_text_v1"
    registry = await workspace_model_registry(
        session, workspace_id=workspace.id, base_registry=ModelRegistry(),
    )
    selected = registry.find_by_capability(Capability.TEXT_GENERATE)[0]
    assert selected.manifest.metadata["text_capabilities"] == {
        "structured_json": True, "tool_calling": True,
        "tool_results": True, "parallel_calls": False,
    }
    report = inspect_manifest(selected.manifest)
    assert report.controls["tool_calling"] == report.controls["tool_results"] == "native"
    assert report.controls["parallel_calls"] == "unsupported"
    assert report.account_status == "not_checked"
    assert "text_capabilities" not in original.manifest.metadata
    # Only mocked model-management writes occur; no generation probe was submitted.
    assert remote.creates == 2


@pytest.mark.parametrize("profile", ["chat_tools_v1", "chat_tools_vision_v1"])
async def test_parallel_calls_are_opt_in_and_bound_to_the_connection_revision(
    session, monkeypatch, profile,
):
    actor, workspace, cfg, remote, manager = await fixture(session)
    monkeypatch.setattr("app.providers.workspace_credentials.get_settings", lambda: cfg)
    owner = {"workspace_id": workspace.id, "actor": actor}
    serial = model().model_copy(update={"contract_profile": profile})
    assert "parallel_calls" not in serial.model_dump(mode="json")
    connection = await manager.register(**owner, body=serial)
    old = GatewayReference.model_validate(connection.gateway_ref)
    assert "parallel_calls" not in old.model_dump(mode="json")
    assert "parallel_calls" not in old.execution_reference()
    parallel = serial.model_copy(update={"parallel_calls": True})
    with pytest.raises(ConflictError):
        await manager.register(**owner, body=parallel, connection_id=connection.id)
    updated = await manager.register(
        **owner, connection_id=connection.id,
        body=parallel.model_copy(update={"request_id": uuid4()}),
    )
    reference = GatewayReference.model_validate(updated.gateway_ref)
    assert reference.deployment_id != old.deployment_id and reference.parallel_calls
    assert reference.execution_reference()["parallel_calls"] is True
    assert remote.creates == 2 and not old.parallel_calls
    await manager.rotate_key(
        **owner, connection_id=connection.id,
        body=GatewayKeyWrite(request_id=uuid4(), api_key="rotated-synthetic"),
    )
    config = await manager.configuration(**owner, connection_id=connection.id)
    assert config.parallel_calls and config.key_revision == 2
    registry = await workspace_model_registry(
        session, workspace_id=workspace.id, base_registry=ModelRegistry(),
    )
    [registered] = registry.find_by_capability(Capability.TEXT_GENERATE)
    assert registered.manifest.metadata["text_capabilities"]["parallel_calls"] is True
    assert inspect_manifest(registered.manifest).controls["parallel_calls"] == "native"
    info = remote.rows[str(reference.deployment_id)]["model_info"]
    assert info.pop("df_parallel_calls") is True
    with pytest.raises(ConflictError):
        await manager.configuration(**owner, connection_id=connection.id)
    assert (remote.creates, remote.updates) == (2, 1)


@pytest.mark.parametrize(("profile", "value"), [
    ("chat_text_v1", True), ("chat_tools_v1", 1), ("chat_tools_v1", "true"),
])
def test_parallel_capability_requires_a_boolean_and_tool_protocol(profile, value):
    with pytest.raises(ValidationError):
        GatewayModelWrite.model_validate({
            **model().model_dump(), "contract_profile": profile, "parallel_calls": value,
        })


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
@pytest.mark.parametrize("recover", [True, False])
async def test_only_df_to_proxy_proven_presend_failure_has_one_bounded_retry(kind, recover):
    from app.config import Settings

    attempts = 0
    upstream = 0

    async def send(request):
        nonlocal attempts, upstream
        attempts += 1
        if attempts == 1 or not recover:
            raise kind("synthetic pre-send", request=request)
        upstream += 1
        return httpx.Response(200, json={"choices": []})

    client = LiteLLMGatewayClient(
        settings=Settings(
            _env_file=None, litellm_gateway_url="http://proxy.internal", litellm_api_key="synthetic"
        ),
        transport=httpx.MockTransport(send),
    )
    if recover:
        response = await client.chat_completion(model="fixed", payload={"messages": []})
        assert response.metadata["df_proxy_transport_attempts"] == 2
    else:
        with pytest.raises(ProviderError) as error:
            await client.chat_completion(model="fixed", payload={"messages": []})
        assert error.value.details["df_proxy_transport_attempts"] == 2
        assert error.value.details["df_proxy_failure_phase"] == "df_proxy_pre_send"
    assert attempts == 2 and upstream == int(recover)


@pytest.mark.parametrize(
    "outcome", [429, 503, 408, httpx.ReadTimeout, httpx.WriteError, httpx.RemoteProtocolError]
)
async def test_proxy_response_and_possible_send_are_never_presend_evidence(outcome):
    from app.config import Settings

    calls = 0

    async def send(request):
        nonlocal calls
        calls += 1
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"error": {"message": "synthetic"}})
        raise outcome("synthetic after possible send", request=request)

    client = LiteLLMGatewayClient(
        settings=Settings(
            _env_file=None, litellm_gateway_url="http://proxy.internal", litellm_api_key="synthetic"
        ),
        transport=httpx.MockTransport(send),
    )
    with pytest.raises(ProviderError) as error:
        await client.chat_completion(model="fixed", payload={"messages": []})
    if outcome in (408, httpx.ReadTimeout, httpx.WriteError, httpx.RemoteProtocolError):
        assert isinstance(error.value, SubmissionOutcomeUnknownError)
    assert error.value.details["df_proxy_transport_attempts"] == 1
    assert error.value.details["df_proxy_failure_phase"] == (
        "proxy_response" if isinstance(outcome, int) else "df_proxy_possible_send"
    )
    assert calls == 1
