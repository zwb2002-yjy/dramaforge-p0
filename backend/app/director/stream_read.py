"""Build a private live snapshot from scoped durable facts and the latest public delta."""

from __future__ import annotations

import asyncio
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.config import Settings
from app.director.answer_stream import public_answer
from app.director.assistant_models import DirectorMessage
from app.director.context_metrics import DirectorUsageRead
from app.director.library_citations import LibraryCitation, visible_citations
from app.director.stream_emitter import REDIS_DEADLINE_SECONDS, TurnStreamScope
from app.director.turn_service import DirectorTurnService
from app.director.usage_advisory import UsageAdvisory, usage_advisory
from app.shared.errors import NotFoundError

TERMINAL = frozenset({"completed", "failed", "cancelled", "stale", "awaiting_user", "rejected"})


class TurnStreamOperation(BaseModel):
    """One of the newest operations of a running turn and how it ended."""

    step: int = Field(ge=1)
    tool_name: str
    status: str


class TurnStreamSnapshot(BaseModel):
    turn_id: UUID
    status: str
    sequence: int = 0
    text: str | None = None
    message: str | None = None
    proposal_ids: list[UUID]
    transport_status: str | None
    citations: list[LibraryCitation]
    model_usage: DirectorUsageRead | None = None
    usage_advisory: UsageAdvisory | None = None
    operations: list[TurnStreamOperation] = Field(default_factory=list)


def _operations(raw: str | None) -> list[TurnStreamOperation]:
    """A projection that cannot be read leaves no history, never a failed snapshot."""
    try:
        return TypeAdapter(list[TurnStreamOperation]).validate_json(raw or "[]")
    except ValidationError:
        return []


async def _read_answer(
    scope: TurnStreamScope, settings: Settings,
) -> tuple[int, str | None, list[TurnStreamOperation]]:
    if settings.app_env == "test":
        return 0, None, []
    try:
        async with (
            asyncio.timeout(REDIS_DEADLINE_SECONDS),
            Redis.from_url(settings.redis_url, decode_responses=True) as redis,
        ):
            values = await redis.hgetall(scope.answer_key)
    except (RedisError, TimeoutError):
        return 0, None, []
    return (
        int(values.get("sequence", 0)),
        values.get("text"),
        _operations(values.get("operations")),
    )


async def read_turn_stream_snapshot(
    session: AsyncSession, *, scope: TurnStreamScope, settings: Settings,
) -> TurnStreamSnapshot:
    await select_access_scope(
        session, user_id=scope.actor_id, workspace_id=scope.workspace_id,
        project_id=scope.project_id,
    )
    turn = await DirectorTurnService(session).get(
        project_id=scope.project_id, turn_id=scope.turn_id,
    )
    if (
        turn.turn_kind != "agent" or turn.workspace_id != scope.workspace_id
        or turn.actor_id != scope.actor_id
    ):
        raise NotFoundError("Director Agent turn not found")

    sequence = 0
    text = None
    operations: list[TurnStreamOperation] = []
    citations: list[LibraryCitation] = []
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
            stored_citations = await visible_citations(
                session, actor_id=scope.actor_id, workspace_id=scope.workspace_id,
                project_id=scope.project_id,
                stored=(assistant.metadata_json or {}).get("citations"),
            )
            citations = [LibraryCitation.model_validate(item) for item in stored_citations]
    elif turn.status not in TERMINAL:
        sequence, text, operations = await _read_answer(scope, settings)

    raw_ids = turn.output_snapshot.get("proposal_ids")
    proposal_ids = []
    if isinstance(raw_ids, list):
        for raw in raw_ids:
            try:
                proposal_ids.append(UUID(str(raw)))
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
        turn_id=scope.turn_id, status=turn.status, sequence=sequence, text=text, message=message,
        proposal_ids=proposal_ids, transport_status=turn.transport_status, citations=citations,
        model_usage=DirectorUsageRead.from_turn(turn), usage_advisory=usage_advisory(turn),
        operations=operations,
    )
