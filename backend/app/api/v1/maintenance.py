"""Maintenance API."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Header

from app.access.guard import select_access_scope
from app.access.work_scopes import resolve_node_run_scope
from app.api.deps import CsrfDep, CurrentUser, SessionDep
from app.api.schemas.maintenance import (
    DirectorWakeupReplayRequest,
    MediaNodeRunReplayRequest,
    OutboxDeadLetterReplayRequest,
    RecoveryItemRead,
    RecoveryListRead,
    RecoveryReplayRead,
    WorkerTickResponse,
)
from app.config import get_settings
from app.maintenance import recovery_service
from app.runtime.scheduler import WorkerRuntime
from app.shared.errors import ForbiddenError, NotFoundError
from app.workers.planned_dispatch import require_node_run_dispatch

router = APIRouter(tags=["maintenance"])


@router.get("/maintenance/recovery", response_model=RecoveryListRead)
async def list_recovery(
    session: SessionDep,
    user: CurrentUser,
) -> RecoveryListRead:
    """Failures the current Owner can still replay (empty for everyone else)."""
    items = await recovery_service.list_recovery_items(session, actor=user)
    return RecoveryListRead(
        items=[
            RecoveryItemRead(
                kind=item.kind,
                id=item.id,
                project_id=item.project_id,
                label=item.label,
                detail=item.detail,
                attempts=item.attempts,
                failed_at=item.failed_at,
            )
            for item in items
        ]
    )


@router.post("/maintenance/director-wakeups/{inbox_id}/replay", response_model=RecoveryReplayRead)
async def replay_director_wakeup(
    inbox_id: UUID,
    body: DirectorWakeupReplayRequest,
    session: SessionDep,
    user: CurrentUser,
    _csrf: CsrfDep,
) -> RecoveryReplayRead:
    """Replay one dead-lettered Director wakeup."""
    applied = await recovery_service.replay_director_wakeup(
        session,
        actor=user,
        project_id=body.project_id,
        inbox_id=inbox_id,
        expected_dead_letter_at=body.expected_dead_letter_at,
    )
    await session.commit()
    return RecoveryReplayRead(
        kind="director_wakeup",
        id=inbox_id,
        applied=applied,
        replayed_at=datetime.now(UTC),
    )


@router.post(
    "/maintenance/outbox/dead-letters/{dead_letter_id}/replay",
    response_model=RecoveryReplayRead,
)
async def replay_outbox_dead_letter(
    dead_letter_id: UUID,
    body: OutboxDeadLetterReplayRequest,
    session: SessionDep,
    user: CurrentUser,
    _csrf: CsrfDep,
) -> RecoveryReplayRead:
    """Replay one dead-lettered Outbox event exactly once."""
    _event, applied = await recovery_service.replay_outbox_dead_letter(
        session,
        actor=user,
        dead_letter_id=dead_letter_id,
        expected_dead_lettered_at=body.expected_dead_lettered_at,
    )
    await session.commit()
    return RecoveryReplayRead(
        kind="outbox_dead_letter",
        id=dead_letter_id,
        applied=applied,
        replayed_at=datetime.now(UTC),
    )


@router.post("/maintenance/media-node-runs/{node_run_id}/replay", response_model=RecoveryReplayRead)
async def replay_media_node_run(
    node_run_id: UUID,
    body: MediaNodeRunReplayRequest,
    session: SessionDep,
    user: CurrentUser,
    _csrf: CsrfDep,
) -> RecoveryReplayRead:
    """Resume one failed media generation over the remote task it already created."""
    scope = await resolve_node_run_scope(session, node_run_id=node_run_id)
    if scope is None or scope.user_id != user.id or scope.project_id != body.project_id:
        raise NotFoundError("node run not found")
    await select_access_scope(
        session, user_id=user.id, workspace_id=scope.workspace_id, project_id=scope.project_id,
    )
    applied = await recovery_service.replay_media_node_run(
        session,
        actor=user,
        project_id=body.project_id,
        node_run_id=node_run_id,
        expected_failed_at=body.expected_failed_at,
    )
    await session.commit()
    return RecoveryReplayRead(
        kind="media_node_run",
        id=node_run_id,
        applied=applied,
        replayed_at=datetime.now(UTC),
    )


@router.post("/worker/tick", response_model=WorkerTickResponse)
async def worker_tick(
    session: SessionDep,
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
) -> WorkerTickResponse:
    """Process queued NodeRuns (Adapter allowed). Requires worker token."""
    settings = get_settings()
    if settings.app_env != "development":
        raise ForbiddenError("worker tick is only available in development")
    expected = settings.worker_token.strip()
    if not expected:
        raise ForbiddenError("worker tick is disabled because WORKER_TOKEN is not configured")
    if not secrets.compare_digest(x_worker_token or "", expected):
        raise ForbiddenError("worker token required")
    from app.director.story_media_sources import recheck_workbench_story_media_sources

    n = await WorkerRuntime(
        session,
        check_workbench_story_sources=recheck_workbench_story_media_sources,
        before_planned_dispatch=require_node_run_dispatch,
    ).process_queued(limit=20)
    return WorkerTickResponse(processed=n)
