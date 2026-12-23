"""Workspace membership, scoped project mutation and recovery-mode boundaries."""

from uuid import uuid4

import pytest
from app.access.guard import (
    AccessScope,
    ProjectAccessGuard,
    current_access_scope,
    select_access_scope,
)
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.agent_read_service import AgentReadService
from app.config import clear_settings_cache
from app.shared.errors import AppError, ForbiddenError, NotFoundError
from app.workers.director import execute_agent_turn


async def owner_and_project(session):
    owner = User(email=f"{uuid4()}@example.test", display_name="Owner", password_hash="fixture")
    session.add(owner)
    await session.flush()
    workspace = Workspace(owner_user_id=owner.id, name="Private workspace")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id, name="Private film", aspect_ratio="16:9", budget_limit=0
    )
    session.add(project)
    await session.flush()
    return owner, workspace, project


async def test_owner_workspace_and_project_agree_before_read_or_write(session):
    owner, workspace, project = await owner_and_project(session)
    other, other_workspace, foreign = await owner_and_project(session)
    guard = ProjectAccessGuard(session)
    for action in ("read", "write"):
        with pytest.raises(ForbiddenError):
            await guard.project(foreign.id, owner.id, action=action)
        with pytest.raises(NotFoundError):
            await guard.project(project.id, uuid4(), action=action)
        with pytest.raises(NotFoundError):
            await guard.project(
                project.id, owner.id, workspace_id=other_workspace.id, action=action
            )
        assert await guard.project(project.id, owner.id, action=action) is project
    session.info["authenticated_user_id"] = owner.id
    with pytest.raises(ForbiddenError):
        await select_access_scope(session, user_id=other.id)
    with pytest.raises(ForbiddenError):
        await select_access_scope(
            session, user_id=other.id, workspace_id=other_workspace.id, project_id=foreign.id
        )
    session.info["selected_workspace_id"] = other_workspace.id
    with pytest.raises(NotFoundError):
        await guard.project(project.id, owner.id)
    with pytest.raises(NotFoundError):
        await AgentReadService(
            session, actor_id=owner.id, workspace_id=workspace.id, project_id=project.id,
        ).project()
    assert session.info["selected_workspace_id"] == other_workspace.id
    session.info["selected_workspace_id"] = workspace.id
    await guard.project(project.id, owner.id)
    assert current_access_scope(session) == AccessScope(owner.id, workspace.id, project.id)


async def test_recovery_allows_read_and_rejects_service_and_worker_new_work(session, monkeypatch):
    owner, workspace, project = await owner_and_project(session)
    monkeypatch.setenv("RUNTIME_ADMISSION_MODE", "recovery_only")
    clear_settings_cache()
    try:
        service = ProjectService(session)
        assert await service.get_project_for_owner(project_id=project.id, actor=owner) is project
        with pytest.raises(AppError) as blocked:
            await service.update_project(
                project_id=project.id,
                actor=owner,
                expected_version=project.version,
                updates={"name": "new"},
            )
        assert blocked.value.status_code == 409
        assert project.name == "Private film"
        with pytest.raises(AppError) as worker_blocked:
            await execute_agent_turn({}, str(uuid4()))
        assert worker_blocked.value.code == "INSTANCE_RECOVERY_ONLY"
    finally:
        clear_settings_cache()
