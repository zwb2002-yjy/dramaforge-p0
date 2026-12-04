"""Count text requests at the Proxy and bind a single-use budget receipt.

Strict requests use the controlled vLLM Chat renderer. Agent discussions can
use the bundled offline tokenizer plus a margin. Each receipt binds the complete
wire request and the selected deployment's context contract.
"""

import hashlib
import json
import secrets
import time
from copy import deepcopy
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import httpx
from fastapi import HTTPException

PROFILE = "vllm_chat_render_text_v1"
VERSION = "vllm-0.24.0:ee0da84ab9e04ac7610e28580af62c365e898389"
ROUTE = "/utils/dramaforge/context-check"
PROOF_KEY = "dramaforge_context_budget"
ESTIMATE_KEY = "dramaforge_context_estimate"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# The bounded strict profile accepts exactly these request fields. This set is a
# copy of the backend text contract (`TEXT_STRICT_WIRE_KEYS` in
# backend/app/providers/contracts/text.py); a cross-check test fails when the two
# sides drift, so the copy can never silently diverge.
REQUEST_KEYS = frozenset({
    "model", "messages", "tools", "tool_choice", "parallel_tool_calls",
    "response_format", "max_tokens", "temperature", "metadata",
})
# Deployment facts are static for one frozen contract: the served version, the
# model-list row and the tokenizer config only change with a new deployment. The
# key below binds them to the contract hash, so a changed contract is always
# re-verified; the TTL only bounds reuse of one successful verification inside a
# single check/generate exchange and after an unexpected in-place tokenizer swap.
VERIFY_TTL_SECONDS = 30.0
MAX_VERIFIED_DEPLOYMENTS = 64
_verified = {}
_proofs = {}


def digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def fail(code, status=422, **details):
    body = {"code": code, "generation_submitted": False}
    body.update(details)
    raise HTTPException(status, body)


def contract(entry):
    value = entry.get("model_info", {}).get("df_context_budget")
    return value if isinstance(value, dict) else {"mode": "unverified"}


def request_hash(body):
    value = dict(body)
    metadata = dict(value.get("metadata") or {})
    metadata.pop(PROOF_KEY, None)
    if metadata:
        value["metadata"] = metadata
    else:
        value.pop("metadata", None)
    return digest(value)


def validate_contract(value):
    if value.get("mode") not in {"unverified", "strict"}:
        fail("DIRECTOR_MODEL_CONTEXT_UNKNOWN")
    if value.get("mode") != "strict":
        return
    if value.get("counter_profile") != PROFILE or value.get("counter_version") != VERSION:
        fail("DIRECTOR_TOKEN_COUNTER_UNVERIFIED")
    integers = ("context_window_tokens", "max_output_tokens", "reserved_output_tokens")
    if any(type(value.get(key)) is not int or value[key] <= 0 for key in integers):
        fail("DIRECTOR_MODEL_CONTEXT_UNKNOWN")
    if not (
        value["reserved_output_tokens"] <= value["max_output_tokens"]
        <= value["context_window_tokens"]
    ):
        fail("DIRECTOR_MODEL_CONTEXT_UNKNOWN")
    maximum = value.get("max_input_tokens")
    if maximum is not None and (
        type(maximum) is not int or not 0 < maximum <= value["context_window_tokens"]
    ):
        fail("DIRECTOR_MODEL_CONTEXT_UNKNOWN")
    expected = value.get("tokenizer_config_hash")
    if (not isinstance(expected, str) or len(expected) != 64
            or any(c not in "0123456789abcdef" for c in expected)
            or not isinstance(value.get("deployment_evidence_ref"), str)
            or not value["deployment_evidence_ref"].strip()):
        fail("DIRECTOR_TOKEN_COUNTER_UNVERIFIED")


