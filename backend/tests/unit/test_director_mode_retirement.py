from uuid import uuid4

import pytest
from app.director.text_transport import DirectorTextRuntimeAdapter
from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient


def _registration(client: TestClient) -> tuple[dict[str, str], dict[str, str]]:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"director-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Director retirement",
        },
    )
    assert response.status_code == 201, response.text
    csrf = client.get("/api/v1/auth/csrf").json()["csrf_token"]
    workspace_id = client.get("/api/v1/workspaces").json()[0]["id"]
    client.headers["X-Workspace-Id"] = workspace_id
    return {CSRF_HEADER: csrf}, {
        "workspace_id": workspace_id,
        "work_type": "single_comic",
        "name": "Institution project",
        "aspect_ratio": "9:16",
    }


@pytest.mark.parametrize("mode", ["AUTO", "ASSIST", "MANUAL"])
def test_project_creation_rejects_retired_director_mode(client: TestClient, mode: str) -> None:
    headers, body = _registration(client)
    response = client.post(
        "/api/v1/projects", json={**body, "director_autonomy": mode}, headers=headers,
    )
    assert response.status_code == 422, response.text
    assert client.get(f"/api/v1/workspaces/{body['workspace_id']}/projects").json() == []


def test_retired_routes_and_missing_user_instructions_cannot_start_model_work(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(*args, **kwargs):
        raise AssertionError("Request without an explicit active entry reached the model")

    monkeypatch.setattr(DirectorTextRuntimeAdapter, "generate_structured", forbidden)
    headers, body = _registration(client)
    response = client.post("/api/v1/projects", json=body, headers=headers)
    assert response.status_code == 201, response.text
    project = response.json()
    base = f"/api/v1/projects/{project['id']}"
    shot_id = str(uuid4())
    shot_path = f"{base}/director/shots/{shot_id}"
    editing_path = f"{base}/edit-sessions/{uuid4()}"

    retired_patch = client.patch(
        f"{base}/creative-profile", headers=headers,
        json={"expected_version": 1, "director_autonomy": "AUTO"},
    )
    assert retired_patch.status_code == 404, retired_patch.text
    shot_request = {
        "scene_id": str(uuid4()), "shot_id": shot_id,
        "expected_shot_version": 1, "request_key": "shot:missing-instruction",
    }
    editing_request = {
        "expected_session_version": 1, "request_key": "editing:missing-instruction",
    }
    for path, request, code in (
        (f"{shot_path}/recommendation", shot_request, 404),
        (f"{editing_path}/director-proactive-suggestion", editing_request, 404),
        (f"{shot_path}/suggestion", shot_request, 422),
        (f"{editing_path}/director-suggestion", editing_request, 422),
    ):
        response = client.post(path, headers=headers, json=request)
        assert response.status_code == code, response.text

    profile = client.get(base).json()["creative_profile"]
    assert "director_autonomy" not in profile
    assert profile["version"] == project["creative_profile"]["version"]
    assert client.get(f"{base}/director/turns").json() == []
