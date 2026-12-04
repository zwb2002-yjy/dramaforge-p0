"""Build the public turn stream snapshot from scoped, durable facts."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.director.answer_stream import public_answer
from app.director.assistant_models import DirectorMessage
from app.director.library_citations import visible_citations
from app.director.stream_emitter import TurnStreamScope, TurnStreamSnapshot
from app.director.turn_service import DirectorTurnService
from app.shared.errors import NotFoundError


async def read_turn_stream_snapshot(
    session: AsyncSession, *, scope: TurnStreamScope, actor_id: UUID, workspace_id: UUID,
) -> TurnStreamSnapshot:
    await select_access_scope(
        session, user_id=actor_id, workspace_id=workspace_id, project_id=scope.project_id,
    )
    turn = await DirectorTurnService(session).get(
        project_id=scope.project_id, turn_id=scope.turn_id,
    )
    if turn.turn_kind != "agent" or turn.workspace_id != workspace_id:
        raise NotFoundError("Director Agent turn not found")

    text = None
    citations = []
    if turn.status == "completed":
        assistant = await session.scalar(select(DirectorMessage).where(
            DirectorMessage.project_id == scope.project_id,
            DirectorMessage.turn_id == scope.turn_id,
            DirectorMessage.thread_id == turn.thread_id,
            DirectorMessage.role == "assistant",
            DirectorMessage.ordinal == 1,
        ))
        if assistant is not None:
            text = public_answer(assistant.content)
            citations = await visible_citations(
                session, actor_id=actor_id, workspace_id=workspace_id, project_id=scope.project_id,
                stored=(assistant.metadata_json or {}).get("citations"),
            )

    raw_ids = turn.output_snapshot.get("proposal_ids")
    proposal_ids = []
    if isinstance(raw_ids, list):
        for raw in raw_ids:
            try:
                proposal_ids.append(str(UUID(str(raw))))
            except ValueError:
                continue

    messages = {
        "queued": "导演已收到请求",
        "thinking": "导演正在处理",
        "failed": "导演暂时无法完成这次回复",
        "cancelled": "本次回复已停止",
        "stale": "项目内容有更新，请查看最新内容",
    }
    message = messages.get(turn.status)
    if turn.transport_status == "unknown_submission":
        message = "正在核对模型请求的结果"
    return TurnStreamSnapshot(
        turn.status, text, message, tuple(proposal_ids), turn.transport_status, tuple(citations),
    )
