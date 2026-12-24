"""Reconcile waiting runtime turns from canonical production facts."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.director_runtime import ResumeSignal, RuntimeScope
from app.contracts.production_facts import ExecutionTrackingReader
from app.director.proposal_models import DirectorProposalItem
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.runtime.versions import WORKFLOW_STEPS
from app.director.runtime.wakeups import DirectorRuntimeWakeupService
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog

_SUCCESS = frozenset(
    {"succeeded", "completed", "cached", "completed_after_cancel", "late_completed"}
)
_FAILURE = frozenset({"failed", "cancelled"})


class DirectorRuntimeFactReconciler:
    """Schedule the next durable signal from facts already committed by the app."""

    def __init__(
        self, session: AsyncSession, *, read_tracking: ExecutionTrackingReader,
    ) -> None:
        self._session = session
        self._read_tracking = read_tracking

    async def reconcile(self, turn: DirectorTurn) -> DirectorRuntimeWakeup | None:
        if (
            turn.state_schema_version != WORKFLOW_STEPS
            or turn.runtime_execution_id is None
            or turn.runtime_revision is None
        ):
            return None
        reason: Literal["production_fact", "user_decision"]
        event: EventLog | None
        if turn.status == "awaiting_user" and turn.wait_reason == "proposal_decision":
            if turn.proposal_id is None or await self._session.scalar(
                select(DirectorProposalItem.id).where(
                    DirectorProposalItem.project_id == turn.project_id,
                    DirectorProposalItem.proposal_id == turn.proposal_id,
                    DirectorProposalItem.status == "pending",
                ).limit(1)
            ) is not None:
                return None
            reason = "user_decision"
            event = await self._proposal_event(turn)
        elif len(turn.node_run_ids or []) == 1:
            run_id = UUID(str(turn.node_run_ids[0]))
            tracking = await self._read_tracking(project_id=turn.project_id, run_id=run_id)
            if turn.status == "awaiting_execution" and tracking.status in _SUCCESS | _FAILURE:
                reason = "production_fact"
                event = await self._execution_event(turn, run_id=run_id)
            elif (
                turn.status == "awaiting_user" and turn.wait_reason == "confirm_candidate"
                and tracking.result_artifact_id is not None
            ):
                reason = "user_decision"
                event = await self._formal_event(
                    turn, artifact_id=tracking.result_artifact_id, stage=tracking.stage,
                )
            else:
                return None
        else:
            return None
        if event is None:
            return None
        signal = ResumeSignal(
            scope=RuntimeScope(
                workspace_id=turn.workspace_id,
                project_id=turn.project_id,
                actor_id=turn.actor_id,
            ),
            turn_id=turn.id,
            signal_id=event.event_id,
            reason=reason,
            reference_id=event.event_id,
            expected_revision=turn.runtime_revision,
        )
        return await DirectorRuntimeWakeupService(self._session).enqueue_resume(
            signal,
            runtime_execution_id=turn.runtime_execution_id,
        )

    async def _proposal_event(self, turn: DirectorTurn) -> EventLog | None:
        rows = await self._session.scalars(select(EventLog).where(
            EventLog.project_id == turn.project_id, EventLog.actor_id == turn.actor_id,
            EventLog.event_type == "proposal_decided",
            EventLog.payload["notice"]["proposal_id"].as_string() == str(turn.proposal_id),
        ).order_by(EventLog.occurred_at.desc(), EventLog.event_id.desc()).limit(1))
        return rows.first()

    async def _execution_event(self, turn: DirectorTurn, *, run_id: UUID) -> EventLog | None:
        return (
            await self._session.scalars(
                select(EventLog)
                .where(
                    EventLog.project_id == turn.project_id,
                    EventLog.actor_id == turn.actor_id,
                    EventLog.event_type == "execution_changed",
                    EventLog.payload["notice"]["node_run_id"].as_string() == str(run_id),
                )
                .order_by(EventLog.occurred_at.desc(), EventLog.event_id.desc())
                .limit(1)
            )
        ).first()

    async def _formal_event(
        self,
        turn: DirectorTurn,
        *,
        artifact_id: UUID,
        stage: str,
    ) -> EventLog | None:
        return (
            await self._session.scalars(
                select(EventLog)
                .where(
                    EventLog.project_id == turn.project_id,
                    EventLog.actor_id == turn.actor_id,
                    EventLog.event_type == "formal_selected",
                    EventLog.payload["notice"]["shot_id"].as_string() == str(turn.scope_entity_id),
                    EventLog.payload["notice"]["artifact_id"].as_string() == str(artifact_id),
                    EventLog.payload["notice"]["stage"].as_string() == stage,
                )
                .order_by(EventLog.occurred_at.desc(), EventLog.event_id.desc())
                .limit(1)
            )
        ).first()


__all__ = ["DirectorRuntimeFactReconciler"]
