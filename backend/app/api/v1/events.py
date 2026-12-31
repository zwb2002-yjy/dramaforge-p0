"""SSE subscription route with Last-Event-ID resume."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.access.guard import select_access_scope
from app.api.deps import CurrentUser, SelectedWorkspace, SessionDep, SettingsDep
from app.events.sse import DIRECTOR_TURN_EVENT, SseEnvelope, default_sse_hub, format_sse
from app.shared.errors import AppError
from app.shared.security import SESSION_COOKIE, parse_session_token

router = APIRouter(tags=["events"])


async def _director_event_visible(
    session: AsyncSession, event: SseEnvelope, *, actor_id: UUID, workspace_id: UUID,
) -> bool:
    if (
        event.data.get("actor_id") != str(actor_id)
        or event.data.get("workspace_id") != str(workspace_id)
    ):
        return False
    try:
        await select_access_scope(
            session, user_id=actor_id, workspace_id=workspace_id,
            project_id=UUID(str(event.data["project_id"])),
        )
    except (AppError, KeyError, ValueError):
        return False
    return True


@router.get("/events/stream")
async def event_stream(
    request: Request,
    user: CurrentUser,
    workspace: SelectedWorkspace,
    session: SessionDep,
    settings: SettingsDep,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    owner_id = user.id
    workspace_id = workspace.id
    factory = async_sessionmaker(bind=session.bind, expire_on_commit=False)
    token = request.cookies[SESSION_COOKIE]
    # The long-lived stream only needs these already-authorized identities.
    # Return its authorization query's connection to the pool before waiting.
    await session.close()

    async def gen() -> AsyncIterator[str]:
        yield ": connected\n\n"
        stream = default_sse_hub.stream_batches(
            last_event_id=last_event_id, workspace_id=str(workspace_id)
        )
        async with aclosing(stream):
            async for batch in stream:
                if await request.is_disconnected():
                    break
                try:
                    if parse_session_token(token, secret=settings.session_secret) != owner_id:
                        break
                except ValueError:
                    break
                if batch is None:
                    yield ": keepalive\n\n"
                    continue
                if not any(
                    envelope.event == DIRECTOR_TURN_EVENT for envelope in batch
                ):
                    for envelope in batch:
                        yield format_sse(envelope)
                    continue
                visible_projects: dict[UUID, bool] = {}
                async with factory() as reader:
                    for envelope in batch:
                        if envelope.event == DIRECTOR_TURN_EVENT:
                            if (
                                envelope.data.get("actor_id") != str(owner_id)
                                or envelope.data.get("workspace_id") != str(workspace_id)
                            ):
                                continue
                            try:
                                project_id = UUID(str(envelope.data["project_id"]))
                            except (KeyError, ValueError):
                                continue
                            if project_id not in visible_projects:
                                visible_projects[project_id] = await _director_event_visible(
                                    reader,
                                    envelope,
                                    actor_id=owner_id,
                                    workspace_id=workspace_id,
                                )
                            if not visible_projects[project_id]:
                                continue
                        yield format_sse(envelope)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
