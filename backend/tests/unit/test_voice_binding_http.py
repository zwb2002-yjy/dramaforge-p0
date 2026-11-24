"""Owner settings can bind a real speech protocol without a speech request."""

from app.providers.catalog_sync import sync_model_catalog
from test_model_profiles_api import _create_project, _csrf, _register, _run_create
from test_model_profiles_api import api as api


def test_workspace_speech_connection_binding_and_project_default(api):
    client, factory = api
    workspace = _register(client)
    project = _create_project(client, workspace)

    async def seed_catalog():
        async with factory() as session:
            await sync_model_catalog(session, apply=True)
            await session.commit()

    _run_create(seed_catalog())
    plugin = next(
        row
        for row in client.get("/api/v1/provider-plugins").json()
        if row["protocol_profile"] == "openai_speech_v1"
    )
    (contract,) = plugin["models"]
    assert contract["media_type"] == "voice"
    root = f"/api/v1/workspaces/{workspace}"

    def headers():
        return {"X-CSRF-Token": _csrf(client)}

    created = client.post(
        root + "/provider-connections",
        headers=headers(),
        json={
            "provider_type": plugin["provider_type"],
            "protocol_profile": plugin["protocol_profile"],
            "display_name": "Studio speech",
            "base_url": "https://speech.example/v1",
            "api_key": "synthetic-key",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["base_url"] == "https://speech.example"
    endpoint = root + "/provider-connections/" + created.json()["id"] + "/model-bindings"
    binding = client.post(
        endpoint,
        headers=headers(),
        json={
            "media_type": "voice",
            "purpose": "voice",
            "model_id": "studio-voice",
            "capability_contract_id": contract["catalog_entry_id"],
        },
    )
    assert binding.status_code == 201, binding.text
    assert not binding.json()["account_verified"]
    options = client.get(root + "/model-bindings?media_type=voice").json()
    assert [(row["id"], row["connection_name"]) for row in options] == [
        (binding.json()["id"], "Studio speech")
    ]
    profile = client.put(
        f"/api/v1/projects/{project}/model-profile", headers=headers(), json={"bindings": {}}
    )
    assert profile.status_code == 200, profile.text
    endpoint = root + "/model-profiles/" + profile.json()["id"] + "/media-config"
    saved = client.put(
        endpoint,
        headers=headers(),
        json={
            "expected_version": profile.json()["version"],
            "voice_model_binding_id": binding.json()["id"],
            "voice_options": {"voice_id": "story-teller"},
        },
    )
    assert saved.status_code == 200, saved.text
    assert client.get(endpoint).json()["voice_model_binding_id"] == binding.json()["id"]
