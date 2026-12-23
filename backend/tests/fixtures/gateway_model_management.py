"""Synthetic LiteLLM management transport and model setup."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
from app.access.models import User, Workspace
from app.config import Settings
from app.providers.litellm_gateway.management import (
    GatewayManagementClient,
    GatewayModelWrite,
)
from app.providers.litellm_gateway.management_service import GatewayModelService
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession


class ProxyFixture:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.creates = 0
        self.updates = 0
        self.timeout_without_write = False

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer restricted-model-admin"
        if request.method == "GET":
            identifier = request.url.params["litellm_model_id"]
            row = self.rows.get(identifier)
            if row is None:
                return httpx.Response(
                    400,
                    json={
                        "detail": {"error": f"Model id = {identifier} not found on litellm proxy"}
                    },
                )
            return httpx.Response(200, json={"data": [row]})
        body = json.loads(request.content)
        if request.url.path == "/model/new":
            self.creates += 1
            if self.timeout_without_write:
                raise httpx.ReadTimeout("synthetic response loss", request=request)
            self.rows[body["model_info"]["id"]] = body
        elif request.method == "PATCH" and request.url.path.endswith("/update"):
            self.updates += 1
            row = self.rows[body["model_info"]["id"]]
            row["model_info"].update(body["model_info"])
            row["litellm_params"].update(body["litellm_params"])
        else:
            raise AssertionError("unexpected management endpoint")
        return httpx.Response(200, json={"ok": True})


async def fixture(
    session: AsyncSession,
) -> tuple[User, Workspace, Settings, ProxyFixture, GatewayModelService]:
    user = User(
        email=f"gateway-{uuid4().hex}@example.test", display_name="Owner", password_hash="fixture"
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name="Gateway fixture")
    session.add(workspace)
    await session.flush()
    settings = Settings(
        _env_file=None,
        litellm_gateway_url="http://proxy.internal:4000",
        litellm_api_key="restricted-data-key",
        litellm_model_admin_key="restricted-model-admin",
        byok_fernet_key=Fernet.generate_key().decode(),
        byok_keyring="",
        session_secret="fixture-management-fingerprint-secret",
    )
    proxy = ProxyFixture()
    client = GatewayManagementClient(settings, transport=httpx.MockTransport(proxy.handle))
    return (
        user,
        workspace,
        settings,
        proxy,
        GatewayModelService(session, settings=settings, client=client),
    )


def model() -> GatewayModelWrite:
    return GatewayModelWrite(
        request_id=uuid4(),
        display_name="Local text model",
        base_url="https://upstream.example/v1",
        model_id="physical-chat",
        api_key="upstream-secret-only-for-proxy",
    )
