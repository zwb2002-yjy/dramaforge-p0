"""Project creation conflict regressions."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.director.creative_capabilities.creative_compiler import CreativeCapabilityCompiler
from app.director.creative_capabilities.packs_library import GENRE_PROFILES, STYLE_PACKS
from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient


def test_duplicate_project_name_returns_business_conflict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    compile_count = 0
    compiled_intent = CreativeCapabilityCompiler.compile

    def count_compile(compiler, **choices):
        nonlocal compile_count
        compile_count += 1
        return compiled_intent(compiler, **choices)

    monkeypatch.setattr(CreativeCapabilityCompiler, "compile", count_compile)
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"project-conflict-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Project Conflict",
        },
    )
    assert registered.status_code == 201, registered.text

    csrf = str(client.get("/api/v1/auth/csrf").json()["csrf_token"])
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    payload = {
        "work_type": "serial_comic",
        "workspace_id": workspace_id,
        "name": "新短剧",
        "aspect_ratio": "9:16",
        "genre_key": GENRE_PROFILES[0].genre_key,
        "style_key": STYLE_PACKS[0].style_key,
    }

    created = client.post(
        "/api/v1/projects",
        json=payload,
        headers={CSRF_HEADER: csrf},
    )
    assert created.status_code == 201, created.text
    profile = created.json()["creative_profile"]
    assert profile["selected_genre"] == payload["genre_key"]
    assert profile["selected_style_ids"] == [payload["style_key"]]
    assert profile["strategy_snapshot"]["creative_capabilities"]["compiled_hash"]

    duplicate = client.post(
        "/api/v1/projects",
        json=payload,
        headers={CSRF_HEADER: csrf},
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json() == {
        "type": "https://dramaforge.local/errors/conflict",
        "title": "CONFLICT",
        "status": 409,
        "detail": "当前空间已存在同名项目，请修改项目名后重试。",
        "code": "CONFLICT",
        "details": {"code": "PROJECT_NAME_CONFLICT", "name": "新短剧"},
    }

    projects = client.get(f"/api/v1/workspaces/{workspace_id}/projects")
    assert projects.status_code == 200, projects.text
    assert [project["name"] for project in projects.json()] == ["新短剧"]
    assert projects.json()[0]["creative_profile"] == profile
    assert compile_count == 1