def upstream_request(body, entry, value):
    validate_contract(value)
    # This bounded profile has no user-supplied template, truncation, multimodal
    # processor options or inference-time hooks that could change the prompt.
    if set(body) - REQUEST_KEYS:
        fail("DIRECTOR_TOKEN_CONTENT_UNSUPPORTED")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        fail("DIRECTOR_TOKEN_CONTENT_UNSUPPORTED")
    for message in messages:
        if (not isinstance(message, dict)
                or not (message.get("content") is None or isinstance(message.get("content"), str))
                or set(message) - {"role", "content", "tool_calls", "tool_call_id", "name"}):
            fail("DIRECTOR_TOKEN_CONTENT_UNSUPPORTED")
    if body.get("max_tokens") != value["reserved_output_tokens"]:
        fail("DIRECTOR_CONTEXT_CONTRACT_STALE", 409)
    params = entry["litellm_params"]
    base = str(params.get("api_base", "")).rstrip("/")
    if not base.endswith("/v1") or not str(params.get("model", "")).startswith("openai/"):
        fail("DIRECTOR_TOKEN_COUNTER_UNVERIFIED")
    wire = {key: item for key, item in body.items() if key != "metadata"}
    wire["model"] = params["model"].removeprefix("openai/")
    return base, wire


async def _json(client, method, url, *, headers, body=None):
    try:
        async with client.stream(method, url, headers=headers, json=body) as response:
            if response.status_code != 200:
                fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)
            chunks = bytearray()
            async for chunk in response.aiter_bytes():
                chunks.extend(chunk)
                if len(chunks) > MAX_RESPONSE_BYTES:
                    fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)
        value = json.loads(chunks)
        if not isinstance(value, dict):
            fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)
        return value
    except (httpx.HTTPError, ValueError):
        fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)


def _verification_key(base, wire, value):
    return (base, wire["model"], digest(value))


def _is_verified(key, now):
    expiry = _verified.get(key)
    if expiry is None:
        return False
    if expiry <= now:
        del _verified[key]
        return False
    return True


def _remember_verification(key, now):
    for stale in [item for item, expiry in _verified.items() if expiry <= now]:
        del _verified[stale]
    # Insertion order equals expiry order for a uniform TTL, so the oldest entry
    # is also the least useful one. Capacity pressure never skips a verification.
    while len(_verified) >= MAX_VERIFIED_DEPLOYMENTS and _verified:
        del _verified[next(iter(_verified))]
    _verified[key] = now + VERIFY_TTL_SECONDS


async def _verify_deployment(client, base, wire, headers, value):
    key = _verification_key(base, wire, value)
    now = time.monotonic()
    if _is_verified(key, now):
        return
    root = base[:-3]
    version = await _json(client, "GET", root + "/version", headers=headers)
    models = await _json(client, "GET", base + "/models", headers=headers)
    tokenizer = await _json(client, "GET", root + "/tokenizer_info", headers=headers)
    rows = models.get("data")
    matching = (
        [row for row in rows if isinstance(row, dict) and row.get("id") == wire["model"]]
        if isinstance(rows, list) else []
    )
    if (version.get("version") != "0.24.0" or len(matching) != 1
            or matching[0].get("max_model_len") != value["context_window_tokens"]
            or digest(tokenizer) != value["tokenizer_config_hash"]):
        fail("DIRECTOR_CONTEXT_CONTRACT_STALE", 409)
    # Only a complete match is remembered; every failure stays uncached so the
    # next attempt re-verifies the same deployment from scratch.
    _remember_verification(key, time.monotonic())


def _prepare_request(body, entry, value, request_transform):
    base, wire = upstream_request(body, entry, value)
    # The pinned Proxy supplies the same pure OpenAI preparation path that it
    # uses for generation. Keep the original body intact for the one-use proof.
    return base, request_transform(deepcopy(wire), entry)


async def _count_rendered_input(base, wire, entry, value):
    headers = {"Authorization": "Bearer " + entry["litellm_params"]["api_key"]}
    async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
        await _verify_deployment(client, base, wire, headers, value)
        result = await _json(
            client, "POST", base + "/chat/completions/render", headers=headers, body=wire,
        )
    tokens = result.get("token_ids")
    params = result.get("sampling_params")
    if (result.get("model") != wire["model"] or result.get("features") is not None
            or result.get("content_parts") is not None
            or not isinstance(tokens, list) or not tokens
            or any(type(token) is not int or token < 0 for token in tokens)
            or not isinstance(params, dict)
            or type(params.get("max_tokens")) is not int):
        fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)
    return len(tokens), params["max_tokens"]


def _estimates_context(body):
    return (body.get("metadata") or {}).get(ESTIMATE_KEY) is True


@lru_cache(maxsize=1)
def _offline_tokenizer():
    """Load only the tokenizer bundled in the pinned Proxy wheel."""
    try:
        from tokenizers import Tokenizer

        package = find_spec("litellm")
        if package is None or package.origin is None:
            return None
        vocabulary = Path(package.origin).parent / "litellm_core_utils" / "tokenizers"
        return Tokenizer.from_file(str(vocabulary / "anthropic_tokenizer.json"))
    except Exception:
        return None


