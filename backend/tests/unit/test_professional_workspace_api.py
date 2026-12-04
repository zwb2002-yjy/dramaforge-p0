"""Professional workspace asset, experiment, review, and OpenCut contracts."""

from __future__ import annotations

from uuid import uuid4

from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _project(client: TestClient) -> tuple[str, str]:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"professional-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Professional Owner",
        },
    )
    assert registered.status_code in {200, 201}, registered.text
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    created = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": "Professional Project",
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code in {200, 201}, created.text
    return workspace_id, str(created.json()["id"])


def _shot(client: TestClient, project_id: str) -> str:
    imported = client.post(
        f"/api/v1/projects/{project_id}/scripts/import",
        json={
            "filename": "professional.md",
            "text": (
                "# Episode 1 - Demo\n\n## Scene 1 - Studio / day\nBeat.\n\n"
                "### Shot 1 - medium\nVisual: actor turns toward camera\n"
                "Dialogue: Hello\nCamera: static\n"
            ),
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert imported.status_code == 200, imported.text
    return str(imported.json()["shot_ids"][0])


def test_professional_assets_are_versioned(client: TestClient) -> None:
    _, project_id = _project(client)
    created = client.post(
        f"/api/v1/projects/{project_id}/assets",
        json={
            "kind": "costume",
            "name": "Black coat",
            "description": "Formal line costume",
            "metadata": {"fabric": "wool"},
            "status": "active",
            "tags": ["night", "lead"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    asset = created.json()
    assert asset["version"] == 1
    assert asset["tags"] == ["night", "lead"]
    updated = client.patch(
        f"/api/v1/projects/{project_id}/assets/{asset['id']}",
        json={
            "expected_version": 1,
            "kind": "costume",
            "name": "Black rain coat",
            "description": "Locked official costume",
            "metadata": {"fabric": "waterproof"},
            "status": "active",
            "tags": ["night", "lead", "rain"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    versions = client.get(f"/api/v1/projects/{project_id}/assets/{asset['id']}/versions")
    version_rows = versions.json()
    assert [item["version_number"] for item in version_rows] == [2, 1]
    assert [item["status"] for item in version_rows] == ["formal", "historical"]
    card = client.get(f"/api/v1/projects/{project_id}/assets/{asset['id']}/card").json()
    assert card["current_version_id"] == version_rows[0]["id"]
    assert card["current_version_status"] == "formal"

    archived = client.post(
        f"/api/v1/projects/{project_id}/assets",
        json={"kind": "prop", "name": "Legacy", "status": "archived"},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert archived.status_code == 422


def test_annotation_and_opencut_manifest(client: TestClient) -> None:
    _, project_id = _project(client)
    shot_id = _shot(client, project_id)
    annotation = client.post(
        f"/api/v1/projects/{project_id}/shots/{shot_id}/annotations",
        json={
            "time_start": "1.250",
            "time_end": "2.500",
            "note": "Face drifts during the turn",
            "severity": "blocker",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert annotation.status_code == 201, annotation.text
    listed = client.get(f"/api/v1/projects/{project_id}/shots/{shot_id}/annotations")
    assert listed.json()[0]["note"] == "Face drifts during the turn"

    manifest = client.get(f"/api/v1/projects/{project_id}/opencut-manifest")
    assert manifest.status_code == 200, manifest.text
    assert manifest.json()["official_line"] == "formal"
    assert manifest.json()["schema_version"] == "opencut-manifest-v2"
    assert {track["kind"] for track in manifest.json()["tracks"]} == {
        "video",
        "audio",
        "subtitle",
    }
    assert manifest.json()["shots"][0]["shot_id"] == shot_id


def test_review_rejects_ambiguous_image_coordinates(client: TestClient) -> None:
    _, project_id = _project(client)
    shot_id = _shot(client, project_id)
    response = client.post(
        f"/api/v1/projects/{project_id}/shots/{shot_id}/annotations",
        json={
            "target_kind": "image_region",
            "x": "0.8",
            "y": "0.8",
            "width": "0.4",
            "height": "0.4",
            "note": "out of bounds",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 409, response.text


def test_retired_shot_start_route_is_gone(client: TestClient) -> None:
    _, project_id = _project(client)
    shot_id = _shot(client, project_id)
    retired_start = client.post(
        f"/api/v1/projects/{project_id}/professional/shots/{shot_id}/start",
        json={"node_keys": []},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert retired_start.status_code == 404


def test_video_annotation_rejects_out_of_bounds_blank_or_reversed_input(client: TestClient) -> None:
    _, project_id = _project(client)
    shot_id = _shot(client, project_id)
    url = f"/api/v1/projects/{project_id}/shots/{shot_id}/annotations"
    for payload in [
        {"time_start": "999", "note": "past end"},
        {"time_start": "2", "time_end": "1", "note": "reversed"},
        {"time_start": "1", "note": "   "},
        {"time_start": "NaN", "note": "invalid"},
    ]:
        response = client.post(
            url, json={"target_kind": "video_time", **payload}, headers={CSRF_HEADER: _csrf(client)}
        )
        assert response.status_code in {409, 422}, response.text
    assert client.get(url).json() == []
    saved = client.post(
        url,
        json={"target_kind": "video_time", "time_start": "1", "note": " valid point "},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["note"] == "valid point"
    assert len(client.get(url).json()) == 1
