"""Creative template registry and institutional project initialization."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, ProjectCreativeProfile, User, Workspace
from app.access.project_intent import WorkType
from app.access.projects import ProjectService
from app.api.v1.projects import _profile_read
from app.director.creative_capabilities.creative_templates import (
    CREATIVE_TEMPLATES,
    get_creative_template,
)
from app.shared.security import hash_password
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed(
    session: AsyncSession, work_type: WorkType = "serial_comic"
) -> tuple[Project, User]:
    user = User(
        email=f"template-{uuid4().hex}@example.com",
        display_name="Template",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = await ProjectService(session).create_project(
        work_type=work_type,
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        actor=user,
    )
    return project, user


def test_registry_has_three_templates_with_contract_hashes() -> None:
    assert {template.key for template in CREATIVE_TEMPLATES} == {
        "dual_character_conflict_v1",
        "single_monologue_v1",
        "free_basic_v1",
    }
    for template in CREATIVE_TEMPLATES:
        assert template.contract_hash == template.contract_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("work_type", ["animation_promo", "single_comic", "serial_comic"])
async def test_project_create_stores_uninitialized_profile_without_media_or_scenes(
    session: AsyncSession, work_type: WorkType,
) -> None:
    project, _ = await _seed(session, work_type)
    profile = await session.scalar(
        select(ProjectCreativeProfile).where(ProjectCreativeProfile.project_id == project.id)
    )
    assert profile is not None
    assert profile.created_from_template_key is None
    assert profile.template_version is None
    assert profile.template_contract_hash is None
    assert profile.asset_slot_requirements == {"required": [], "optional": []}
    assert profile.strategy_snapshot == {}

    from app.assets.models import Episode, Shot
    from app.execution.models import NodeRun
    from app.production.models import ProductionGraph

    for model in (Episode, Shot, NodeRun, ProductionGraph):
        count = await session.scalar(
            select(func.count()).select_from(model).where(model.project_id == project.id)
        )
        assert (count or 0) == 0, model.__tablename__


def test_invalid_template_key_rejected() -> None:
    from app.shared.errors import ValidationAppError

    with pytest.raises(ValidationAppError):
        get_creative_template("does-not-exist")


def test_project_api_rejects_retired_template_creation_fields(client: TestClient) -> None:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"project-template-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Project Template",
        },
    )
    assert registered.status_code == 201, registered.text
    csrf = str(client.get("/api/v1/auth/csrf").json()["csrf_token"])
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    headers = {"X-CSRF-Token": csrf}
    body = {
        "work_type": "serial_comic",
        "workspace_id": workspace_id,
        "name": "Institutional Project",
        "aspect_ratio": "9:16",
        "creative_goal": "记录地方节庆",
    }
    for field, value in {
        "start_type": "TEMPLATE", "template_key": "single_monologue_v1", "template_version": "1",
    }.items():
        rejected = client.post("/api/v1/projects", json={**body, field: value}, headers=headers)
        assert rejected.status_code == 422, rejected.text
    assert client.get(f"/api/v1/workspaces/{workspace_id}/projects").json() == []
    created = client.post("/api/v1/projects", json=body, headers=headers)
    assert created.status_code == 201, created.text
    project = created.json()
    assert project["creative_goal"] == "记录地方节庆"
    read = client.get(f"/api/v1/projects/{project['id']}")
    listing = client.get(f"/api/v1/workspaces/{workspace_id}/projects")
    assert read.json() == project
    assert listing.json() == [{
        **project, "cover_artifact_id": None, "shot_count": 0, "formal_video_count": 0,
    }]
    assert set(project["creative_profile"]).isdisjoint({
        "start_type", "created_from_template_key", "template_version", "template_contract_hash",
    })


def test_historical_template_source_stays_internal() -> None:
    template = get_creative_template("dual_character_conflict_v1")
    assert template is not None
    profile = ProjectCreativeProfile(
        id=uuid4(), project_id=uuid4(), version=1, start_type="TEMPLATE",
        created_from_template_key=template.key, template_version=template.version,
        template_contract_hash=template.contract_hash,
        strategy_snapshot={**template.model_dump(mode="json"), "creative_direction": "地方节庆"},
    )
    public = _profile_read(profile).model_dump()
    assert public["strategy_snapshot"] == {"creative_direction": "地方节庆"}
    assert profile.strategy_snapshot["key"] == template.key
    assert profile.template_contract_hash == template.contract_hash


@pytest.mark.asyncio
async def test_explicit_project_choices_compile_once_without_media(session: AsyncSession) -> None:
    from app.director.creative_capabilities.packs_library import GENRE_PROFILES, STYLE_PACKS
    from app.execution.models import NodeRun

    original, user = await _seed(session)
    genre, style = GENRE_PROFILES[0], STYLE_PACKS[0]
    project = await ProjectService(session).create_project(
        work_type="serial_comic",
        workspace_id=original.workspace_id,
        name="My creative choices",
        aspect_ratio="16:9",
        actor=user,
        genre_key=genre.genre_key,
        style_key=style.style_key,
    )
    profile = await session.scalar(
        select(ProjectCreativeProfile).where(ProjectCreativeProfile.project_id == project.id)
    )
    assert profile is not None
    assert profile.selected_genre == genre.genre_key
    assert profile.selected_style_ids == [style.style_key]
    frozen = profile.strategy_snapshot["creative_capabilities"]
    assert frozen["genre"]["key"] == genre.genre_key
    assert frozen["style"]["key"] == style.style_key
    assert frozen["effective_intent"]["lighting"] == style.lighting
    assert frozen["compiled_hash"]
    assert (
        await session.scalar(
            select(func.count()).select_from(NodeRun).where(NodeRun.project_id == project.id)
        )
        == 0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [{"genre_key": "unknown"}, {"style_key": "unknown"}])
async def test_invalid_creation_choices_do_not_create_project(
    session: AsyncSession, selection: dict[str, str]
) -> None:
    from app.shared.errors import ValidationAppError

    original, user = await _seed(session)
    before = await session.scalar(select(func.count()).select_from(Project))
    with pytest.raises(ValidationAppError):
        await ProjectService(session).create_project(
            workspace_id=original.workspace_id,
            work_type="serial_comic",
            name="Invalid",
            aspect_ratio="9:16",
            actor=user,
            **selection,
        )
    assert await session.scalar(select(func.count()).select_from(Project)) == before
