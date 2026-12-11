"""Request-scoped FastAPI dependencies (auth session + CSRF)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import Cookie, Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.access.models import User, Workspace
from app.access.service import AccessService
from app.config import Settings, get_settings
from app.shared.db import get_session
from app.shared.errors import ForbiddenError, NotFoundError, UnauthorizedError
from app.shared.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    parse_session_token,
    verify_csrf_token,
)


def settings_dep(request: Request) -> Settings:
    """Return the settings the running app was created with.

    ``create_app(settings=...)`` stores the effective configuration on
    ``app.state``; falling back to the process cache keeps module-level test
    apps working.
    """
    configured = getattr(request.app.state, "settings", None)
    return configured if isinstance(configured, Settings) else get_settings()


SettingsDep = Annotated[Settings, Depends(settings_dep)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_current_user(
    session: SessionDep,
    settings: SettingsDep,
    dramaforge_session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> User:
    if not dramaforge_session:
        raise UnauthorizedError("authentication required")
    try:
        user_id: UUID = parse_session_token(dramaforge_session, secret=settings.session_secret)
    except ValueError as exc:
        raise UnauthorizedError("invalid session") from exc
    user = await AccessService(session).get_user(user_id)
    session.info["authenticated_user_id"] = user.id
    await select_access_scope(session, user_id=user.id)
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_selected_workspace(
    user: CurrentUser,
    session: SessionDep,
    x_workspace_id: Annotated[UUID | None, Header(alias="X-Workspace-Id")] = None,
    query_workspace_id: Annotated[UUID | None, Query(alias="workspace_id")] = None,
) -> Workspace:
    """Apply the owned workspace selected for a project-scoped request.

    Browser fetches use ``X-Workspace-Id``. The query fallback exists only so
    native image/download navigations can carry the same explicit scope.
    """
    if (
        x_workspace_id is not None
        and query_workspace_id is not None
        and x_workspace_id != query_workspace_id
    ):
        raise ForbiddenError("workspace context mismatch")
    workspace_id = x_workspace_id or query_workspace_id
    if workspace_id is None:
        raise ForbiddenError("workspace context required")

    workspace = None
    try:
        workspace = await AccessService(session).get_workspace_for_owner(
            workspace_id=workspace_id,
            user=user,
        )
    except ForbiddenError as exc:
        # A workspace outside the caller's scope is indistinguishable from one
        # that never existed, so a project request cannot probe other tenants.
        raise NotFoundError("workspace not found") from exc
    session.info["selected_workspace_id"] = workspace.id
    return workspace


SelectedWorkspace = Annotated[Workspace, Depends(require_selected_workspace)]


async def require_csrf(
    settings: SettingsDep,
    request: Request,
    dramaforge_csrf: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
    x_csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> None:
    """Reject state-changing requests without a valid double-submit CSRF pair."""
    if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return
    if not verify_csrf_token(
        cookie_token=dramaforge_csrf,
        header_token=x_csrf_token,
        secret=settings.session_secret,
    ):
        raise ForbiddenError("CSRF validation failed")


CsrfDep = Annotated[None, Depends(require_csrf)]
