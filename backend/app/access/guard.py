"""Application authorization for the institution's owner-managed workspaces."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.shared.errors import ForbiddenError, NotFoundError, UnauthorizedError
from app.shared.runtime_admission import require_new_work


@dataclass(frozen=True)
class AccessScope:
    user_id: UUID
    workspace_id: UUID | None = None
    project_id: UUID | None = None


def current_access_scope(session: AsyncSession) -> AccessScope | None:
    scope = session.info.get("access_scope")
    return scope if isinstance(scope, AccessScope) else None


def require_project_scope(session: AsyncSession, project_id: UUID) -> None:
    """Keep subordinate service calls inside the project authorized for this request or job."""
    scope = current_access_scope(session)
    if scope is not None and scope.project_id != project_id:
        raise NotFoundError("project not found")
    if scope is None and session.info.get("authenticated_user_id") is not None:
        raise NotFoundError("project context required")


def require_workspace_scope(session: AsyncSession, workspace_id: UUID) -> None:
    """Constrain a subordinate workspace query to its authenticated scope."""
    scope = current_access_scope(session)
    if scope is not None and scope.workspace_id != workspace_id:
        raise NotFoundError("workspace not found")
    if scope is None and session.info.get("authenticated_user_id") is not None:
        raise NotFoundError("workspace context required")


class ProjectAccessGuard:
    """Only an active workspace owner can read its projects or request a write."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _require_principal(self, user_id: UUID) -> None:
        actor = self.session.info.get("authenticated_user_id")
        if actor is not None and actor != user_id:
            raise ForbiddenError("authenticated user mismatch")

    def _require_selected_workspace(self, workspace_id: UUID) -> None:
        selected = self.session.info.get("selected_workspace_id")
        if selected is not None and selected != workspace_id:
            raise NotFoundError("workspace not found")

    async def _require_owner(self, user_id: UUID, owner_id: UUID, resource: str) -> None:
        if owner_id == user_id:
            return
        actor = await self.session.scalar(
            select(User.id).where(User.id == user_id, User.is_active.is_(True))
        )
        if actor is None:
            raise NotFoundError("actor not found")
        raise ForbiddenError(f"{resource} belongs to another user")

    async def workspace(
        self,
        workspace_id: UUID,
        user_id: UUID,
        *,
        action: Literal["read", "write"] = "read",
    ) -> Workspace:
        self._require_principal(user_id)
        self._require_selected_workspace(workspace_id)
        workspace = await self.session.scalar(
            select(Workspace)
            .join(
                User,
                User.id == Workspace.owner_user_id,
            )
            .where(Workspace.id == workspace_id, User.is_active.is_(True))
        )
        if workspace is None:
            raise NotFoundError("workspace not found")
        await self._require_owner(user_id, workspace.owner_user_id, "workspace")
        if action == "write":
            require_new_work()
        self.session.info["access_scope"] = AccessScope(user_id, workspace.id)
        return workspace

    async def project(
        self,
        project_id: UUID,
        user_id: UUID,
        *,
        workspace_id: UUID | None = None,
        action: Literal["read", "write"] = "read",
    ) -> Project:
        self._require_principal(user_id)
        query = (
            select(Project, Workspace.owner_user_id)
            .join(
                Workspace,
                Workspace.id == Project.workspace_id,
            )
            .join(User, User.id == Workspace.owner_user_id)
            .where(
                Project.id == project_id,
                Project.deleted_at.is_(None),
                User.is_active.is_(True),
            )
        )
        if workspace_id is not None:
            query = query.where(Project.workspace_id == workspace_id)
        row = (await self.session.execute(query)).tuples().one_or_none()
        if row is None:
            raise NotFoundError("project not found")
        project, owner_id = row
        self._require_selected_workspace(project.workspace_id)
        await self._require_owner(user_id, owner_id, "project")
        if action == "write":
            require_new_work()
        self.session.info["access_scope"] = AccessScope(user_id, project.workspace_id, project.id)
        return project


async def select_access_scope(
    session: AsyncSession,
    *,
    user_id: UUID,
    workspace_id: UUID | None = None,
    project_id: UUID | None = None,
) -> None:
    """Validate a request principal or a worker's durable owner tuple before use."""
    session.info.pop("access_scope", None)
    if user_id is None:
        raise UnauthorizedError("access requires an authenticated user")
    guard = ProjectAccessGuard(session)
    if project_id is not None:
        await guard.project(project_id, user_id, workspace_id=workspace_id)
    elif workspace_id is not None:
        await guard.workspace(workspace_id, user_id)
    else:
        guard._require_principal(user_id)
        session.info["access_scope"] = AccessScope(user_id)
