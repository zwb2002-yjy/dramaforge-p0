"""Process a persisted notice in a director-owned, retryable transaction."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.access.models import Project, User, Workspace
from app.contracts.delivery_verification import (
    DeliveryPlanRef,
    DeliveryVerifier,
    WorkReferenceReader,
)
from app.contracts.director_runtime import ResumeSignal, RuntimeScope
from app.contracts.domain_events import (
    DeliveryFactsChanged,
    ExecutionAccepted,
    ExecutionChanged,
    FormalSelected,
    MasterRunChanged,
    MasterRunPlanApplied,
    ProductionEvent,
    ProjectChanged,
    ProposalDecided,
    ResearchAnalysisSettled,
)
from app.director.inbox_models import DirectorInbox, DirectorWakeup
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunControlReceipt
from app.director.master_runs import MasterRunService
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.production.application.facts import ProductionFacts
from app.shared.db import set_rls_context
from app.shared.errors import NotFoundError


async def process_director_wakeup(
    factory: async_sessionmaker[AsyncSession],
    *,
    inbox_id: UUID,
) -> bool:
    async with factory() as session:
        scopes = await session.execute(
            text("SELECT * FROM app.pending_director_wakeups(:inbox_id)"), {"inbox_id": inbox_id}
        )
        scope = scopes.mappings().one_or_none()
        if scope is None:
            return False
        await set_rls_context(
            session,
            user_id=scope["owner_user_id"],
            workspace_id=scope["workspace_id"],
            project_id=scope["project_id"],
        )
        processed = await apply_director_wakeup(session, inbox_id=inbox_id)
        await session.commit()
        return processed


async def apply_director_wakeup(session: AsyncSession, *, inbox_id: UUID) -> bool:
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
            await _update_checkpoint(session, wakeup=wakeup)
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


async def _update_checkpoint(session: AsyncSession, *, wakeup: DirectorWakeup) -> None:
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
        await _observe_delivery(session, event=event)
        await _enqueue_runtime_event(session, event=event)
    wakeup.completed_at = datetime.now(UTC)
    await session.flush()


async def _delivery_scopes(session: AsyncSession, event: ProductionEvent) -> list[DeliveryPlanRef]:
    notice = event.payload
    runs = select(DirectorMasterRun).where(
        DirectorMasterRun.project_id == event.project_id,
        DirectorMasterRun.current_plan_id.is_not(None),
        DirectorMasterRun.status.in_(("waiting", "running")),
        DirectorMasterRun.desired_state == "run",
    )
    if isinstance(notice, MasterRunPlanApplied):
        runs = runs.where(
            DirectorMasterRun.id == notice.run_id,
            DirectorMasterRun.current_plan_id == notice.plan_id,
            DirectorMasterRun.control_epoch == notice.control_epoch,
        )
    elif isinstance(notice, MasterRunChanged):
        if notice.status != "waiting" or notice.desired_state != "run":
            return []
        # Delivery progress emits this notice too. Only an explicit resume
        # receipt may wake a fresh check at the newly authorized epoch.
        resumed = await session.scalar(select(DirectorMasterRunControlReceipt.id).where(
            DirectorMasterRunControlReceipt.master_run_id == notice.run_id,
            DirectorMasterRunControlReceipt.project_id == event.project_id,
            DirectorMasterRunControlReceipt.result_revision == notice.revision,
            DirectorMasterRunControlReceipt.operation == "resume",
        ))
        if resumed is None:
            return []
        runs = runs.where(
            DirectorMasterRun.id == notice.run_id,
            DirectorMasterRun.control_epoch == notice.control_epoch,
        )
    elif not (
        isinstance(notice, (ExecutionAccepted, ExecutionChanged, FormalSelected, ProposalDecided))
        or isinstance(notice, (DeliveryFactsChanged, ProjectChanged))
        and notice.project_id == event.project_id
    ):
        return []
    return [
        DeliveryPlanRef(
            master_run_id=run.id, plan_id=run.current_plan_id, control_epoch=run.control_epoch,
        )
        for run in await session.scalars(runs.order_by(DirectorMasterRun.id))
        if run.current_plan_id is not None
    ]


async def _observe_delivery(session: AsyncSession, *, event: ProductionEvent) -> None:
    scopes = await _delivery_scopes(session, event)
    payload = event.payload
    resumed = isinstance(payload, MasterRunChanged) and payload.desired_state == "run"
    if not scopes and not isinstance(payload, ExecutionChanged) and not resumed:
        return
    owner = (await session.execute(
        select(Project, User)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(Project.id == event.project_id, Project.deleted_at.is_(None))
    )).one_or_none()
    if owner is None:
        return
    project, actor = owner
    if isinstance(payload, ExecutionChanged):
        from app.director.flow_production import observe_production_flow

        await observe_production_flow(
            session, project_id=project.id, node_run_id=payload.node_run_id,
            actor_id=actor.id, read_execution=ProductionFacts(session).flow_observation,
        )
    elif isinstance(payload, MasterRunChanged) and resumed:
        from app.director.flow_production import observe_resumed_production

        await observe_resumed_production(
            session, project_id=project.id, actor_id=actor.id, run_id=payload.run_id,
            read_execution=ProductionFacts(session).flow_observation,
        )
    if not scopes:
        return
    service = MasterRunService(session, actor=actor, project=project)
    production = ProductionFacts(session)
    delivery_verifier, slot_verifier = production.delivery_verifiers()
    work_production, work_edit, work_references = production.work_delivery_verifiers()
    for scope in scopes:
        await service.verify_delivery(
            scope=scope, delivery_verifier=delivery_verifier, slot_verifier=slot_verifier,
            work_production=work_production, work_edit=work_edit,
            work_references=work_references,
        )


def promo_delivery_readers(session: AsyncSession) -> tuple[DeliveryVerifier, WorkReferenceReader]:
    facts = ProductionFacts(session)
    reader, _ = facts.delivery_verifiers()
    _, _, references = facts.work_delivery_verifiers()
    return reader, references


async def _enqueue_runtime_event(
    session: AsyncSession, *, event: ProductionEvent,
) -> None:
    payload = event.payload
    if not isinstance(payload, (ExecutionChanged, FormalSelected, ProposalDecided)):
        return
    statement = select(DirectorTurn).where(
        DirectorTurn.project_id == event.project_id,
        DirectorTurn.runtime_execution_id.is_not(None),
        DirectorTurn.runtime_revision.is_not(None),
    )
    if isinstance(payload, ProposalDecided):
        statement = statement.where(
            DirectorTurn.proposal_id == payload.proposal_id,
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
            tracking = await ProductionFacts(session).tracking(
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
