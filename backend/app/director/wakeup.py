"""Process a persisted notice in a director-owned, retryable transaction."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.access.guard import select_access_scope
from app.access.models import Project, Workspace
from app.contracts.director_runtime import ResumeSignal, RuntimeScope
from app.contracts.domain_events import (
    ExecutionChanged,
    FilmCandidateChanged,
    FormalSelected,
    MasterRunChanged,
    ProductionEvent,
    ProposalDecided,
    ResearchAnalysisSettled,
)
from app.contracts.production_facts import ExecutionTrackingFact, FlowExecutionObservation
from app.director.inbox_models import DirectorInbox, DirectorWakeup
from app.director.runtime.versions import WORKFLOW_STEPS
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.shared.errors import NotFoundError


class WakeupProductionReadPort(Protocol):
    """Use the canonical production facts in this wakeup's scoped session."""

    async def flow_observation(
        self, project_id: UUID, node_run_id: UUID,
    ) -> FlowExecutionObservation | None: ...

    async def tracking(
        self, *, project_id: UUID, run_id: UUID,
    ) -> ExecutionTrackingFact: ...


WakeupProductionReadFactory = Callable[[AsyncSession], WakeupProductionReadPort]


async def process_director_wakeup(
    factory: async_sessionmaker[AsyncSession],
    *,
    inbox_id: UUID,
    production_read_factory: WakeupProductionReadFactory,
) -> bool:
    async with factory() as session:
        scopes = await session.execute(
            text("SELECT * FROM app.pending_director_wakeups(:inbox_id)"), {"inbox_id": inbox_id}
        )
        scope = scopes.mappings().one_or_none()
        if scope is None:
            return False
        await select_access_scope(
            session,
            user_id=scope["owner_user_id"],
            workspace_id=scope["workspace_id"],
            project_id=scope["project_id"],
        )
        processed = await apply_director_wakeup(
            session, inbox_id=inbox_id, production_read_factory=production_read_factory,
        )
        await session.commit()
        return processed


async def apply_director_wakeup(
    session: AsyncSession, *, inbox_id: UUID,
    production_read_factory: WakeupProductionReadFactory,
) -> bool:
    """Apply within an already scoped director transaction; caller commits."""
    wakeup = await session.scalar(
        select(DirectorWakeup)
        .where(
            DirectorWakeup.inbox_id == inbox_id,
            DirectorWakeup.completed_at.is_(None),
            DirectorWakeup.dead_letter_at.is_(None),
            DirectorWakeup.next_attempt_at <= datetime.now(UTC),
        )
        .with_for_update(skip_locked=True)
    )
    if wakeup is None:
        return False
    wakeup.attempt_count += 1
    await session.flush()
    try:
        async with session.begin_nested():
            await _process_notice(
                session, wakeup=wakeup, production_read_factory=production_read_factory,
            )
        return True
    except Exception as exc:
        await session.refresh(wakeup)
        wakeup.last_error = type(exc).__name__[:120]
        now = datetime.now(UTC)
        if wakeup.attempt_count >= 5:
            wakeup.dead_letter_at = now
        else:
            wakeup.next_attempt_at = now + timedelta(seconds=min(300, 5 * 2**wakeup.attempt_count))
        await session.flush()
        return False


async def _process_notice(
    session: AsyncSession, *, wakeup: DirectorWakeup,
    production_read_factory: WakeupProductionReadFactory,
) -> None:
    inbox_id = wakeup.inbox_id
    inbox = await session.get(DirectorInbox, inbox_id)
    if inbox is None:
        raise NotFoundError("Director event receipt missing")
    log = await session.scalar(
        select(EventLog).where(
            EventLog.event_id == inbox.event_id,
            EventLog.project_id == wakeup.project_id,
        )
    )
    if log is None:
        raise NotFoundError("Director event missing")
    event = ProductionEvent.model_validate(
        {
            "event_id": log.event_id,
            "project_id": log.project_id,
            "actor_id": log.actor_id,
            "schema_version": log.schema_version,
            "payload": log.payload.get("notice"),
        }
    )
    if isinstance(event.payload, ResearchAnalysisSettled):
        from app.director.research_worker import reconcile_research_settlement

        await reconcile_research_settlement(
            session, project_id=event.project_id, actor_id=event.actor_id, notice=event.payload,
        )
    else:
        await _observe_production(
            session, event=event, production_read_factory=production_read_factory,
        )
        await _enqueue_runtime_event(
            session, event=event, production_read_factory=production_read_factory,
        )
    wakeup.completed_at = datetime.now(UTC)
    await session.flush()


