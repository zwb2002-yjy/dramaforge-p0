"""Renew a v2 runtime lease independently of graph and application work."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.config import Settings
from app.contracts.director_runtime import RuntimeScope
from app.director.runtime.control import DirectorRuntimeControlService, RuntimeLease
from app.shared.errors import ConflictError

logger = logging.getLogger(__name__)


class LeaseHeartbeat:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        *,
        scope: RuntimeScope,
        lease: RuntimeLease,
        settings: Settings,
    ) -> None:
        self._factory = factory
        self._scope = scope
        self._lease = lease
        self._ttl = timedelta(seconds=settings.director_runtime_lease_seconds)
        self._interval = settings.director_runtime_heartbeat_seconds
        self._lost = False

    def check(self) -> None:
        if self._lost:
            raise ConflictError(
                "Director runtime lost its heartbeat",
                details={"code": "DIRECTOR_RUNTIME_LEASE_STALE"},
            )

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                async with asyncio.timeout(self._interval), self._factory() as session:
                    await select_access_scope(
                        session,
                        user_id=self._scope.actor_id,
                        workspace_id=self._scope.workspace_id,
                        project_id=self._scope.project_id,
                    )
                    await DirectorRuntimeControlService(session).heartbeat(
                        self._lease, ttl=self._ttl,
                    )
                    await session.commit()
            except Exception as exc:
                self._lost = True
                logger.warning(
                    "Director heartbeat lost for execution %s (%s)",
                    self._lease.runtime_execution_id, type(exc).__name__,
                )
                return

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._renew())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
