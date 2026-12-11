"""LiteLLM Gateway HTTP client + classified errors (spec §66–§70, F4–F7).

Separation of concerns (spec §67): the :class:`LiteLLMGatewayClient` owns ALL
HTTP to the official LiteLLM Proxy (URL join, auth header, bounded pre-send retry,
classification, model discovery cache); the V3 :class:`LiteLLMModelAdapter`
only does semantic mapping (TextGenerateRequest → OpenAI-compatible payload →
ProviderCreateResult). The adapter never opens an httpx session itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings, get_settings
from app.providers.contracts.common import TextDelta
from app.providers.contracts.text import TEXT_CONTEXT_BUDGET_ERRORS, TextContextBudgetReceipt
from app.providers.errors import ProviderError, SubmissionOutcomeUnknownError
from app.providers.litellm_gateway.errors import (
    classify_http,
    gateway_unavailable,
)
from app.providers.litellm_gateway.metadata import (
    parse_allowlisted_headers,
)
from app.providers.litellm_gateway.stream import read_chat_stream
from app.shared.errors import ValidationAppError

# Proxy retries/fallbacks are disabled. Only DF→Proxy proven pre-send failures
# may be retried once; a response never proves that upstream did not execute.
DEFAULT_TIMEOUT_S = 120.0
SHORT_TIMEOUT_S = 10.0
MODELS_CACHE_TTL_S = 300.0

# Canonical OpenAI-compatible path the proxy exposes (spec §19/§20/§21).
_CHAT_SUFFIXES = ("/v1/chat/completions", "/chat/completions")
_MODELS_SUFFIXES = ("/v1/models", "/models")


class GatewayModel(BaseModel):
    """One logical model exposed by ``GET /v1/models`` (spec §69)."""

    id: str
    object: str = "model"


class GatewayResponse(BaseModel):
    """Normalized successful gateway response (spec §70).

    ``metadata`` carries only the allowlisted cost/retry/fallback/latency/
    identity headers — never authorization material (spec §48/§121).
    """

    status_code: int
    data: dict[str, Any]
    request_id: str | None = None
    response_cost: Decimal | None = None
    attempted_retries: int | None = None
    attempted_fallbacks: int | None = None
    latency_ms: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


def normalize_chat_url(base_url: str) -> str:
    """Return the canonical ``/v1/chat/completions`` endpoint for a gateway base
    URL. Accepts an already-full endpoint or a ``/v1``-suffixed base so the repo
    never mixes path conventions (spec §20/§21)."""
    base = base_url.rstrip("/")
    for suffix in _CHAT_SUFFIXES:
        if base.endswith(suffix):
            return base
    if base.endswith("/v1"):
        return f"{base}/chat/completions"
    return f"{base}/v1/chat/completions"


def normalize_models_url(base_url: str) -> str:
    """Canonical ``/v1/models`` discovery endpoint (spec §35)."""
    base = base_url.rstrip("/")
    for suffix in _MODELS_SUFFIXES:
        if base.endswith(suffix):
            return base
    if base.endswith("/v1"):
        return f"{base}/models"
    return f"{base}/v1/models"


class LiteLLMGatewayClient:
    """HTTP client for the official LiteLLM Proxy (spec §66/§69).

    ``transport`` is injected only by tests (httpx MockTransport); production
    uses real sockets with ``trust_env=False`` so the internal
    DramaForge→Gateway hop never leaks through a host HTTP proxy (spec §27).
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._settings_override = settings
        self._transport = transport
        self._timeout_s = timeout_s or DEFAULT_TIMEOUT_S
        self._models_cache: tuple[float, list[str]] | None = None

    @property
    def _settings(self) -> Settings:
        # Read lazily so tests can flip env vars + clear the settings cache.
        return self._settings_override or get_settings()

    def _base_url(self) -> str:
        return self._settings.litellm_gateway_url.strip().rstrip("/")

    # ------------------------------------------------------------------
    # URLs / headers
    # ------------------------------------------------------------------

    def chat_url(self) -> str:
        return normalize_chat_url(self._base_url())

    def models_url(self) -> str:
        return normalize_models_url(self._base_url())

    def liveliness_url(self) -> str:
        return f"{self._base_url()}/health/liveliness"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self._settings.litellm_api_key.strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    async def embedding_configuration(self) -> dict[str, Any]:
        """Read the configured deployment identity without sending model input."""
        base = self.chat_url().removesuffix("/chat/completions").removesuffix("/v1")
        async with self._client(SHORT_TIMEOUT_S) as client:
            response = await client.get(
                f"{base}/utils/dramaforge/embedding",
                headers=self._headers(),
            )
            response.raise_for_status()
            return _json_body(response)

    async def embeddings(
        self, *, model: str, inputs: list[str], fingerprint: str,
    ) -> dict[str, Any]:
        """Send a single scoped embedding request, with no automatic replay."""
        base = self.chat_url().removesuffix("/chat/completions")
        async with self._client(SHORT_TIMEOUT_S) as client:
            response = await client.post(
                f"{base}/embeddings",
                headers={**self._headers(), "X-DramaForge-Embedding-Fingerprint": fingerprint},
                json={"model": model, "input": inputs, "encoding_format": "float"},
            )
            response.raise_for_status()
            return _json_body(response)

    def _client(self, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=timeout_s,
            transport=self._transport,
            proxy=None,
            trust_env=False,
            follow_redirects=False,
        )

    # ------------------------------------------------------------------
    # read-only surfaces
    # ------------------------------------------------------------------

    async def check_context(
        self, *, model: str, payload: dict[str, Any],
    ) -> TextContextBudgetReceipt:
        """A single read-only preflight; failure never implies generation submission."""
        root = self._base_url()
        root = root[:-3] if root.endswith("/v1") else root
        code = "DIRECTOR_TOKEN_COUNT_UNAVAILABLE"
        measured: dict[str, int] = {}
        try:
            async with self._client(60) as client:
                response = await client.post(
                    root + "/utils/dramaforge/context-check", headers=self._headers(),
                    json={**payload, "model": model},
                )
            data = response.json()
            if response.status_code == 200:
                return TextContextBudgetReceipt.model_validate(data)
            detail = data.get("detail") if isinstance(data, dict) else None
            if isinstance(detail, dict) and detail.get("code") in TEXT_CONTEXT_BUDGET_ERRORS:
                code = detail["code"]
                # A counted window rejection reports how large the request was;
                # keep that measurement so the caller can shed context in one step.
                if type(detail.get("input_tokens")) is int:
                    measured["input_tokens"] = detail["input_tokens"]
        except (httpx.HTTPError, ValueError, ValidationError):
            pass
        raise ValidationAppError(
            "模型窗口预检未通过，尚未提交生成",
            details={"code": code, "generation_submitted": False, **measured},
        )

    async def readiness(self) -> bool:
        """Liveliness probe. Never raises — callers surface ``unavailable``."""
        try:
            async with self._client(SHORT_TIMEOUT_S) as client:
                resp = await client.get(self.liveliness_url(), headers=self._headers())
            return resp.status_code < 400
        except httpx.HTTPError:
            return False

    async def list_models(self, *, force: bool = False) -> list[str]:
        """Logical aliases from ``GET /v1/models`` with a TTL cache (spec §36).

        Discovery is never per-request: the cache is refreshed only after
        ``MODELS_CACHE_TTL_S`` or an explicit ``force=True`` refresh.
        """
        now = _utc_now()
        if (
            not force
            and self._models_cache is not None
            and now - self._models_cache[0] < MODELS_CACHE_TTL_S
        ):
            return list(self._models_cache[1])
        try:
            async with self._client(SHORT_TIMEOUT_S) as client:
                resp = await client.get(self.models_url(), headers=self._headers())
        except httpx.HTTPError as exc:
            raise gateway_unavailable(
                f"cannot reach LiteLLM gateway {self._base_url() or '(unset)'}: {exc}"
            ) from exc
        if resp.status_code >= 400:
            raise _classify_response(resp)
        data = _json_body(resp)
        rows = data.get("data") if isinstance(data, dict) else None
        ids: list[str] = []
        for row in rows or []:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
                ids.append(row["id"])
        self._models_cache = (now, ids)
        return ids

    # ------------------------------------------------------------------
    # create surface
    # ------------------------------------------------------------------

    async def chat_completion(
        self,
        *,
        model: str,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        on_text_delta: TextDelta | None = None,
    ) -> GatewayResponse:
        """Submit once, with at most one retry proven before DF→Proxy send.

        Failure classification (spec §63–§65):
        - connect/connect-timeout before send       → gateway unavailable
        - read/write timeout or dropped connection  → :class:`SubmissionOutcomeUnknownError`
        - HTTP error (401/403/404/429/5xx, ...)     → :class:`ProviderError` via ``classify_http``
        """
        body = {**payload, "model": model}
        if on_text_delta is not None:
            body.update(stream=True, stream_options={"include_usage": True})
        headers = {**self._headers(), **(extra_headers or {})}
        attempt = 0
        headers_received = False

        def failure(error: ProviderError, phase: str) -> ProviderError:
            error.details = {
                **(error.details or {}),
                "df_proxy_transport_attempts": attempt + 1,
                "df_proxy_failure_phase": phase,
            }
            return error

        try:
            async with self._client(self._timeout_s) as client:
                for attempt in range(2):
                    try:
                        request = client.build_request(
                            "POST", self.chat_url(), headers=headers, json=body,
                        )
                        resp = await client.send(request, stream=True)
                        headers_received = True
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                        # Only this boundary is proven pre-send. This does not
                        # infer anything from a Proxy response about upstream.
                        if attempt:
                            raise
                try:
                    if on_text_delta is None or resp.status_code >= 400:
                        await resp.aread()
                    if resp.status_code == 408:
                        raise failure(
                            SubmissionOutcomeUnknownError(
                                "Proxy timeout may follow upstream execution",
                            ),
                            "proxy_response",
                        )
                    if resp.is_redirect:
                        raise failure(
                            gateway_unavailable(
                                "LiteLLM redirect rejected; no redirected request was sent",
                            ),
                            "proxy_response",
                        )
                    if resp.status_code >= 400:
                        raise failure(
                            _classify_response(resp), "proxy_response",
                        )
                    if on_text_delta is None:
                        data = _json_body(resp)
                    else:
                        try:
                            data = await read_chat_stream(resp, on_text_delta)
                        except (ValueError, RecursionError) as exc:
                            raise failure(
                                SubmissionOutcomeUnknownError(
                                    "LiteLLM stream ended without a complete response",
                                ),
                                "df_proxy_possible_send",
                            ) from exc
                finally:
                    await resp.aclose()
        except (httpx.ConnectTimeout, httpx.ConnectError, httpx.PoolTimeout) as exc:
            if headers_received:
                raise failure(
                    SubmissionOutcomeUnknownError("LiteLLM connection failed after headers"),
                    "df_proxy_possible_send",
                ) from exc
            raise failure(
                gateway_unavailable("LiteLLM pre-send connection failed"), "df_proxy_pre_send"
            ) from exc
        except httpx.RequestError as exc:
            raise failure(
                SubmissionOutcomeUnknownError("LiteLLM transport failed after possible submission"),
                "df_proxy_possible_send",
            ) from exc
        metadata = parse_allowlisted_headers(resp.headers)
        metadata["df_proxy_transport_attempts"] = attempt + 1
        metadata["df_proxy_failure_phase"] = None
        return GatewayResponse(
            status_code=resp.status_code,
            data=data,
            metadata=metadata,
            request_id=metadata.get("request_id"),
            response_cost=metadata.get("litellm_response_cost")
            or metadata.get("litellm_response_cost_original"),
            attempted_retries=metadata.get("litellm_attempted_retries"),
            attempted_fallbacks=metadata.get("litellm_attempted_fallbacks"),
            latency_ms=metadata.get("litellm_response_duration_ms"),
        )


def _utc_now() -> float:
    return datetime.now(UTC).timestamp()


def _json_body(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        data = {"raw_status": resp.status_code, "text": resp.text[:200]}
    return data if isinstance(data, dict) else {"raw_status": resp.status_code}


def _classify_response(resp: httpx.Response) -> ProviderError:
    data = _json_body(resp)
    error = data.get("error")
    if isinstance(error, dict):
        message = str(error.get("message") or data.get("message") or "")[:400]
        return classify_http(resp.status_code, message, code=str(error.get("code") or ""))
    return classify_http(resp.status_code, str(data.get("message") or "")[:400])
