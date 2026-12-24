"""Fence Director Agent leases and settle the receipts of interrupted turns."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.director.agent_audit import AgentToolAudit
from app.director.agent_contracts import fingerprint
from app.director.agent_harness import AgentHalt, make_halt_receipt
from app.director.agent_queue import release_agent_successor
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.runtime.control import DirectorRuntimeControlService, RuntimeLease, database_time
from app.director.runtime.heartbeat import LeaseHeartbeat
from app.director.runtime.versions import AGENT_V1, bound_state
from app.director.turn_models import DirectorTurn
from app.director.turn_service import TERMINAL_TURN_STATUSES
from app.shared.errors import ConflictError, NotFoundError


@dataclass(frozen=True)
class AgentLease:
    token: UUID | None = None
    runtime: RuntimeLease | None = None
    heartbeat: LeaseHeartbeat | None = None

    def check_heartbeat(self) -> None:
        if self.heartbeat is not None:
            try:
                self.heartbeat.check()
            except ConflictError as exc:
                raise AgentHalt("lease_lost") from exc

    @asynccontextmanager
    async def renewing(self) -> AsyncIterator[None]:
        if self.heartbeat is None:
            yield
        else:
            async with self.heartbeat.running():
                yield


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _now() -> datetime:
    return datetime.now(UTC)


def release_agent_v1(turn: DirectorTurn) -> None:
    turn.agent_lease_token = None
    turn.agent_lease_expires_at = None
    turn.agent_control_epoch += 1


async def owns_agent_lease(
    session: AsyncSession, turn: DirectorTurn, lease: AgentLease,
) -> bool:
    if turn.status != "thinking":
        return False
    if lease.runtime is None:
        return lease.token is not None and turn.agent_lease_token == lease.token
    try:
        await DirectorRuntimeControlService(session).check(lease.runtime)
    except (ConflictError, NotFoundError):
        return False
    return True


async def recover_expired(
    session: AsyncSession,
    *,
    project_id: UUID,
    turn: DirectorTurn,
) -> bool:
    """Fail-stop an unowned Turn; never resume it or resubmit a text request.

    Queue wait is independent of the execution deadline. An expired worker
    lease leaves possibly billed requests as ``unknown_submission``.
    """
    if turn.status in TERMINAL_TURN_STATUSES:
        changed = await settle_interrupted_calls(session, project_id=project_id, turn=turn)
        if changed:
            turn.revision += 1
        return await release_agent_successor(session, turn) or changed
    if turn.status == "queued":
        return await fail_expired_agent_turn(session, project_id=project_id, turn=turn)
    managed_lease = bound_state(turn) != AGENT_V1
    if managed_lease:
        if not await DirectorRuntimeControlService(session).fail_if_expired(
            turn, respect_turn_deadline="execution_started_at" not in turn.response_summary,
        ):
            return False
    elif turn.agent_lease_expires_at and utc(turn.agent_lease_expires_at) > _now():
        return False
    turn.status = "failed"
    await settle_interrupted_calls(session, project_id=project_id, turn=turn)
    turn.wait_reason = (
        "unknown_submission" if turn.transport_status == "unknown_submission" else "interrupted"
    )
    turn.last_error = "The Agent turn lost its worker lease; it is not resumed automatically."
    if not managed_lease:
        release_agent_v1(turn)
    turn.revision += 1
    await release_agent_successor(session, turn)
    return True


async def fail_expired_agent_turn(
    session: AsyncSession,
    *,
    project_id: UUID,
    turn: DirectorTurn,
) -> bool:
    if (
        turn.status != "queued" or turn.deadline is None
        or utc(turn.deadline) > await database_time(session)
    ):
        return False
    if bound_state(turn) != AGENT_V1:
        await DirectorRuntimeControlService(session).fail_if_expired(turn)
    else:
        release_agent_v1(turn)
    turn.status = "failed"
    turn.wait_reason = "deadline_exceeded"
    turn.last_error = "The accepted Agent request expired before a worker adopted it."
    turn.revision += 1
    await settle_interrupted_calls(session, project_id=project_id, turn=turn)
    await release_agent_successor(session, turn)
    return True


async def finish_failed_agent_turn(
    session: AsyncSession,
    *,
    project_id: UUID,
    turn: DirectorTurn,
    lease: AgentLease,
    reason: str,
) -> None:
    """Fail a Turn this worker owns; a late owner never overrides another epoch."""
    if not await owns_agent_lease(session, turn, lease):
        return
    terminal: Literal["failed", "stale"] = "stale" if reason == "context_stale" else "failed"
    if lease.runtime is not None:
        await DirectorRuntimeControlService(session).settle(lease.runtime, runtime_status=terminal)
    else:
        release_agent_v1(turn)
    turn.status = terminal
    turn.wait_reason = reason
    turn.last_error = f"Director Agent turn stopped: {reason}."
    turn.output_snapshot = {
        **turn.output_snapshot,
        "halt_receipt": make_halt_receipt(reason, "preparation").model_dump(mode="json"),
    }
    turn.output_hash = fingerprint(turn.output_snapshot)
    turn.revision += 1
    await settle_interrupted_calls(session, project_id=project_id, turn=turn)
    await release_agent_successor(session, turn)


async def settle_interrupted_calls(
    session: AsyncSession,
    *,
    project_id: UUID,
    turn: DirectorTurn,
) -> bool:
    """Commit interruption evidence with the Turn, without waiting for its old handler.

    A stop does not revoke an already submitted request. Its unknown outcome can
    still be completed by a late response; the terminal Turn cannot revive. The
    caller holds the Turn lock before any Invocation/ToolCall lock.
    """
    calls = list(
        await session.scalars(
            select(DirectorInvocation)
            .where(
                DirectorInvocation.project_id == project_id,
                DirectorInvocation.turn_id == turn.id,
                DirectorInvocation.status.in_(("submission_started", "unknown_submission")),
            )
            .order_by(DirectorInvocation.id)
        )
    )
    changed = False
    for call in calls:
        if call.status == "submission_started":
            await InvocationService(session).mark_unknown(
                project_id=project_id,
                invocation_id=call.id,
            )
            changed = True
    if calls:
        changed = changed or turn.transport_status != "unknown_submission"
        changed = changed or turn.cost_status != "unknown" or turn.provider_cost is not None
        turn.transport_status = "unknown_submission"
        turn.cost_status = "unknown"
        turn.provider_cost = None
    settled = await AgentToolAudit(session).settle(
        project_id=project_id,
        turn_id=turn.id,
        status="cancelled" if turn.status == "cancelled" else "failed",
    )
    return changed or settled > 0
