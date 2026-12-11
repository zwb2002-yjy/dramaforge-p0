"""Model candidates API: read-only, reuses the shared eligibility engine."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.config import clear_settings_cache, get_settings
from app.main import create_app
from app.providers.catalog_loader import CATALOG_MODELS, hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.models import ProviderModelBinding
from app.shared.base import Base
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.unit.model_infra_fixture import unit_video_manifest


@pytest.fixture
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


def _seed_catalog(factory: Any, model_id: str = "unit-agnes-video") -> None:
    manifest = (
        unit_video_manifest()
        if model_id == "unit-agnes-video"
        else next(m for m in CATALOG_MODELS if m["model_id"] == model_id)
    )

    async def _insert() -> None:
        async with factory() as session:
            session.add(
                ModelCatalogEntry(
                    provider_type=manifest["provider_type"],
                    protocol_profile=manifest["protocol_profile"],
                    model_id=manifest["model_id"],
                    model_revision=manifest["model_revision"],
                    display_name=manifest["display_name"],
                    media_kind=manifest["media_kind"],
                    lifecycle="active",
                    catalog_source="official_static",
                    capability_manifest_json=manifest,
                    option_schema_json=manifest.get("option_schema") or {},
                    documented_at=date.fromisoformat(manifest["documented_at"]),
                    contract_manifest_hash=hash_manifest(manifest),
                )
            )
            await session.commit()

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_insert())
    finally:
        loop.close()


def test_model_candidates_api_lists_unverified_binding_as_ineligible(
    api: tuple[TestClient, Any],
) -> None:
    client, factory = api
    keyring_key = Fernet.generate_key().decode("ascii")
    client.post(
        "/api/v1/auth/register",
        json={
            "email": f"candidates-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Candidate Owner",
        },
    )
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    _seed_catalog(factory)

    # BYOK keys for credential encryption.
    import os

    os.environ["BYOK_PRIMARY_KEY_VERSION"] = "v1"
    os.environ["BYOK_KEYRING"] = f"v1:{keyring_key}"
    clear_settings_cache()

    created = client.post(
        f"/api/v1/workspaces/{workspace_id}/provider-connections",
        json={
            "provider_type": "agnes",
            "protocol_profile": "agnes_cn_v1",
            "api_key": "agnes-secret",
            "enabled": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    connection_id = created.json()["id"]

    binding = client.post(
        f"/api/v1/workspaces/{workspace_id}/provider-connections/{connection_id}/model-bindings",
        json={
            "media_type": "video",
            "model_id": "unit-agnes-video",
            "purpose": "video",
            "enabled": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert binding.status_code == 201, binding.text
    assert binding.json()["invoke_model_value"] == "unit-agnes-video"
    assert binding.json()["account_verified"] is False

    project = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": f"candidates-{uuid4().hex[:8]}",
            "aspect_ratio": "9:16",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    response = client.get(
        f"/api/v1/projects/{project_id}/model-candidates?operation=video.generate"
    )
    assert response.status_code == 200, response.text
    candidates = response.json()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["model_id"] == "unit-agnes-video"
    assert candidate["purpose"] == "video"
    assert candidate["eligible"] is False
    codes = {issue["code"] for issue in candidate["issues"]}
    assert "MODEL_NOT_ACCOUNT_VERIFIED" in codes
    # Quality certification is reported separately and never blocks.
    assert "MODEL_QUALITY_GATE_MISSING" not in codes
    assert candidate["certified"] is False
    assert candidate["evidence"]["quality_gated"] is False


def _mark_binding_account_verified(factory: Any, model_binding_id: str) -> None:
    """Stand in for the zero-cost account probe the Owner runs in the product."""

    async def _update() -> None:
        async with factory() as session:
            binding = await session.get(ProviderModelBinding, UUID(model_binding_id))
            assert binding is not None
            binding.account_verified = True
            await session.commit()

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_update())
    finally:
        loop.close()


def test_project_provider_bindings_can_be_read_back_with_their_model_identity(
    api: tuple[TestClient, Any],
) -> None:
    """Old explicit rows remain readable while current selection uses project defaults."""
    client, factory = api
    keyring_key = Fernet.generate_key().decode("ascii")
    client.post(
        "/api/v1/auth/register",
        json={
            "email": f"bindings-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Binding Owner",
        },
    )
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    _seed_catalog(factory, model_id="agnes-image-2.1-flash")

    import os

    os.environ["BYOK_PRIMARY_KEY_VERSION"] = "v1"
    os.environ["BYOK_KEYRING"] = f"v1:{keyring_key}"
    clear_settings_cache()

    connection = client.post(
        f"/api/v1/workspaces/{workspace_id}/provider-connections",
        json={
            "provider_type": "agnes",
            "protocol_profile": "agnes_cn_v1",
            "api_key": "binding-read-secret",
            "enabled": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert connection.status_code == 201, connection.text
    connection_id = connection.json()["id"]
    model_binding = client.post(
        f"/api/v1/workspaces/{workspace_id}/provider-connections/{connection_id}/model-bindings",
        json={
            "media_type": "image",
            "model_id": "agnes-image-2.1-flash",
            "purpose": "keyframe",
            "enabled": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert model_binding.status_code == 201, model_binding.text
    model_binding_id = model_binding.json()["id"]
    _mark_binding_account_verified(factory, model_binding_id)

    project = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": "Binding read",
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    empty = client.get(f"/api/v1/projects/{project_id}/provider-bindings")
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    saved = client.put(
        f"/api/v1/projects/{project_id}/provider-bindings/keyframe",
        json={"model_binding_id": model_binding_id},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 404, saved.text

    async def seed_legacy_binding() -> None:
        from app.access.models import Project
        from app.providers.models import ProjectProviderBinding

        async with factory() as session:
            project = await session.get(Project, UUID(project_id))
            binding = await session.get(ProviderModelBinding, UUID(model_binding_id))
            assert project is not None and binding is not None
            session.add(
                ProjectProviderBinding(
                    project_id=project.id,
                    workspace_id=project.workspace_id,
                    purpose="keyframe",
                    model_binding_id=binding.id,
                    selection_strategy="explicit_binding",
                    updated_by=binding.updated_by,
                )
            )
            await session.commit()

    asyncio.run(seed_legacy_binding())
    profile_url = f"/api/v1/projects/{project_id}/model-profile"
    review = client.get(profile_url).json()
    assert review["migration_state"] == "needs_review"
    assert review["configuration_conflicts"][0]["model_binding_id"] == model_binding_id
    media = {"image": {"model_binding_id": model_binding_id}, "video": None, "voice": None}
    assert client.put(
        profile_url,
        json={"expected_version": 0, "media": media},
        headers={CSRF_HEADER: _csrf(client)},
    ).status_code == 409
    resolved = client.put(
        profile_url,
        json={
            "expected_version": 0, "media": media,
            "resolve_configuration": {"review_fingerprint": review["review_fingerprint"]},
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["media"]["image"]["model_binding_id"] == model_binding_id

    listed = client.get(f"/api/v1/projects/{project_id}/provider-bindings")
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    row = rows[0]
    assert row["purpose"] == "keyframe"
    assert row["model_binding_id"] == model_binding_id
    assert row["model_id"] == "agnes-image-2.1-flash"
    assert row["provider_type"] == "agnes"
    assert row["model_binding_enabled"] is True
    assert row["selection_strategy"] == "explicit_binding"
    assert "fallback_policy" not in row
    assert "pricing_snapshot_json" not in row


def test_model_candidates_api_requires_project_ownership(api: tuple[TestClient, Any]) -> None:
    client, _factory = api
    client.post(
        "/api/v1/auth/register",
        json={
            "email": f"candidates-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Candidate Owner",
        },
    )
    other_workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = other_workspace_id
    # A project id from another workspace must 404 under this workspace header.
    response = client.get(f"/api/v1/projects/{uuid4()}/model-candidates?operation=image.generate")
    assert response.status_code in {400, 404}
