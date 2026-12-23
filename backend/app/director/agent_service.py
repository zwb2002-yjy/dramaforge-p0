"""Director Agent entry points for project HTTP requests and queued workers."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.config import Settings
from app.contracts.agent import stored_question
from app.contracts.director_model_tools import ModelToolsPort
from app.contracts.production_facts import (
    ProductionRunPort,
)
from app.contracts.production_film import ProductionFilmPort
from app.director.agent_admission import AgentAdmission
from app.director.agent_audit import public_summary
from app.director.agent_contracts import (
    AgentAcceptance,
    AgentRequest,
    AgentRequestState,
    AgentSkillProductReceipt,
    AgentThreadCreate,
    AgentTurnResult,
    turn_result,
)
from app.director.agent_leases import recover_expired
from app.director.agent_memory import DirectorMemoryRead, select_memory
from app.director.agent_sessions import AgentSessions
from app.director.agent_tools import (
    ToolRegistry,
)
from app.director.assistant_models import (
    DirectorInterjection,
    DirectorMessage,
    DirectorThread,
    DirectorToolCall,
)
from app.director.context_assembler import ContextAssembler
from app.director.creative_capabilities.agent_skills import SkillProduct
from app.director.interjections import (
    ACCEPTING_STATUSES,
    DirectorInterjectionBody,
    DirectorInterjectionRead,
    enqueue_interjection,
    require_interjection_scope,
)
from app.director.library_citations import visible_citations
from app.director.memory_promotions import promote_memory, withdraw_promotion
from app.director.model_calls import AgentModelCalls
from app.director.personal_skill import (
    DirectorPersonalSkillRead,
    DirectorPersonalSkillSave,
    read_personal_skill,
    update_personal_skill,
)
from app.director.proposal_bridge import FilmPlanBridge, ProposalBridge
from app.director.proposal_models import DirectorProposal
from app.director.text_transport import (
    ResolvedAgentTextModel,
)
from app.director.turn_advisory import turn_advisory
from app.director.turn_lifecycle import TurnLifecycle
from app.director.turn_models import DirectorTurn
from app.director.turn_sources import TurnSources
from app.shared.errors import NotFoundError
from app.shared.runtime_admission import require_new_work

if TYPE_CHECKING:
    from app.director.stream_emitter import TurnStreamEmitter


class DirectorAgentService:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        *,
        actor_id: UUID,
        workspace_id: UUID,
        project_id: UUID,
        model_tools: ModelToolsPort | None = None,
        film_production_factory: Callable[[AsyncSession], ProductionFilmPort] | None = None,
        run_production_factory: Callable[[AsyncSession], ProductionRunPort] | None = None,
    ) -> None:
        self._sessions = AgentSessions(
            factory, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
        )
        registry = ToolRegistry(include_model_tools=model_tools is not None)
        film = FilmPlanBridge(self._sessions, film_production_factory, run_production_factory)
        self._sources = TurnSources(self._sessions, check_timing=film.require_timing_advice)
        self._context = ContextAssembler(
            self._sessions, self._sources, film, registry,
            shot_media_candidates=run_production_factory,
        )
        self._admission = AgentAdmission(self._sessions, self._context, film)
        self._model_calls = AgentModelCalls(self._sessions, self._sources, self._context)
        proposals = ProposalBridge(
            self._sessions, self._sources, self._context, film, registry, model_tools,
        )
        self._lifecycle = TurnLifecycle(
            self._sessions, self._admission, self._sources, self._context,
            self._model_calls, proposals, registry,
        )

    @property
    def actor_id(self) -> UUID:
        return self._sessions.actor_id

    @property
    def workspace_id(self) -> UUID:
        return self._sessions.workspace_id

    @property
    def project_id(self) -> UUID:
        return self._sessions.project_id

    async def accept(
        self,
        thread_id: UUID,
        request: AgentRequest,
        *,
        model: ResolvedAgentTextModel | None = None,
        retry_of_turn_id: UUID | None = None,
        expected_retry_revision: int | None = None,
    ) -> tuple[AgentAcceptance, bool]:
        return await self._admission.accept(
            thread_id, request, model=model, retry_of_turn_id=retry_of_turn_id,
            expected_retry_revision=expected_retry_revision,
        )

    async def retry_failed(
        self,
        turn_id: UUID,
        *,
        expected_revision: int,
        request_key: str,
        model: ResolvedAgentTextModel | None = None,
        confirm_unknown_submission: bool = False,
    ) -> tuple[AgentAcceptance, bool]:
        return await self._admission.retry_failed(
            turn_id, expected_revision=expected_revision, request_key=request_key, model=model,
            confirm_unknown_submission=confirm_unknown_submission,
        )

    async def replay(self, thread_id: UUID, request: AgentRequest) -> AgentAcceptance | None:
        return await self._admission.replay(thread_id, request)

    async def execute_queued(
        self,
        turn_id: UUID,
        *,
        checkpointer: Any,
        model: ResolvedAgentTextModel | None = None,
        settings: Settings | None = None,
        stream: TurnStreamEmitter | None = None,
    ) -> AgentTurnResult:
        return await self._lifecycle.execute_queued(
            turn_id, checkpointer=checkpointer, model=model, settings=settings, stream=stream,
        )

    async def interject(
        self, turn_id: UUID, body: DirectorInterjectionBody,
    ) -> DirectorInterjectionRead:
        require_new_work()
        async with self._sessions.transaction() as session:
            turn = await self._sessions.turn(session, turn_id)
            require_interjection_scope(
                turn, workspace_id=self.workspace_id, actor_id=self.actor_id,
                thread_id=body.thread_id,
            )
            return await enqueue_interjection(session, turn, body)

    async def stop(
        self, turn_id: UUID, *, expected_revision: int, request_key: str,
    ) -> AgentTurnResult:
        return await self._lifecycle.stop(
            turn_id, expected_revision=expected_revision, request_key=request_key,
        )

    @staticmethod
    def result(turn: DirectorTurn) -> AgentTurnResult:
        return turn_result(turn)

    async def _find_scope_thread(
        self, session: AsyncSession, body: AgentThreadCreate
    ) -> DirectorThread | None:
        scope_id = body.scope_entity_id or self._sessions.project_id
        reader = self._sessions.reader(session)
        if body.scope_type == "project" and scope_id != self._sessions.project_id:
            raise NotFoundError("project scope not found")
        if body.scope_type == "scene":
            await reader.scene(scope_id)
        if body.scope_type == "shot":
            await reader.shot(scope_id)
        thread: DirectorThread | None = await session.scalar(
            select(DirectorThread).where(
                DirectorThread.project_id == self._sessions.project_id,
                DirectorThread.scope_type == body.scope_type,
                DirectorThread.scope_entity_id == scope_id,
            )
        )

        return thread

    async def find_thread(self, body: AgentThreadCreate) -> DirectorThread | None:
        async with self._sessions.transaction() as session:
            return await self._find_scope_thread(session, body)

    async def open_thread(self, body: AgentThreadCreate) -> DirectorThread:
        async with self._sessions.transaction() as session:
            await session.scalar(
                select(Project.id).where(Project.id == self._sessions.project_id).with_for_update()
            )
            thread = await self._find_scope_thread(session, body)
            if thread is None:
                thread = DirectorThread(
                    project_id=self._sessions.project_id,
                    scope_type=body.scope_type,
                    scope_entity_id=body.scope_entity_id or self._sessions.project_id,
                    created_by=self._sessions.actor_id,
                    title="Director",
                )
                session.add(thread)
                await session.flush()
            return thread

    async def read_thread(
        self,
        thread_id: UUID,
        *,
        limit: int = 30,
        offset: int | None = None,
    ) -> dict[str, object]:
        async with self._sessions.transaction() as session:
            thread = await self._sessions.thread(session, thread_id)
            filters = (
                DirectorMessage.thread_id == thread.id,
                DirectorMessage.project_id == self._sessions.project_id,
                DirectorMessage.role.in_(("user", "assistant")),
            )
            total = (
                await session.scalar(select(func.count(DirectorMessage.id)).where(*filters)) or 0
            )
            page_offset = max(0, total - limit) if offset is None else offset
            rows = list(
                await session.execute(
                    select(DirectorMessage, DirectorTurn.intent_snapshot["ui_context"],
                           DirectorTurn.intent_snapshot["vision"]["parts"],
                           DirectorTurn.intent_snapshot["frame_review_shot_id"].as_string(),
                           DirectorTurn.intent_snapshot["research"]["ref"],
                           DirectorTurn.status, DirectorTurn.wait_reason, DirectorInterjection)
                    .outerjoin(DirectorTurn, DirectorMessage.turn_id == DirectorTurn.id)
                    .outerjoin(DirectorInterjection,
                               DirectorMessage.id == DirectorInterjection.message_id)
                    .where(*filters)
                    .order_by(
                        func.coalesce(DirectorTurn.created_at, DirectorMessage.created_at),
                        func.coalesce(DirectorTurn.id, DirectorMessage.id),
                        case(
                            (DirectorMessage.ordinal == 0, 0),
                            (DirectorInterjection.message_id.is_not(None), 1),
                            else_=2,
                        ),
                        DirectorMessage.ordinal,
                        DirectorMessage.id,
                    )
                    .limit(limit)
                    .offset(page_offset)
                )
            )
            pending_proposals = list(await session.scalars(
                select(DirectorProposal.id).where(
                    DirectorProposal.project_id == thread.project_id,
                    DirectorProposal.thread_id == thread.id,
                    DirectorProposal.created_by == self.actor_id,
                    DirectorProposal.status == "pending",
                    select(DirectorTurn.id).where(
                        DirectorTurn.project_id == thread.project_id,
                        DirectorTurn.thread_id == thread.id,
                        DirectorTurn.turn_kind == "agent",
                        DirectorTurn.proposal_id == DirectorProposal.id,
                    ).exists(),
                ).order_by(DirectorProposal.created_at.desc(), DirectorProposal.id).limit(20)
            )) if offset is None else []
            return {
                "id": thread.id,
                "scope_type": thread.scope_type,
                "scope_entity_id": thread.scope_entity_id,
                "pending_proposal_ids": pending_proposals,
                "messages": [
                    {
                        "id": row.id,
                        "turn_id": row.turn_id,
                        "role": row.role,
                        "content": row.content,
                        "created_at": row.created_at,
                        "citations": await visible_citations(
                            session, actor_id=self._sessions.actor_id,
                            workspace_id=self._sessions.workspace_id,
                            project_id=self._sessions.project_id,
                            stored=(row.metadata_json or {}).get("citations"),
                        ),
                        **(
                            {
                                (
                                    "knowledge_ref"
                                    if "reference_id" in research_ref
                                    else "research_ref"
                                ): research_ref
                            }
                            if research_ref and command is None
                            else {}
                        ),
                        **({"context": ui_context} if ui_context and command is None else {}),
                        **({"media_parts": parts} if parts and command is None else {}),
                        "frame_review": True if review_shot and command is None else None,
                        "advisory": turn_advisory(status, reason) if row.ordinal == 0 else None,
                        "question": stored_question((row.metadata_json or {}).get("question")),
                        **({
                            "interjection_status": (
                                "consumed" if command.consumed_at is not None
                                else "pending" if status in ACCEPTING_STATUSES
                                else "unused"
                            ),
                        } if command is not None else {}),
                    }
                    for (
                        row, ui_context, parts, review_shot, research_ref, status, reason, command
                    ) in rows
                ],
                "memory": (
                    await self._read_thread_memory(session, thread) if offset is None else None
                ),
                "personal_creative_skill": (
                    await read_personal_skill(
                        session, project=await self._sessions.reader(session).project(),
                        actor_id=self.actor_id,
                    ) if offset is None else None
                ),
                "offset": page_offset,
                "limit": limit,
                "total": total,
                "has_more": page_offset + len(rows) < total,
                "has_previous": page_offset > 0 and total > 0,
            }

    async def _read_thread_memory(
        self, session: AsyncSession, thread: DirectorThread,
    ) -> DirectorMemoryRead | None:
        project = await self._sessions.reader(session).project()
        memory = await select_memory(
            session, project=project, actor_id=self.actor_id, thread_id=thread.id,
            scope_type=thread.scope_type, scope_entity_id=thread.scope_entity_id,
            model_resolution=None,
        )
        if memory.message_id is None and not memory.entries and not memory.stale_entries:
            return None
        return DirectorMemoryRead(
            items=memory.public_items(),
            forgotten_in_last_update=memory.forgotten_in_last_update,
        )

    async def promote_thread_memory(
        self, thread_id: UUID, item_id: str,
    ) -> DirectorMemoryRead:
        require_new_work()
        async with self._sessions.transaction() as session:
            project = await self._sessions.lock_project(session)
            return await promote_memory(
                session, project=project, actor_id=self.actor_id,
                thread_id=thread_id, item_id=item_id,
            )

    async def withdraw_thread_memory_promotion(
        self, thread_id: UUID, item_id: str,
    ) -> DirectorMemoryRead:
        require_new_work()
        async with self._sessions.transaction() as session:
            project = await self._sessions.lock_project(session)
            return await withdraw_promotion(
                session, project=project, actor_id=self.actor_id,
                thread_id=thread_id, item_id=item_id,
            )

    async def update_personal_creative_skill(
        self, *, expected_version: int, source: DirectorPersonalSkillSave | None = None,
    ) -> DirectorPersonalSkillRead:
        require_new_work()
        async with self._sessions.transaction() as session:
            project = await self._sessions.lock_project(session)
            return await update_personal_skill(
                session, project=project, actor_id=self.actor_id,
                expected_version=expected_version, source=source,
            )

    async def read_request(self, thread_id: UUID, request_key: str) -> AgentRequestState:
        """Find a durable acceptance without admitting a new or previously lost request."""
        async with self._sessions.transaction() as session:
            await self._sessions.lock_project(session)
            await self._sessions.thread(session, thread_id)
            turn = await session.scalar(
                select(DirectorTurn)
                .where(
                    DirectorTurn.project_id == self._sessions.project_id,
                    DirectorTurn.thread_id == thread_id,
                    DirectorTurn.turn_kind == "agent",
                    DirectorTurn.request_key == request_key,
                )
                .with_for_update()
            )
            if turn is None:
                raise NotFoundError(
                    "Agent request receipt not found",
                    details={"code": "AGENT_REQUEST_NOT_FOUND"},
                )
            await recover_expired(session, project_id=self._sessions.project_id, turn=turn)
            return AgentRequestState(
                acceptance=await self._sessions.acceptance(session, turn),
                turn=turn_result(turn),
            )

    async def read_turn(self, turn_id: UUID) -> DirectorTurn:
        async with self._sessions.transaction() as session:
            await self._sessions.lock_project(session)
            turn = await self._sessions.turn(session, turn_id)
            await recover_expired(session, project_id=self._sessions.project_id, turn=turn)
            return turn

    async def read_tools(
        self,
        turn_id: UUID,
        *,
        limit: int = 30,
        offset: int = 0,
    ) -> dict[str, object]:
        async with self._sessions.transaction() as session:
            await self._sessions.turn(session, turn_id)
            rows = list(
                await session.scalars(
                    select(DirectorToolCall)
                    .where(
                        DirectorToolCall.project_id == self._sessions.project_id,
                        DirectorToolCall.turn_id == turn_id,
                    )
                    .order_by(DirectorToolCall.step)
                    .limit(limit)
                    .offset(offset)
                )
            )
            return {
                "turn_id": turn_id,
                "offset": offset,
                "limit": limit,
                "tools": [public_summary(row) for row in rows],
            }

    async def read_skill_product(self, turn_id: UUID, call_id: str) -> AgentSkillProductReceipt:
        async with self._sessions.transaction() as session:
            turn = await self._sessions.turn(session, turn_id)
            if turn.actor_id != self.actor_id or turn.workspace_id != self.workspace_id:
                raise NotFoundError("Creative method product not found")
            row = await session.scalar(
                select(DirectorToolCall).where(
                    DirectorToolCall.project_id == self._sessions.project_id,
                    DirectorToolCall.turn_id == turn.id,
                    DirectorToolCall.call_id == call_id,
                    DirectorToolCall.tool_name == "creative_skill_run",
                    DirectorToolCall.status == "completed",
                )
            )
            if row is None or row.result.get("ok") is not True:
                raise NotFoundError("Creative method product not found")
            result_hash = row.result.get("result_hash")
            if not isinstance(result_hash, str):
                raise NotFoundError("Creative method product receipt is incomplete")
            return AgentSkillProductReceipt(
                turn_id=turn.id,
                call_id=row.call_id,
                result_hash=result_hash,
                product=SkillProduct.model_validate(row.result.get("data")),
            )
