"""Access use cases for private workspaces."""

from __future__ import annotations

import secrets
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import ProjectAccessGuard
from app.access.models import User, Workspace
from app.access.repository import AccessRepository
from app.shared.errors import (
    AppError,
    UnauthorizedError,
    ValidationAppError,
)
from app.shared.runtime_admission import require_new_work
from app.shared.security import hash_password, verify_password

DEFAULT_WORKSPACE_NAME = "我的创作空间"
# A missing/inactive user performs the same password KDF work as an active
# account. This value is never accepted as a credential or persisted.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


class AccessService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = AccessRepository(session)

    async def registration_status(
        self, *, public_registration_enabled: bool
    ) -> tuple[bool, bool]:
        owner_initialized = await self._repo.get_bootstrap_state() is not None
        return owner_initialized, (not owner_initialized or public_registration_enabled)

    async def register(
        self,
        *,
        email: str,
        password: str,
        display_name: str,
        public_registration_enabled: bool = False,
    ) -> User:
        require_new_work()
        # Serialize first-Owner creation on PostgreSQL. The transaction-scoped
        # advisory lock prevents two different emails from both observing an
        # empty users table during a clean-instance bootstrap race.
        bind = self._session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('dramaforge-first-owner'))")
            )
        owner_initialized, registration_available = await self.registration_status(
            public_registration_enabled=public_registration_enabled
        )
        if owner_initialized and not registration_available:
            raise AppError(
                code="REGISTRATION_CLOSED",
                message=(
                    "This single-user instance already has an Owner; "
                    "public registration is closed"
                ),
                status_code=403,
            )
        if await self._repo.get_user_by_email(email.lower()):
            raise ValidationAppError("email already registered")
        user = User(
            id=uuid4(),
            email=email.lower(),
            display_name=display_name,
            password_hash=hash_password(password),
            is_active=True,
        )
        user = await self._repo.add_user(user)
        await self._repo.add_workspace(
            Workspace(owner_user_id=user.id, name=DEFAULT_WORKSPACE_NAME)
        )
        if not owner_initialized:
            await self._repo.set_bootstrap_owner(user.id)
        await self._session.commit()
        await self._session.refresh(user)
        return user

    async def authenticate(self, *, email: str, password: str) -> User:
        user = await self._repo.get_user_by_email(email.lower())
        password_valid = verify_password(
            password, user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
        )
        if user is None or not user.is_active or not password_valid:
            raise UnauthorizedError("invalid credentials")
        return user

    async def get_user(self, user_id: UUID) -> User:
        user = await self._repo.get_user_by_id(user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError("session user not found")
        return user

    async def create_workspace(self, *, name: str, owner: User) -> Workspace:
        require_new_work()
        workspace = await self._repo.add_workspace(
            Workspace(owner_user_id=owner.id, name=name)
        )
        await self._session.commit()
        await self._session.refresh(workspace)
        return workspace

    async def list_workspaces(self, *, owner: User) -> list[Workspace]:
        return await self._repo.list_workspaces(owner_user_id=owner.id)

    async def get_workspace_for_owner(
        self, *, workspace_id: UUID, user: User
    ) -> Workspace:
        return await ProjectAccessGuard(self._session).workspace(workspace_id, user.id)

    async def rename_workspace(
        self, *, workspace_id: UUID, name: str, actor: User
    ) -> Workspace:
        workspace = await ProjectAccessGuard(self._session).workspace(
            workspace_id, actor.id, action="write",
        )
        workspace.name = name
        await self._session.commit()
        await self._session.refresh(workspace)
        return workspace

    async def delete_workspace(self, *, workspace_id: UUID, actor: User) -> None:
        workspace = await ProjectAccessGuard(self._session).workspace(
            workspace_id, actor.id, action="write",
        )
        if await self._repo.count_projects(workspace_id=workspace_id):
            raise ValidationAppError("workspace must be empty before deletion")
        await self._repo.delete_workspace(workspace)
        await self._session.commit()
