"""Policy loaded in the pinned Proxy, not in the DramaForge application process."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import socket
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, HTTPException
from fastapi.dependencies.utils import get_dependant
from litellm.integrations.custom_logger import CustomLogger
from starlette.requests import Request
from transport_policy import install_no_redirects
from context_budget import (
    PROOF_KEY, ROUTE, check_request, consume_proof, contract, digest,
    prewarm_verification, validate_contract,
)

RESERVED = {
    "api_base", "base_url", "api_key", "custom_llm_provider", "client", "model_list",
    "silent_model", "specific_deployment", "extra_headers", "headers", "http_client",
    "async_client", "litellm_credential_name", "mock_response", "mock_testing_fallbacks",
    "mock_testing_context_fallbacks", "mock_testing_content_policy_fallbacks",
}


def reject_transport_overrides(body):
    if not isinstance(body, dict):
        raise HTTPException(422, "A Chat request object is required")
    if RESERVED.intersection(body):
        raise HTTPException(400, "Request-level transport overrides are forbidden")
    extra_body = body.get("extra_body")
    if isinstance(extra_body, dict) and (RESERVED | {"model"}).intersection(extra_body):
        raise HTTPException(400, "Request body cannot replace deployment identity")


def _check_visual_parts(messages, info):
    count = total = 0
    limit = 4 * 1024 * 1024
    prefix = "data:image/png;base64,"
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") == "text":
                continue
            if (part.get("type") != "image_url" or message.get("role") != "user"
                    or not info.get("df_managed")
                    or info.get("df_contract_profile") != "chat_tools_vision_v1"):
                raise HTTPException(422, "Deployment does not accept this message part")
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else None
            count += 1
            if (count > 4 or not isinstance(url, str) or not url.startswith(prefix)
                    or len(url) - len(prefix) > 4 * ((limit - total + 2) // 3)):
                raise HTTPException(422, "Expected bounded inline PNG input")
            try:
                data = base64.b64decode(url[len(prefix):], validate=True)
            except (ValueError, binascii.Error):
                raise HTTPException(422, "Invalid inline PNG encoding") from None
            total += len(data)
            if (total > limit or not data.startswith(b"\x89PNG\r\n\x1a\n")
                    or data[12:16] != b"IHDR"
                    or not 1 <= int.from_bytes(data[16:20], "big") <= 1024
                    or not 1 <= int.from_bytes(data[20:24], "big") <= 1024):
                raise HTTPException(422, "Invalid inline PNG dimensions or size")


def _physical_hash(params):
    body = {"api_base": params["api_base"].rstrip("/"), "model": params["model"]}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _deployment(model):
    from litellm.proxy.proxy_server import llm_router

    entries = [entry for entry in llm_router.model_list if entry.get("model_name") == model
               or entry.get("model_info", {}).get("id") == model]
    if len(entries) != 1:
        raise HTTPException(409, "A model reference must identify exactly one deployment")
    return entries[0]


def _embedding_configuration():
    alias = os.environ.get("LITELLM_EMBEDDING_MODEL", "").strip()
    revision = os.environ.get("LITELLM_EMBEDDING_REVISION", "").strip()
    location = os.environ.get("LITELLM_EMBEDDING_LOCATION", "local")
    if not alias or not revision or location not in {"local", "external"}:
        raise HTTPException(404, "Embedding is not configured")
    entry = _deployment(alias)
    info = entry.get("model_info", {})
    params = entry.get("litellm_params", {})
    if info.get("id") != revision or info.get("mode") != "embedding":
        raise HTTPException(409, "Embedding deployment identity changed")
    if params.get("silent_model"):
        raise HTTPException(409, "Shadow embedding requests are forbidden")
    try:
        target = urlsplit(params["api_base"])
        host = target.hostname
        port = target.port
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, "Embedding requires an explicit upstream origin") from None
    if (
        not host or target.scheme not in {"http", "https"}
        or target.username or target.password or target.query or target.fragment
    ):
        raise HTTPException(409, "Embedding requires an explicit upstream origin")
    if location == "external" and target.scheme != "https":
        raise HTTPException(409, "External embedding requires HTTPS")
    if location == "local":
        try:
            addresses = {
                ipaddress.ip_address(answer[4][0])
                for answer in socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
            }
        except (ValueError, OSError):
            raise HTTPException(409, "Local embedding deployment address is unavailable") from None
        if not addresses or not all(
            ip.is_private and not (
                ip.is_link_local or ip.is_loopback or ip.is_reserved or ip.is_unspecified
            )
            for ip in addresses
        ):
            raise HTTPException(409, "Local embedding requires a private upstream address")
    hostname = f"[{host}]" if ":" in host else host
    suffix = "" if port in (None, 443 if target.scheme == "https" else 80) else f":{port}"
    return {
        "model": alias, "revision": revision, "origin": f"{target.scheme}://{hostname}{suffix}",
        "fingerprint": _physical_hash(params), "location": location,
    }


def _validate_chat_request(body, entry, identifier, authorization):
    info = entry.get("model_info", {})
    if info.get("mode") == "embedding" or entry.get("model_name") == os.environ.get(
        "LITELLM_EMBEDDING_MODEL"
    ):
        raise HTTPException(422, "Embedding deployment does not accept chat input")
    _check_visual_parts(body.get("messages", []), info)
    if not info.get("df_managed"):
        # Retained aliases require a separately held trusted recovery context.
        bearer = authorization.removeprefix("Bearer ")
        if not hmac.compare_digest(bearer, os.environ.get("LITELLM_MASTER_KEY", "")):
            raise HTTPException(409, "Legacy model requires an explicit managed migration")
        return False

    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict) or not isinstance(metadata.get("dramaforge_execution", {}), dict):
        raise HTTPException(400, "Execution metadata must be an object")
    expected = metadata.get("dramaforge_execution", {})
    valid = (expected.get("deployment_id") == identifier
             and expected.get("workspace_id") == info.get("df_workspace_id")
             and expected.get("connection_id") == info.get("df_connection_id")
             and expected.get("config_hash") == info.get("df_config_hash")
             and expected.get("key_revision") == info.get("df_key_revision")
             and _physical_hash(entry["litellm_params"]) == info.get("df_config_hash"))
    if not valid:
        raise HTTPException(409, "Frozen deployment reference no longer matches")
    budget = contract(entry)
    strict = budget.get("mode") == "strict"
    if strict and expected.get("context_budget_hash") != digest(budget):
        raise HTTPException(409, "Frozen context contract no longer matches")
    return strict


def _validate_managed_create(body):
    info, params = body.get("model_info", {}), body.get("litellm_params", {})
    if not isinstance(info, dict):
        raise HTTPException(422, "Model identity metadata must be an object")
    if not info.get("df_managed"):
        if str(body.get("model_name", "")).startswith("df-") or any(str(key).startswith("df_") for key in info):
            raise HTTPException(400, "Reserved deployment namespace requires managed identity")
        return
    try:
        identifier = UUID(info["id"])
        UUID(info["df_workspace_id"])
        UUID(info["df_connection_id"])
        UUID(info["df_request_id"])
        valid = (body.get("model_name") == f"df-{identifier.hex}"
                 and info.get("df_managed") is True
                 and info.get("df_key_revision") == 1
                 and info.get("df_contract_profile") in {"chat_text_v1", "chat_tools_v1", "chat_tools_vision_v1"}
                 and info.get("df_config_hash") == _physical_hash(params)
                 and params["model"].startswith("openai/")
                 and not set(params).difference({"model", "api_base", "api_key", "max_retries"}))
    except (KeyError, ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise HTTPException(400, "Invalid managed deployment identity or unsupported protocol options")
    validate_contract(contract({"model_info": info}))


def _context_wire_request(wire, entry):
    """Reuse pinned LiteLLM preparation; no HTTP or hand-written message normalization."""
    from litellm import LlmProviders
    from litellm.llms.openai.chat.gpt_transformation import OpenAIGPTConfig
    from litellm.utils import (
        ProviderConfigManager, get_optional_params, validate_and_fix_openai_messages,
    )

    model = wire["model"]
    config = ProviderConfigManager.get_provider_chat_config(
        model=model, provider=LlmProviders.OPENAI,
    )
    # Served IDs can select O-series/GPT-5 transforms. Those contracts are not
    # this profile, irrespective of which tokenizer/model is deployed behind the ID.
    if type(config) is not OpenAIGPTConfig:
        raise HTTPException(422, {
            "code": "DIRECTOR_TOKEN_COUNTER_UNVERIFIED", "generation_submitted": False,
        })
    messages = validate_and_fix_openai_messages(wire["messages"])
    optional = get_optional_params(
        model=model, custom_llm_provider="openai", messages=messages, drop_params=False,
        **{key: value for key, value in wire.items() if key not in {"model", "messages"}},
    )
    # In this pinned path get_optional_params supplies an empty SDK extra_body.
    # OpenAI's make_request_options merges it as extra_json; it is not a JSON
    # field. Nonempty overrides are outside this verified request contract.
    if optional.pop("extra_body", {}) != {}:
        raise HTTPException(422, {
            "code": "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED", "generation_submitted": False,
        })
    return config.transform_request(
        model=model, messages=messages, optional_params=optional,
        litellm_params={"api_base": entry["litellm_params"]["api_base"],
                        "custom_llm_provider": "openai"},
        headers={},
    )


def _install_creation_boundary():
    from litellm.proxy.proxy_server import app

    if getattr(app.state, "dramaforge_create_guard", False):
        return
    lock = asyncio.Lock()
    model_locks = {}

    def model_lock(identifier):
        return model_locks.setdefault(identifier, asyncio.Lock())

    async def chat_boundary(request: Request):
        # Check the original body before Proxy sanitization can drop flags such
        # as mock_response. Never accept a hidden request to fake a model call.
        body = await request.json()
        reject_transport_overrides(body)
        entry = _deployment(body.get("model"))
        identifier = entry.get("model_info", {}).get("id")
        async with model_lock(identifier):
            entry = _deployment(identifier)
            if _validate_chat_request(body, entry, identifier, request.headers.get("authorization", "")):
                await consume_proof(body, entry)
            # Keep the chosen credential/config stable through the whole HTTP
            # response, including streaming. Key rotation acquires this lock.
            yield

    async def embedding_boundary(request: Request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"model", "input", "encoding_format"}:
            raise HTTPException(422, "Unexpected embedding input fields")
        texts = body["input"]
        if (
            not isinstance(texts, list) or not 1 <= len(texts) <= 32
            or any(not isinstance(text, str) or not 1 <= len(text) <= 16000 for text in texts)
            or body["encoding_format"] != "float"
        ):
            raise HTTPException(422, "Expected bounded text embedding inputs")
        revision = os.environ.get("LITELLM_EMBEDDING_REVISION", "").strip()
        async with model_lock(revision):
            configured = _embedding_configuration()
            if (
                body["model"] != configured["model"]
                or request.headers.get("x-dramaforge-embedding-fingerprint")
                != configured["fingerprint"]
            ):
                raise HTTPException(409, "Embedding deployment was not verified")
            yield

    async def model_mutation(request: Request):
        body = await request.json()
        if not isinstance(body, dict) or (body.get("model_info") is not None and not isinstance(body["model_info"], dict)):
            raise HTTPException(422, "Model update must contain object metadata")
        supplied_info = body.get("model_info") or {}
        identifier = (request.path_params.get("model_id") or body.get("id")
                      or supplied_info.get("id"))
        async with lock, model_lock(identifier):
            entry = _deployment(identifier)
            info = entry.get("model_info", {})
            if info.get("df_managed"):
                if request.method != "PATCH" or not request.path_params.get("model_id"):
                    raise HTTPException(409, "Managed versions are retained; create a replacement version")
                new_info = supplied_info
                try:
                    UUID(new_info["df_request_id"])
                    valid = (set(body) <= {"model_info", "litellm_params"}
                             and new_info.get("id") == identifier
                             and set(body.get("litellm_params", {})) == {"api_key"}
                             and set(new_info) == {"id", "df_key_revision", "df_request_id"}
                             and new_info["df_key_revision"] == info["df_key_revision"] + 1
                             and new_info["df_request_id"] != info["df_request_id"])
                except (KeyError, ValueError, TypeError):
                    valid = False
                if not valid:
                    raise HTTPException(409, "Only a new credential revision may update a managed version")
            else:
                new_info = supplied_info
                new_name = body.get("model_name")
                if (str(new_name or "").startswith("df-")
                        or any(str(key).startswith("df_") for key in new_info)
                        or (new_info.get("id") is not None and new_info["id"] != identifier)):
                    raise HTTPException(409, "Legacy models require a new managed version, not promotion")
                if new_name and new_name != entry.get("model_name"):
                    from litellm.proxy.proxy_server import llm_router
                    if any(candidate.get("model_name") == new_name for candidate in llm_router.model_list):
                        raise HTTPException(409, "Model alias already exists")
            yield

    async def unique_alias(request: Request):
        from litellm.proxy.proxy_server import llm_router

        async with lock:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("litellm_params"), dict):
                raise HTTPException(422, "A model deployment object is required")
            if body.get("litellm_params", {}).get("silent_model"):
                raise HTTPException(400, "Shadow model requests are forbidden")
            _validate_managed_create(body)
            if any(entry.get("model_name") == body.get("model_name")
                   for entry in llm_router.model_list):
                raise HTTPException(409, "Model alias already exists")
            yield

    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.auth_checks import can_key_call_model
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

    @app.get("/utils/dramaforge/embedding")
    async def embedding_configuration(authenticated: UserAPIKeyAuth = Depends(user_api_key_auth)):
        from litellm.proxy.proxy_server import llm_router

        revision = os.environ.get("LITELLM_EMBEDDING_REVISION", "").strip()
        async with model_lock(revision):
            configured = _embedding_configuration()
            await can_key_call_model(
                model=configured["model"], llm_model_list=llm_router.model_list,
                valid_token=authenticated, llm_router=llm_router,
            )
            return configured

    @app.post(ROUTE)
    async def context_check(
        request: Request, authenticated: UserAPIKeyAuth = Depends(user_api_key_auth),
    ):
        from litellm.proxy.proxy_server import llm_router

        body = await request.json()
        reject_transport_overrides(body)
        entry = _deployment(body.get("model"))
        identifier = entry.get("model_info", {}).get("id")
        authorization = request.headers.get("authorization", "")
        await can_key_call_model(
            model=entry["model_name"], llm_model_list=llm_router.model_list,
            valid_token=authenticated, llm_router=llm_router,
        )
        if _validate_chat_request(body, entry, identifier, authorization):
            await prewarm_verification(body, entry, request_transform=_context_wire_request)
        async with model_lock(identifier):
            # Key rotation may have completed while the static reads were in progress.
            entry = _deployment(identifier)
            _validate_chat_request(body, entry, identifier, authorization)
            return await check_request(body, entry, request_transform=_context_wire_request)

    # The dependency runs after the endpoint's existing authorization. Its
    # generator holds the lock through DB write/router reload/response. This
    # pinned single-worker Proxy is the only model writer; no check/write race.
    for route in app.routes:
        if getattr(route, "path", None) == "/model/new" and hasattr(route, "dependant"):
            route.dependant.dependencies.append(get_dependant(path=route.path, call=unique_alias))
        if getattr(route, "path", None) in {
            "/chat/completions", "/v1/chat/completions", "/completions", "/v1/completions"
        } and hasattr(route, "dependant"):
            route.dependant.dependencies.append(get_dependant(path=route.path, call=chat_boundary))
        if getattr(route, "path", None) in {"/embeddings", "/v1/embeddings"} and hasattr(
            route, "dependant"
        ):
            route.dependant.dependencies.append(
                get_dependant(path=route.path, call=embedding_boundary)
            )
        if getattr(route, "path", None) in {
            "/model/update", "/model/delete", "/model/{model_id}/update"
        } and hasattr(route, "dependant"):
            route.dependant.dependencies.append(get_dependant(path=route.path, call=model_mutation))
    app.state.dramaforge_create_guard = True


def _pin_prisma_control_port():
    from prisma.engine import query

    # prisma-client-py 0.11 otherwise allocates a random localhost HTTP port.
    # One fixed control port avoids granting all loopback ephemeral ports.
    port = int(os.environ.get("LITELLM_PRISMA_ENGINE_PORT", "4001"))
    query.utils.get_open_port = lambda: port


class GatewayPolicy(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        from litellm.proxy.proxy_server import llm_router

        model = data.get("model")
        deployments = [
            entry for entry in llm_router.model_list
            if entry.get("model_name") == model or entry.get("model_info", {}).get("id") == model
        ]
        if len(deployments) != 1:
            raise HTTPException(409, "A model reference must identify exactly one deployment")
        # Routing/credentials belong to the stored deployment, never a user's
        # Chat payload. extra_body is merged by upstream SDKs after model=.
        reject_transport_overrides(data)
        if deployments[0].get("litellm_params", {}).get("silent_model"):
            raise HTTPException(409, "Shadow model requests are forbidden")
        # Router request-level values dominate deployment defaults in this
        # locked version. Body/header overrides cannot re-enable unsafe replay.
        data["num_retries"] = 0
        data["max_retries"] = 0
        data["fallbacks"] = []
        data["context_window_fallbacks"] = []
        data["content_policy_fallbacks"] = []
        data["model_group_retry_policy"] = {}
        if isinstance(data.get("metadata"), dict):
            data["metadata"].pop(PROOF_KEY, None)
        return data


install_no_redirects()
_pin_prisma_control_port()
_install_creation_boundary()
policy = GatewayPolicy()
