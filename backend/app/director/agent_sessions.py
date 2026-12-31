"""Project-scoped Director Agent transactions and durable turn reads."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.agent_read_service import AgentReadService
from app.director.agent_contracts import AgentAcceptance
from app.director.assistant_models import DirectorMessage, DirectorThread
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError


class AgentSessions:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        *,
        actor_id: UUID,
        workspace_id: UUID,
        project_id: UUID,
    ) -> None:
        self.factory = factory
        self.actor_id = actor_id
        self.workspace_id = workspace_id
        self.project_id = project_id

    def reader(self, session: AsyncSession) -> AgentReadService:
        return AgentReadService(
            session,
            actor_id=self.actor_id,
            workspace_id=self.workspace_id,
            project_id=self.project_id,
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.factory() as session:
            await self.reader(session).project()
            yield session
            await session.commit()

    async def lock_project(self, session: AsyncSession) -> Project:
        project = await session.scalar(
            select(Project)
            .where(
                Project.id == self.project_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if project is None:
            raise NotFoundError("Director project not found")
        return project

    async def thread(self, session: AsyncSession, thread_id: UUID) -> DirectorThread:
        thread = await session.scalar(
            select(DirectorThread).where(
                DirectorThread.id == thread_id,
                DirectorThread.project_id == self.project_id,
            )
        )
        if thread is None:
            raise NotFoundError("Director thread not found")
        return thread

    async def turn(
        self, session: AsyncSession, turn_id: UUID, *, lock: bool = True,
    ) -> DirectorTurn:
        statement = select(DirectorTurn).where(
            DirectorTurn.id == turn_id,
            DirectorTurn.project_id == self.project_id,
            DirectorTurn.turn_kind == "agent",
        ).execution_options(populate_existing=True)
        turn = await session.scalar(
            statement.with_for_update() if lock else statement,
        )
        if turn is None:
            raise NotFoundError("Director Agent turn not found")
        return turn

    async def user_message(self, session: AsyncSession, turn: DirectorTurn) -> DirectorMessage:
        message = await session.scalar(
            select(DirectorMessage).where(
                DirectorMessage.project_id == self.project_id,
                DirectorMessage.turn_id == turn.id,
                DirectorMessage.ordinal == 0,
                DirectorMessage.role == "user",
            )
        )
        if message is None:
            raise NotFoundError("Accepted Agent request message is missing")
        return message

    async def acceptance(
        self, session: AsyncSession, turn: DirectorTurn
    ) -> AgentAcceptance:
        return self.acceptance_of(turn, await self.user_message(session, turn))

    def acceptance_of(self, turn: DirectorTurn, message: DirectorMessage) -> AgentAcceptance:
        assert turn.thread_id is not None
        accepted_revision = (turn.request_summary or {}).get("accepted_revision")
        predecessor = turn.intent_snapshot.get("predecessor_turn_id")
        queued_reason = turn.request_summary.get("queued_reason")
        retry_of = turn.intent_snapshot.get("retry_of_turn_id")
        return AgentAcceptance(
            thread_id=turn.thread_id,
            turn_id=turn.id,
            user_message_id=message.id,
            # Ordinary dialogue can bind a draft later; replay the admission,
            # not the current Turn binding returned alongside this receipt.
            master_run_id=(
                None if turn.intent_snapshot.get("intent") == "director" else turn.master_run_id
            ),
            predecessor_turn_id=UUID(predecessor) if isinstance(predecessor, str) else None,
            queued_reason=queued_reason if isinstance(queued_reason, str) else None,
            retry_of_turn_id=UUID(retry_of) if isinstance(retry_of, str) else None,
            accepted_revision=accepted_revision if isinstance(accepted_revision, int) else 1,
            read_url=(
                f"/api/v1/projects/{self.project_id}/director/threads/{turn.thread_id}"
                f"/requests?request_key={quote(turn.request_key, safe='')}"
            ),
            request_key=turn.request_key,
        )

    @staticmethod
    def require_same_request(
        turn: DirectorTurn, *, thread_id: UUID, input_hash: str,
        historical_hash: str | None = None,
    ) -> None:
        stored = (turn.request_summary or {}).get("input_hash")
        if (
            turn.turn_kind != "agent"
            or turn.thread_id != thread_id
            or (stored != input_hash and (historical_hash is None or stored != historical_hash))
        ):
            raise ConflictError(
                "Request key was reused with different input",
                details={
                    "code": "AGENT_REQUEST_KEY_REUSED",
                    "turn_id": str(turn.id),
                    "request_accepted": False,
                },
            )