async def _observe_production(
    session: AsyncSession, *, event: ProductionEvent,
    production_read_factory: WakeupProductionReadFactory,
) -> None:
    from app.director.flow_production import observe_production_flow, observe_resumed_production

    payload = event.payload
    resumed = isinstance(payload, MasterRunChanged) and payload.desired_state == "run"
    if not isinstance(payload, (ExecutionChanged, FilmCandidateChanged)) and not resumed:
        return
    actor_id = await session.scalar(select(Workspace.owner_user_id).join(
        Project, Project.workspace_id == Workspace.id,
    ).where(Project.id == event.project_id, Project.deleted_at.is_(None)))
    if actor_id is None:
        return
    read_execution = production_read_factory(session).flow_observation
    if isinstance(payload, (ExecutionChanged, FilmCandidateChanged)):
        await observe_production_flow(
            session, project_id=event.project_id, node_run_id=payload.node_run_id,
            actor_id=actor_id, read_execution=read_execution,
        )
    elif isinstance(payload, MasterRunChanged) and resumed:
        await observe_resumed_production(
            session, project_id=event.project_id, actor_id=actor_id, run_id=payload.run_id,
            read_execution=read_execution,
        )


async def _enqueue_runtime_event(
    session: AsyncSession, *, event: ProductionEvent,
    production_read_factory: WakeupProductionReadFactory,
) -> None:
    payload = event.payload
    if not isinstance(payload, (ExecutionChanged, FormalSelected, ProposalDecided)):
        return
    statement = select(DirectorTurn).where(
        DirectorTurn.project_id == event.project_id,
        DirectorTurn.state_schema_version == WORKFLOW_STEPS,
        DirectorTurn.runtime_execution_id.is_not(None),
        DirectorTurn.runtime_revision.is_not(None),
    )
    if isinstance(payload, ProposalDecided):
        statement = statement.where(
            DirectorTurn.proposal_id == payload.proposal_id,
            DirectorTurn.wait_reason == "proposal_decision",
            DirectorTurn.status == "awaiting_user",
        )
    elif isinstance(payload, ExecutionChanged):
        statement = statement.where(DirectorTurn.status == "awaiting_execution")
    else:
        statement = statement.where(
            DirectorTurn.scope_type == "shot",
            DirectorTurn.scope_entity_id == payload.shot_id,
            DirectorTurn.status == "awaiting_user",
            DirectorTurn.wait_reason == "confirm_candidate",
        )
    turns = list((await session.scalars(statement.order_by(DirectorTurn.id))).all())
    queue = DirectorRuntimeWakeupService(session)
    for turn in turns:
        if isinstance(payload, ExecutionChanged) and str(payload.node_run_id) not in {
            str(item) for item in turn.node_run_ids
        }:
            continue
        if isinstance(payload, FormalSelected):
            if len(turn.node_run_ids or []) != 1:
                continue
            tracking = await production_read_factory(session).tracking(
                project_id=turn.project_id,
                run_id=UUID(str(turn.node_run_ids[0])),
            )
            if (
                tracking.result_artifact_id != payload.artifact_id
                or tracking.stage != payload.stage
            ):
                continue
        assert turn.runtime_execution_id is not None
        assert turn.runtime_revision is not None
        signal = ResumeSignal(
            scope=RuntimeScope(
                workspace_id=turn.workspace_id,
                project_id=turn.project_id,
                actor_id=turn.actor_id,
            ),
            turn_id=turn.id,
            signal_id=event.event_id,
            reason=("production_fact" if isinstance(payload, ExecutionChanged)
                    else "user_decision"),
            reference_id=event.event_id,
            expected_revision=turn.runtime_revision,
        )
        await queue.enqueue_resume(
            signal, runtime_execution_id=turn.runtime_execution_id,
        )
