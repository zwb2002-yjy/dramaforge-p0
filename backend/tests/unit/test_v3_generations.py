"""V3 Generation read-surface tests (spec §58).

Media generation has one product writer (workbench execution), so this file
only covers the read-only catalog: capabilities, models and model manifests.
The GenerationService domain behaviour stays covered by
tests/unit/test_v3_review_fixes.py, test_model_profile_snapshot.py and
tests/integration/test_runtime_recovery_matrix_pg.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.api.deps import settings_dep
from app.config import clear_settings_cache, get_settings
from app.main import create_app
from app.shared.base import Base
from app.shared.db import get_session
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture()
def api() -> Iterator[tuple[TestClient, Any]]:
    clear_settings_cache()
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    def _run(coro: Any) -> Any:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    async def _prepare() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    _run(_prepare())

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app = create_app(get_settings())
    app.dependency_overrides[get_session] = override_session
    with TestClient(app) as client:
        yield client, factory
    app.dependency_overrides.clear()
    _run(engine.dispose())


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _register(client: TestClient) -> str:
    client.post(
        "/api/v1/auth/register",
        json={
            "email": f"gen-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Gen Owner",
        },
    )
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    return workspace_id


class TestReadSurface:
    def test_list_capabilities(self, api: tuple[TestClient, Any]) -> None:
        client, _ = api
        _register(client)
        response = client.get("/api/v1/capabilities")
        assert response.status_code == 200
        ids = {item["id"] for item in response.json()}
        assert "image.generate" in ids
        assert "video.image_to_video" in ids
        assert "audio.tts" not in ids

    def test_list_models_by_capability(self, api: tuple[TestClient, Any]) -> None:
        client, _ = api
        _register(client)
        response = client.get("/api/v1/models", params={"capability": "image.generate"})
        assert response.status_code == 200
        models = response.json()
        assert len(models) == 4
        ids = {item["id"] for item in models}
        assert "agnes/agnes-image-2.1-flash" in ids
        assert "agnes/agnes-image-2.5-flash" in ids
        assert "volcengine/doubao-seedream-4-0-250828" in ids
        assert "minimax/image-01" in ids
        assert all(item["provider_id"] in {"agnes", "minimax", "volcengine"} for item in models)
        # Unbound catalog models are installed metadata, never workspace choices.
        assert all(item["source"] == "installed" for item in models)

    def test_process_gateway_configuration_cannot_admit_static_text_models(
        self, api: tuple[TestClient, Any]
    ) -> None:
        client, _ = api
        _register(client)
        gateway_settings = get_settings().model_copy(
            update={
                "litellm_gateway_url": "http://litellm.test",
                "litellm_api_key": "gateway-key",
            }
        )
        client.app.dependency_overrides[settings_dep] = lambda: gateway_settings
        try:
            response = client.get("/api/v1/models", params={"capability": "text.generate"})
        finally:
            client.app.dependency_overrides.pop(settings_dep, None)
        assert response.status_code == 200, response.text
        models = response.json()
        litellm = [item for item in models if item["provider_id"] == "litellm"]
        # An internal Proxy URL/key alone grants no workspace deployment
        # identity. Static aliases must not reappear as a production fallback.
        assert litellm == []

    def test_only_owned_ready_gateway_reference_is_a_text_choice(
        self, api: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx
        from app.access.models import User, Workspace
        from app.providers import workspace_credentials
        from app.providers.litellm_gateway.management import GatewayManagementClient
        from app.providers.litellm_gateway.management_service import GatewayModelService
        from cryptography.fernet import Fernet
        from tests.fixtures.gateway_model_management import ProxyFixture, model

        client, factory = api
        workspace_id = _register(client)
        settings = get_settings().model_copy(
            update={
                "litellm_gateway_url": "http://proxy.internal:4000",
                "litellm_api_key": "restricted-data-key",
                "litellm_model_admin_key": "restricted-model-admin",
                "byok_fernet_key": Fernet.generate_key().decode(),
                "byok_keyring": "",
            }
        )
        monkeypatch.setattr(workspace_credentials, "get_settings", lambda: settings)
        proxy = ProxyFixture()

        async def seed() -> str:
            from uuid import UUID

            async with factory() as session:
                workspace = await session.get(Workspace, UUID(workspace_id))
                assert workspace is not None
                owner = await session.get(User, workspace.owner_user_id)
                assert owner is not None
                management = GatewayManagementClient(
                    settings, transport=httpx.MockTransport(proxy.handle)
                )
                connection = await GatewayModelService(
                    session, settings=settings, client=management
                ).register(workspace_id=workspace.id, actor=owner, body=model())
                assert connection.gateway_ref is not None
                return f"litellm/{connection.id}/{connection.gateway_ref['alias']}"

        identity = _run(seed())
        response = client.get("/api/v1/models", params={"capability": "text.generate"})
        assert response.status_code == 200, response.text
        choices = response.json()
        assert [choice["id"] for choice in choices] == [identity]
        assert choices[0]["source"] == "workspace"
        assert choices[0]["configured"] and choices[0]["available"]
        assert proxy.creates == 1

    def test_provider_plugins_list_text_gateway_as_text_kind(
        self, api: tuple[TestClient, Any]
    ) -> None:
        client, _ = api
        _register(client)
        response = client.get("/api/v1/provider-plugins")
        assert response.status_code == 200, response.text
        kinds = {item["provider_type"]: item["kind"] for item in response.json()}
        assert kinds["litellm"] == "text"
        assert kinds["agnes"] == "media"

    def test_get_model_manifest(self, api: tuple[TestClient, Any]) -> None:
        client, _ = api
        _register(client)
        response = client.get("/api/v1/models/agnes/agnes-video-v2.0")
        assert response.status_code == 404  # Retired models are not executable registrations.
        response = client.get("/api/v1/models/minimax/MiniMax-H3")
        assert response.status_code == 200
        manifest = response.json()
        assert manifest["id"] == "minimax/MiniMax-H3"
        assert manifest["execution_mode"] == "async_poll"
        assert "video.image_to_video" in manifest["capability_specs"]

    def test_unknown_capability_rejected(self, api: tuple[TestClient, Any]) -> None:
        client, _ = api
        _register(client)
        response = client.get("/api/v1/models", params={"capability": "nope.nope"})
        assert response.status_code == 422
