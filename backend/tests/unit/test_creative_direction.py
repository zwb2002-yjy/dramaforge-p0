"""Project creative direction: explicit note with profile-version CAS (I7)."""

from __future__ import annotations

from uuid import uuid4

from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _project(client: TestClient) -> str:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"direction-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Direction Owner",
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
            "name": "Direction Project",
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code in {200, 201}, created.text
    return str(created.json()["id"])


def test_direction_starts_empty_and_saves_with_cas(client: TestClient) -> None:
    project_id = _project(client)
    read = client.get(f"/api/v1/projects/{project_id}/creative-direction")
    assert read.status_code == 200, read.text
    assert read.json() == {"profile_version": 1, "direction": "", "comparison": None}

    saved = client.post(
        f"/api/v1/projects/{project_id}/creative-direction",
        json={
            "expected_profile_version": 1,
            "direction": "  明代江南，克制含蓄，避免奇观化。  ",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "profile_version": 2,
        "direction": "明代江南，克制含蓄，避免奇观化。",
        "comparison": None,
    }
    reread = client.get(f"/api/v1/projects/{project_id}/creative-direction")
    assert reread.json()["direction"] == "明代江南，克制含蓄，避免奇观化。"

    stale = client.post(
        f"/api/v1/projects/{project_id}/creative-direction",
        json={"expected_profile_version": 1, "direction": "另一个方向"},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["details"]["code"] == "CREATIVE_PROFILE_VERSION_CONFLICT"

    cleared = client.post(
        f"/api/v1/projects/{project_id}/creative-direction",
        json={"expected_profile_version": 2, "direction": ""},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert cleared.status_code == 200
    assert cleared.json() == {"profile_version": 3, "direction": "", "comparison": None}
    assert client.get(f"/api/v1/projects/{project_id}/creative-direction").json() == cleared.json()


def test_only_explicitly_saved_comparison_round_trips_without_changing_script(client):
    project_id = _project(client)
    root = f"/api/v1/projects/{project_id}"
    path = root + "/creative-direction"
    headers = {CSRF_HEADER: _csrf(client)}
    options = [
        {
            "direction": "从工匠视角记录搭灯",
            "reason": "按工序组织镜头",
            "cultural_basis": "合成工序笔记",
        },
        {
            "direction": "以归乡的孩子观察灯市",
            "reason": "以同行人物串起街区",
            "cultural_basis": "人物为虚构，现场布置待核实",
        },
    ]
    script = client.get(root + "/script").json()

    def write(options, index, version=1, **source):
        return client.post(path, headers=headers, json={
            "expected_profile_version": version, "direction": "孩子视角，最后回到桥头。",
            "comparison": {"options": options, "selected_index": index, **source},
        })

    for bad, idx in [([options[0]], 0), ([options[0], options[0]], 1), (options, 2),
                     ([options[0], {**options[1], "reason": "  "}], 1)]:
        assert write(bad, idx).status_code == 422
    assert client.get(path).json()["comparison"] is None
    assert write(options, 1, source_message_id=str(uuid4())).status_code == 404
    saved = write(options, 1)
    assert saved.status_code == 200, saved.text
    assert saved.json()["comparison"] == {
        "options": options, "selected_index": 1, "source_message_id": None
    }
    assert write(options, 0).status_code == 409
    assert client.get(path).json() == saved.json()
    assert write(
        options, 1, version=2,
        rejections=[{"index": 1, "forbidden_phrases": ["必去打卡"]}],
    ).status_code == 422
    rejection = [{"index": 0, "forbidden_phrases": ["必去打卡"]}]
    with_rejection = write(options, 1, version=2, rejections=rejection)
    assert with_rejection.status_code == 200, with_rejection.text
    assert client.get(path).json()["comparison"]["rejections"] == rejection
    assert client.get(root + "/script").json() == script
