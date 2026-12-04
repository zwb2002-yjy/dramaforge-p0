"""SSE subscription route with Last-Event-ID resume."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentUser, SelectedWorkspace, SessionDep, SettingsDep
from app.events.sse import default_sse_hub, format_sse
from app.shared.security import SESSION_COOKIE, parse_session_token

router = APIRouter(tags=["events"])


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
    workspace_id = str(workspace.id)
    token = request.cookies[SESSION_COOKIE]
    # The long-lived stream only needs these already-authorized identities.
    # Return its authorization query's connection to the pool before waiting.
    await session.close()

    async def gen() -> AsyncIterator[str]:
        yield ": connected\n\n"
        stream = default_sse_hub.stream(last_event_id=last_event_id, workspace_id=workspace_id)
        async with aclosing(stream):
            async for envelope in stream:
                if await request.is_disconnected():
                    break
                try:
                    if parse_session_token(token, secret=settings.session_secret) != owner_id:
                        break
                except ValueError:
                    break
                yield ": keepalive\n\n" if envelope is None else format_sse(envelope)

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
    )
