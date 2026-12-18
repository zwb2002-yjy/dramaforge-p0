"""Authorized PostgreSQL project fixtures for domain integration tests."""

from __future__ import annotations

from uuid import UUID, uuid4

from app.access.guard import select_access_scope
from app.access.models import User, Workspace
from app.access.projects import ProjectService
from app.shared.security import hash_password
from sqlalchemy.ext.asyncio import AsyncSession


async def _project(session: AsyncSession) -> tuple[User, UUID, UUID]:
    suffix = uuid4().hex[:8]
    user = User(
        email=f"p5-{suffix}@example.com",
        display_name="P5",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"P5Org-{suffix}")
    session.add(workspace)
    await session.flush()
    await select_access_scope(session, user_id=user.id, workspace_id=workspace.id)
    project = await ProjectService(session).create_project(
        work_type="serial_comic",
        workspace_id=workspace.id,
        name=f"P5Proj-{suffix}",
        aspect_ratio="9:16",
        actor=user,
    )
    await session.commit()
    await select_access_scope(
        session,
        user_id=user.id,
        workspace_id=workspace.id,
        project_id=project.id,
    )
    return user, project.id, workspace.id