def _estimate_input(wire):
    text = json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
    tokenizer = _offline_tokenizer()
    if tokenizer is not None:
        return 4 + len(tokenizer.encode(text).ids), "litellm-bundled-tokenizer-v1"
    return 4 + (len(text.encode("utf-8")) + 2) // 3, "utf8-estimate-v1"


async def check_request(body, entry, *, request_transform):
    value = contract(entry)
    if value.get("mode") != "strict":
        fail("DIRECTOR_TOKEN_COUNTER_UNVERIFIED")
    base, wire = _prepare_request(body, entry, value, request_transform)
    estimated = _estimates_context(body)
    reserve = value["reserved_output_tokens"]
    if estimated:
        count, counter_version = _estimate_input(wire)
        max_tokens = reserve
    else:
        count, max_tokens = await _count_rendered_input(base, wire, entry, value)
        counter_version = VERSION
    margin = max(128, (count + 4) // 5) if estimated else 0
    if (count + margin + reserve > value["context_window_tokens"]
            or (value.get("max_input_tokens") is not None
                and count + margin > value["max_input_tokens"])):
        fail("DIRECTOR_TOKEN_CONTEXT_LIMIT", input_tokens=count + margin)
    if max_tokens != reserve:
        fail("DIRECTOR_CONTEXT_CONTRACT_STALE", 409)
    receipt = {
        "counting_mode": "estimated" if estimated else "exact", "contract_hash": digest(value),
        "request_hash": request_hash(body), "input_tokens": count,
        "reserved_output_tokens": reserve, "context_window_tokens": value["context_window_tokens"],
        "counter_version": counter_version,
    }
    now = time.monotonic()
    for key, (_, expiry) in list(_proofs.items()):
        if expiry < now:
            _proofs.pop(key, None)
    if len(_proofs) >= 1024:
        fail("DIRECTOR_TOKEN_COUNT_UNAVAILABLE", 503)
    proof = secrets.token_urlsafe(32)
    _proofs[proof] = (receipt, now + 60)
    return {**receipt, "proof": proof}


async def consume_proof(body, entry):
    value = contract(entry)
    if value.get("mode") != "strict":
        return
    proof = (body.get("metadata") or {}).get(PROOF_KEY)
    found = _proofs.pop(proof, None) if isinstance(proof, str) else None
    if found is None or found[1] < time.monotonic():
        fail("DIRECTOR_CONTEXT_CONTRACT_STALE", 409)
    receipt = found[0]
    # Response framing cannot change the rendered input. Accept only the fixed
    # streaming controls, then verify the original content hash as usual.
    if ("stream" in body and type(body["stream"]) is not bool) or (
        "stream_options" in body
        and (body.get("stream") is not True or body["stream_options"] != {"include_usage": True})
    ):
        fail("DIRECTOR_TOKEN_CONTENT_UNSUPPORTED")
    body = {key: item for key, item in body.items() if key not in {"stream", "stream_options"}}
    if receipt["request_hash"] != request_hash(body) or receipt["contract_hash"] != digest(value):
        fail("DIRECTOR_CONTEXT_CONTRACT_STALE", 409)
    if receipt["counting_mode"] == "estimated":
        return
    base, wire = upstream_request(body, entry, value)
    headers = {"Authorization": "Bearer " + entry["litellm_params"]["api_key"]}
    async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
        await _verify_deployment(client, base, wire, headers, value)


async def prewarm_verification(body, entry, *, request_transform):
    """Warm static facts for an authorized counting request before acquiring its lock."""
    value = contract(entry)
    if value.get("mode") != "strict" or _estimates_context(body):
        return
    params = entry["litellm_params"]
    base = str(params.get("api_base", "")).rstrip("/")
    served = str(params.get("model", ""))
    if not base.endswith("/v1") or not served.startswith("openai/"):
        # Malformed deployments keep their canonical failure from the locked path.
        return
    wire = {"model": served.removeprefix("openai/")}
    key = _verification_key(base, wire, value)
    if _is_verified(key, time.monotonic()):
        return
    base, wire = _prepare_request(body, entry, value, request_transform)
    headers = {"Authorization": "Bearer " + params["api_key"]}
    async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
        await _verify_deployment(client, base, wire, headers, value)
