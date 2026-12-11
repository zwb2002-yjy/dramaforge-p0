"""Model-profile API tests (spec §34–§37) through the real HTTP surface."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.config import clear_settings_cache, get_settings
from app.main import create_app
from app.shared.base import Base
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, Any]]:
    import httpx
    from app.providers.litellm_gateway.management import GatewayManagementClient
    from app.providers.litellm_gateway.management_service import GatewayModelService
    from cryptography.fernet import Fernet
    from tests.fixtures.gateway_model_management import ProxyFixture

    monkeypatch.setenv("LITELLM_GATEWAY_URL", "http://proxy.internal:4000")
    monkeypatch.setenv("LITELLM_API_KEY", "synthetic-internal-data-key")
    monkeypatch.setenv("LITELLM_MODEL_ADMIN_KEY", "restricted-model-admin")
    monkeypatch.setenv("BYOK_FERNET_KEY", Fernet.generate_key().decode())
    remote = ProxyFixture()
    monkeypatch.setattr(
        GatewayModelService,
        "client",
        property(
            lambda self: GatewayManagementClient(
                get_settings(), transport=httpx.MockTransport(remote.handle)
            )
        ),
    )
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


def _run_create(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _register(client: TestClient) -> str:
    client.post(
        "/api/v1/auth/register",
        json={
            "email": f"mp-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "MP Owner",
        },
    )
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    return workspace_id


def _managed_text(client: TestClient, workspace_id: str) -> str:
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/provider-connections/gateway",
        json={
            "request_id": str(uuid4()),
            "display_name": "Profile text",
            "base_url": "https://physical.example/v1",
            "model_id": "profile-chat",
            "api_key": "synthetic-upstream",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 201, response.text
    row = response.json()
    return f"litellm/{row['id']}/{row['gateway_ref']['alias']}"


def _create_project(client: TestClient, workspace_id: str) -> str:
    project = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": "MPProject",
            "aspect_ratio": "9:16",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert project.status_code in (200, 201), project.text
    return str(project.json()["id"])


def test_model_slots_api(api: tuple[TestClient, Any]) -> None:
    client, _ = api
    workspace_id = _register(client)
    assert workspace_id
    slots = client.get("/api/v1/model-slots")
    assert slots.status_code == 200, slots.text
    ids = [s["id"] for s in slots.json()]
    assert "planning.brief" in ids
    assert "planning.script" in ids
    assert set(ids) == {"planning.brief", "planning.script", "planning.storyboard"}
    script = next(s for s in slots.json() if s["id"] == "planning.script")
    assert script["capabilities"] == ["text.generate"]


def test_workspace_text_profile_rejects_retired_writes_and_remains_configurable(
    api: tuple[TestClient, Any],
) -> None:
    client, _ = api
    workspace_id = _register(client)
    text_id = _managed_text(client, workspace_id)
    created = client.post(
        f"/api/v1/workspaces/{workspace_id}/model-profiles",
        json={
            "name": "默认方案",
            "bindings": {"planning.script": {"model_id": text_id}},
            "is_default": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["version"] == 1
    assert profile["bindings"]["planning.script"]["model_id"] == text_id

    endpoint = f"/api/v1/workspaces/{workspace_id}/model-profiles/{profile['id']}"
    headers = {CSRF_HEADER: _csrf(client)}
    assert client.post(f"{endpoint}/simple-mode", json={}, headers=headers).status_code == 404
    assert client.put(f"{endpoint}/media-config", json={}, headers=headers).status_code == 404
    retired_slot = client.put(
        endpoint, headers=headers, json={"bindings": {"visual.keyframe": {"model_id": "image"}}}
    )
    assert retired_slot.status_code == 422
    assert retired_slot.json()["details"]["code"] == "MODEL_PROFILE_MEDIA_SLOT_RETIRED"
    saved = client.put(
        endpoint,
        json={
            "bindings": {
                "planning.brief": {"model_id": text_id},
                "planning.script": {"model_id": text_id},
            },
            "expected_version": 1,
        },
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    updated = saved.json()
    assert updated["version"] == 2
    assert updated["bindings"]["planning.brief"]["model_id"] == text_id
    assert updated["bindings"]["planning.script"]["model_id"] == text_id

    # version conflict
    conflict = client.put(
        f"/api/v1/workspaces/{workspace_id}/model-profiles/{profile['id']}",
        json={"name": "改名", "expected_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["details"]["code"] == "MODEL_PROFILE_VERSION_CONFLICT"


def test_workspace_profile_path_must_match_selected_workspace(
    api: tuple[TestClient, Any],
) -> None:
    client, _ = api
    workspace_id = _register(client)
    other = client.post(
        "/api/v1/workspaces",
        json={"name": "Other workspace"},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert other.status_code == 201, other.text
    response = client.get(
        f"/api/v1/workspaces/{other.json()['id']}/model-profiles",
        headers={"X-Workspace-Id": workspace_id},
    )
    assert response.status_code == 404, response.text


def test_editing_planning_preserves_read_only_historical_slots_and_metadata(api):
    from app.access.models import Project, User
    from app.providers.model_profiles.orm import ProductionModelProfile
    from sqlalchemy import select

    client, factory = api
    workspace_id = _register(client)
    text_id = _managed_text(client, workspace_id)
    project_id = _create_project(client, workspace_id)
    text_binding = {
        "model_id": text_id,
        "enabled": False,
        "native_options": {"extension": {"enabled": False, "count": 0, "tags": ["keep"]}},
    }

    async def seed_profile():
        async with factory() as session:
            user = (await session.scalars(select(User))).one()
            project = await session.get(Project, UUID(project_id))
            profile = ProductionModelProfile(
                workspace_id=project.workspace_id, project_id=project.id,
                name="Keep existing project name", version=8, is_default=False,
                bindings={
                    "planning.script": text_binding,
                    "visual.keyframe": {"model_id": "binding:old-image", "enabled": True},
                    "video.shot": {"model_id": "binding:old-video", "enabled": True},
                },
                created_by=user.id, updated_by=user.id,
            )
            session.add(profile)
            await session.commit()
            return profile.id

    profile_id = _run_create(seed_profile())
    response = client.put(
        f"/api/v1/projects/{project_id}/model-profile",
        json={"expected_version": 8, "bindings": {"planning.script": text_binding}},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 200, response.text

    async def verify_saved():
        async with factory() as session:
            saved = await session.get(ProductionModelProfile, profile_id)
            assert saved.bindings["planning.script"] == text_binding
            assert saved.bindings["visual.keyframe"]["model_id"] == "binding:old-image"
            assert saved.bindings["video.shot"]["model_id"] == "binding:old-video"
            assert saved.name == "Keep existing project name"
            assert saved.is_default is False
            assert saved.project_id == UUID(project_id)
            assert saved.version == 9

    _run_create(verify_saved())


def test_workspace_profile_validation_rejects_capability_mismatch(
    api: tuple[TestClient, Any],
) -> None:
    client, _ = api
    workspace_id = _register(client)
    # video model bound to a text slot → reject at save time (spec §121)
    created = client.post(
        f"/api/v1/workspaces/{workspace_id}/model-profiles",
        json={
            "name": "错误方案",
            "bindings": {"planning.script": {"model_id": "minimax/MiniMax-H3"}},
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 422, created.text
    assert created.json()["details"]["code"] == "MODEL_PROFILE_CAPABILITY_MISMATCH"


def test_effective_bindings_and_generation_slot_resolution(
    api: tuple[TestClient, Any],
) -> None:
    client, factory = api
    workspace_id = _register(client)
    text_id = _managed_text(client, workspace_id)
    project_id = _create_project(client, workspace_id)
    client.post(
        f"/api/v1/workspaces/{workspace_id}/model-profiles",
        json={
            "name": "默认方案",
            "bindings": {"planning.script": {"model_id": text_id}},
            "is_default": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )

    effective = client.get(f"/api/v1/projects/{project_id}/model-bindings/effective")
    assert effective.status_code == 200, effective.text
    keyframe = next(b for b in effective.json() if b["slot"] == "planning.script")
    assert keyframe["model_id"] == text_id
    assert keyframe["source"] == "workspace_profile"

    # A logical profile selection is not yet an executable provider binding.
    # The production preflight uses the concrete resolver and reports that
    # difference before the first paid action is attempted.
    preflight = client.get(f"/api/v1/projects/{project_id}/execution-models/preflight")
    assert preflight.status_code == 200, preflight.text
    keyframe_execution = next(
        stage for stage in preflight.json()["stages"] if stage["stage"] == "image_keyframe"
    )
    assert keyframe_execution["ready"] is False
    assert keyframe_execution["requested_model_id"] is None
    assert keyframe_execution["resolved_model_id"] is None
    assert keyframe_execution["reason"] == "MODEL_BINDING_MISSING"

    # Standalone image.generate without model_id resolves the visual.keyframe


def test_execution_preflight_requires_immutable_connection_revision(
    api: tuple[TestClient, Any],
) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _create_project(client, workspace_id)

    async def _seed_without_revision() -> None:
        from app.access.models import Project, User
        from app.providers.models import ProviderConnectionRevision
        from model_infra_fixture import seed_model_infra
        from sqlalchemy import delete, select

        async with factory() as session:
            user = (await session.execute(select(User).limit(1))).scalar_one()
            project = await session.get(Project, UUID(project_id))
            assert project is not None
            await seed_model_infra(session, project=project, user=user)
            await session.execute(delete(ProviderConnectionRevision))
            await session.commit()

    _run_create(_seed_without_revision())
    response = client.get(f"/api/v1/projects/{project_id}/execution-models/preflight")
    assert response.status_code == 200, response.text
    assert response.json()["ready"] is False
    assert {stage["reason"] for stage in response.json()["stages"]} == {
        "PROVIDER_CONNECTION_REVISION_MISSING"
    }


def test_effective_text_preview_and_project_media_keep_distinct_identities(
    api: tuple[TestClient, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from app.access.models import Project, User
    from app.config import get_settings
    from app.providers.litellm_gateway.management import GatewayManagementClient, GatewayModelWrite
    from app.providers.litellm_gateway.management_service import GatewayModelService
    from app.providers.models import ProviderModelBinding
    from cryptography.fernet import Fernet
    from model_infra_fixture import seed_model_infra
    from sqlalchemy import select
    from tests.fixtures.gateway_model_management import ProxyFixture

    monkeypatch.setenv("BYOK_PRIMARY_KEY_VERSION", "v1")
    monkeypatch.setenv("BYOK_KEYRING", f"v1:{Fernet.generate_key().decode('ascii')}")
    monkeypatch.setenv("LITELLM_GATEWAY_URL", "http://proxy.internal:4000")
    monkeypatch.setenv("LITELLM_API_KEY", "synthetic-internal-data-key")
    monkeypatch.setenv("LITELLM_MODEL_ADMIN_KEY", "restricted-model-admin")
    clear_settings_cache()
    client, factory = api
    workspace_id = _register(client)
    project_id = _create_project(client, workspace_id)
    requests: list[str] = []

    async def catalog(_client: httpx.AsyncClient, url: str, **kwargs: Any) -> httpx.Response:
        requests.append(url)
        return httpx.Response(200, json={"data": [{"id": "preview-chat"}]})

    monkeypatch.setattr(httpx.AsyncClient, "get", catalog)

    async def seed() -> dict:
        async with factory() as session:
            user = (await session.scalars(select(User))).one()
            project = await session.get(Project, UUID(project_id))
            assert project is not None
            await seed_model_infra(session, project=project, user=user)
            media = list(await session.scalars(select(ProviderModelBinding)))
            selections = {
                item.media_type: {"model_binding_id": str(item.id)}
                for item in media
            }
            service = GatewayModelService(
                session,
                client=GatewayManagementClient(
                    get_settings(), transport=httpx.MockTransport(ProxyFixture().handle)
                ),
            )
            connection = await service.register(
                workspace_id=project.workspace_id,
                actor=user,
                body=GatewayModelWrite(
                    request_id=uuid4(),
                    display_name="Preview text",
                    api_key="test-only-upstream-key",
                    model_id="preview-chat",
                    base_url="https://preview.example.test/v1",
                ),
            )
            text = {"planning.script": {
                "model_id": f"litellm/{connection.id}/{connection.gateway_ref['alias']}"
            }}
            await session.commit()
            return {"bindings": text, "media": selections}

    choices = _run_create(seed())
    bindings = choices["bindings"]
    saved = client.put(
        f"/api/v1/projects/{project_id}/model-profile",
        json={**choices, "expected_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["media"]["image"]["status"] == "configured"
    assert (
        saved.json()["media"]["video"]["model_binding_id"]
        == choices["media"]["video"]["model_binding_id"]
    )
    request_count = len(requests)
    response = client.get(f"/api/v1/projects/{project_id}/model-bindings/effective")
    assert response.status_code == 200, response.text
    effective = {item["slot"]: item for item in response.json()}
    assert effective.keys() == bindings.keys()
    for slot, binding in bindings.items():
        assert effective[slot]["model_id"] == binding["model_id"]
        assert effective[slot]["source"] == "project_profile"
        assert effective[slot]["profile_id"] == saved.json()["id"]
        assert effective[slot]["profile_version"] == saved.json()["version"]
    assert len(requests) == request_count  # Preview never probes a Provider.


def test_text_video_preflight_rejects_an_i2v_only_binding(api: tuple[TestClient, Any]) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _create_project(client, workspace_id)

    async def _seed_i2v() -> None:
        from app.access.models import Project, User
        from model_infra_fixture import seed_model_infra
        from sqlalchemy import select

        async with factory() as session:
            user = (await session.execute(select(User).limit(1))).scalar_one()
            project = await session.get(Project, UUID(project_id))
            assert project is not None
            await seed_model_infra(session, project=project, user=user)
            await session.commit()

    _run_create(_seed_i2v())
    response = client.get(
        f"/api/v1/projects/{project_id}/execution-models/preflight?video_mode=text_to_video"
    )
    assert response.status_code == 200
    video = next(stage for stage in response.json()["stages"] if stage["stage"] == "video")
    assert video["ready"] is False
    assert video["reason"] == "MODEL_CAPABILITY_UNSUPPORTED"


def test_batch_preview_and_todo_fail_closed_before_dispatch(
    api: tuple[TestClient, Any],
) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _create_project(client, workspace_id)

    async def _seed_shot() -> tuple[str, str, str]:
        from app.assets.models import Episode, Scene, Shot
        from app.execution.models import Artifact

        async with factory() as session:
            episode = Episode(
                project_id=UUID(project_id), episode_number=1, title="E1", synopsis=""
            )
            session.add(episode)
            await session.flush()
            scene = Scene(
                episode_id=episode.id,
                scene_number=1,
                location_name="Studio",
                time_of_day="day",
                synopsis="",
            )
            session.add(scene)
            await session.flush()
            shot = Shot(
                project_id=UUID(project_id),
                scene_id=scene.id,
                shot_number=1,
                visual_description="Lead enters the room",
                image_prompt="cinematic entrance",
            )
            keyframe = Artifact(
                project_id=UUID(project_id),
                artifact_type="image",
                storage_state="available",
                object_key=f"test/{project_id}/formal-keyframe.png",
                content_hash="b" * 64,
                mime_type="image/png",
            )
            session.add_all([shot, keyframe])
            await session.flush()
            finished = Shot(
                project_id=UUID(project_id),
                scene_id=scene.id,
                shot_number=2,
                visual_description="Lead sits down",
                image_prompt="quiet close-up",
                formal_keyframe_artifact_id=keyframe.id,
            )
            session.add(finished)
            await session.commit()
            return str(scene.id), str(shot.id), str(finished.id)

    scene_id, shot_id, finished_id = _run_create(_seed_shot())
    preview = client.get(
        f"/api/v1/projects/{project_id}/batch-production/preview",
        params={"stage": "image_keyframe", "scene_id": scene_id},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert (body["ready_count"], body["skipped_count"], body["blocked_count"]) == (0, 1, 1)
    by_shot = {item["shot_id"]: item for item in body["items"]}
    assert by_shot[shot_id]["disposition"] == "blocked"
    assert by_shot[shot_id]["reason"] == "MODEL_BINDING_MISSING"
    # "补齐" never regenerates a shot that already has the stage's formal output.
    assert by_shot[finished_id]["disposition"] == "skipped"
    assert by_shot[finished_id]["reason"] == "ALREADY_FORMAL"
    assert "max_cost_per_call" not in body and "currency" not in body

    video_preview = client.get(
        f"/api/v1/projects/{project_id}/batch-production/preview",
        params={"stage": "video", "scene_id": scene_id},
    )
    assert video_preview.status_code == 200, video_preview.text
    video_items = {item["shot_id"]: item for item in video_preview.json()["items"]}
    assert video_items[shot_id]["disposition"] == "skipped"
    assert video_items[shot_id]["reason"] == "FORMAL_KEYFRAME_REQUIRED"
    assert video_items[finished_id]["disposition"] == "blocked"

    todos = client.get(f"/api/v1/projects/{project_id}/production-todos")
    assert todos.status_code == 200, todos.text
    assert todos.json()["counts"]["not_generated"] == 2
    assert todos.json()["items"][0] == {
        "shot_id": shot_id,
        "scene_id": scene_id,
        "shot_number": 1,
        "category": "not_generated",
        "stage": "image_keyframe",
        "detail": "NO_CANDIDATE",
        "artifact_id": None,
    }


def test_batch_dispatch_contract_bounds_operation_count_without_money() -> None:
    from app.api.v1.production import BatchProductionDispatchBody
    from pydantic import ValidationError

    common = {
        "stage": "image_keyframe",
        "preview_fingerprint": "a" * 64,
        "batch_key": "batch:keyframes",
        "owner_authorized": True,
    }
    with pytest.raises(ValidationError):
        BatchProductionDispatchBody(**common, max_provider_calls=0)
    with pytest.raises(ValidationError):
        BatchProductionDispatchBody(**{**common, "owner_authorized": False}, max_provider_calls=2)
    accepted = BatchProductionDispatchBody(**common, max_provider_calls=2)
    assert accepted.max_provider_calls == 2
    assert "max_cost_per_call" not in BatchProductionDispatchBody.model_fields
    assert "currency" not in BatchProductionDispatchBody.model_fields


def test_project_profile_snapshot_on_first_write(api: tuple[TestClient, Any]) -> None:
    from app.providers.model_profiles.orm import ProductionModelProfile

    client, factory = api
    workspace_id = _register(client)
    text_id = _managed_text(client, workspace_id)
    project_id = _create_project(client, workspace_id)
    workspace_profile = client.post(
        f"/api/v1/workspaces/{workspace_id}/model-profiles",
        json={
            "name": "默认方案",
            "bindings": {"planning.script": {"model_id": text_id}},
            "is_default": True,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert workspace_profile.status_code == 201, workspace_profile.text

    async def seed_old_workspace_slot():
        async with factory() as session:
            stored = await session.get(ProductionModelProfile, UUID(workspace_profile.json()["id"]))
            assert stored is not None
            stored.bindings = {**stored.bindings, "video.shot": {"model_id": "legacy-video"}}
            await session.commit()

    _run_create(seed_old_workspace_slot())
    project_endpoint = f"/api/v1/projects/{project_id}/model-profile"
    unconfigured = client.get(project_endpoint)
    assert unconfigured.status_code == 200
    assert unconfigured.json()["version"] == 0
    assert unconfigured.json()["initialized"] is False
    assert unconfigured.json()["media"] == {"image": None, "video": None, "voice": None}
    invalid_slot = client.put(
        project_endpoint, headers={CSRF_HEADER: _csrf(client)},
        json={"expected_version": 0, "bindings": {"video.shot": {"model_id": "old"}}},
    )
    assert invalid_slot.status_code == 422
    assert client.get(project_endpoint).json()["version"] == 0

    # First write preserves workspace text without creating a media default.
    put = client.put(
        f"/api/v1/projects/{project_id}/model-profile",
        json={"expected_version": 0, "media": {"image": None}},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert put.status_code == 200, put.text
    profile = put.json()
    assert profile["project_id"] == project_id
    assert profile["version"] == 1
    assert profile["media"] == {"image": None, "video": None, "voice": None}
    assert client.put(
        project_endpoint, headers={CSRF_HEADER: _csrf(client)},
        json={"expected_version": 0, "media": {"video": None}},
    ).status_code == 409
    workspace_profile_url = (
        f"/api/v1/workspaces/{workspace_id}/model-profiles/{profile['id']}"
    )
    assert client.get(workspace_profile_url).status_code == 404
    assert client.put(
        workspace_profile_url, headers={CSRF_HEADER: _csrf(client)}, json={"name": "wrong scope"}
    ).status_code == 404
    assert profile["bindings"]["planning.script"]["model_id"] == text_id

    got = client.get(f"/api/v1/projects/{project_id}/model-profile")
    assert got.status_code == 200, got.text
    assert got.json()["id"] == profile["id"]

    async def verify_no_media_copy():
        async with factory() as session:
            stored = await session.get(ProductionModelProfile, UUID(profile["id"]))
            assert stored is not None
            assert stored.bindings.keys() == {"planning.script"}

    _run_create(verify_no_media_copy())
