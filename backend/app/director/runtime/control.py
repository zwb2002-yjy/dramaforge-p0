"""Database lease, fencing and signal claims for one Director engine execution."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope
from app.contracts.director_runtime import ResumeSignal
from app.director.agent_audit import fingerprint
from app.director.runtime.checkpoint_refs import CheckpointRef, validate_reference
from app.director.runtime.models import DirectorRuntimeControl, DirectorRuntimeSignalClaim
from app.director.runtime.versions import AGENT_V2, WORKFLOW_STEPS, WORKFLOW_V2, bound_state
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError


class RuntimeLease(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: UUID
    turn_id: UUID
    runtime_execution_id: UUID
    worker_id: str = Field(min_length=1, max_length=160)
    epoch: int = Field(ge=1)
    expires_at: datetime


class StepTicket(BaseModel):
    """Fence captured by a short admission transaction before a graph step runs.

    The row lock is never held across the step itself (model/tool/network work),
    so a slow step cannot block control or recovery. The ticket records the epoch
    and row revision the worker observed; ``commit_step`` refuses to write when
    either moved, which is how late results from a fenced worker are dropped.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: UUID
    turn_id: UUID
    runtime_execution_id: UUID
    worker_id: str = Field(min_length=1, max_length=160)
    epoch: int = Field(ge=0)
    revision: int = Field(ge=1)


async def database_time(session: AsyncSession) -> datetime:
    clock = (func.clock_timestamp() if session.get_bind().dialect.name == "postgresql"
             else func.current_timestamp())
    current = await session.scalar(select(clock))
    assert isinstance(current, datetime)
    return current.astimezone(UTC) if current.tzinfo else current.replace(tzinfo=UTC)


def _validate_ttl(ttl: timedelta) -> None:
    if ttl <= timedelta(0) or ttl > timedelta(minutes=5):
        raise ValidationAppError("Invalid Director runtime lease request")


class DirectorRuntimeControlService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def bind(
        self,
        *,
        project_id: UUID,
        turn_id: UUID,
        engine_version: str,
        state_schema_version: str,
    ) -> DirectorRuntimeControl:
        require_project_scope(self._session, project_id)
        if not engine_version or not state_schema_version:
            raise ValidationAppError("Director engine binding requires exact versions")
        turn = await self._session.scalar(
            select(DirectorTurn).where(
                DirectorTurn.id == turn_id,
                DirectorTurn.project_id == project_id,
            ).with_for_update().execution_options(populate_existing=True)
        )
        if turn is None:
            raise NotFoundError("Director turn not found")
        if turn.runtime_execution_id is not None:
            row = await self._get(
                project_id=project_id,
                runtime_execution_id=turn.runtime_execution_id,
                lock=True,
            )
            if (
                row.turn_id != turn_id
                or row.engine_version != engine_version
                or row.state_schema_version != state_schema_version
                or turn.engine_version != engine_version
                or turn.state_schema_version != state_schema_version
            ):
                raise ConflictError(
                    "Director turn engine binding is immutable",
                    details={"code": "DIRECTOR_ENGINE_BINDING_CONFLICT"},
                )
            return row
        if turn.engine_version is not None or turn.state_schema_version is not None:
            raise ConflictError(
                "Director turn has an incomplete engine binding",
                details={"code": "DIRECTOR_ENGINE_BINDING_INVALID"},
            )
        execution_id = uuid4()
        turn.engine_version = engine_version
        turn.state_schema_version = state_schema_version
        turn.runtime_execution_id = execution_id
        row = DirectorRuntimeControl(
            runtime_execution_id=execution_id,
            project_id=project_id,
            turn_id=turn_id,
            engine_version=engine_version,
            state_schema_version=state_schema_version,
            status="active",
            revision=1,
            lease_epoch=0,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def claim(
        self,
        *,
        project_id: UUID,
        runtime_execution_id: UUID,
        worker_id: str,
        ttl: timedelta = timedelta(seconds=45),
        now: datetime | None = None,
    ) -> RuntimeLease:
        if not worker_id or len(worker_id) > 160:
            raise ValidationAppError("Invalid Director runtime lease request")
        _validate_ttl(ttl)
        row = await self._get(
            project_id=project_id,
            runtime_execution_id=runtime_execution_id,
            lock=True,
        )
        current_time = now or await database_time(self._session)
        if row.stop_requested_at is not None or row.status in {
            "stopped", "completed", "failed", "stale",
        }:
            raise ConflictError(
                "Director runtime execution cannot be claimed",
                details={"code": "DIRECTOR_RUNTIME_STOPPED", "status": row.status},
            )
        expires = self._normalized(row.lease_expires_at)
        if row.lease_owner == worker_id and expires is not None and expires > current_time:
            return self._lease(row)
        if row.lease_owner is not None and expires is not None and expires > current_time:
            raise ConflictError(
                "Director runtime execution is leased by another worker",
                details={"code": "DIRECTOR_RUNTIME_LEASE_HELD"},
            )
        row.lease_owner = worker_id
        row.lease_epoch += 1
        row.lease_expires_at = current_time + ttl
        row.status = "active"
        row.revision += 1
        await self._session.flush()
        return self._lease(row)

    async def heartbeat(self, lease: RuntimeLease, *, ttl: timedelta) -> RuntimeLease:
        """Extend the same active epoch without changing the step's CAS revision."""
        _validate_ttl(ttl)
        row = await self.check(lease)
        current = await database_time(self._session)
        row.lease_expires_at = current + ttl
        await self._session.flush()
        return self._lease(row)

    async def check(self, lease: RuntimeLease) -> DirectorRuntimeControl:
        row = await self._get(
            project_id=lease.project_id, runtime_execution_id=lease.runtime_execution_id, lock=True,
        )
        self._assert_owner(row, lease.turn_id, lease.worker_id, lease.epoch)
        if not self._active(row, await database_time(self._session)):
            raise self._stale_lease()
        return row

    async def begin_step(self, lease: RuntimeLease) -> StepTicket:
        """Short admission: verify the lease, then let the caller commit and run.

        No row lock survives this call, so a graph step (including model and tool
        work) never holds a database lock and cannot block control operations.
        """
        row = await self.check(lease)
        return StepTicket(
            project_id=row.project_id,
            turn_id=row.turn_id,
            runtime_execution_id=row.runtime_execution_id,
            worker_id=lease.worker_id,
            epoch=row.lease_epoch,
            revision=row.revision,
        )

    async def commit_step(
        self, ticket: StepTicket, *, runtime_status: str,
        checkpoint_ref: CheckpointRef | None = None,
    ) -> DirectorRuntimeControl:
        """Short publication: refused when the epoch or row moved while the step ran."""
        row = await self._get(
            project_id=ticket.project_id,
            runtime_execution_id=ticket.runtime_execution_id,
            lock=True,
        )
        if (
            row.revision != ticket.revision
            or not self._active(row, await database_time(self._session))
            or row.turn_id != ticket.turn_id
            or row.lease_owner != ticket.worker_id
            or row.lease_epoch != ticket.epoch
        ):
            # A stop, a new lease epoch or any concurrent control write wins over
            # this worker's late result; the caller records nothing for it.
            raise ConflictError(
                "Director runtime step result is fenced",
                details={
                    "code": "DIRECTOR_RUNTIME_LEASE_STALE",
                    "epoch": row.lease_epoch,
                    "revision": row.revision,
                },
            )
        self._finish(row, runtime_status, checkpoint_ref)
        await self._session.flush()
        return row

    async def release_waiting(self, lease: RuntimeLease) -> DirectorRuntimeControl:
        return await self.settle(lease, runtime_status="awaiting_user")

    async def settle(
        self, lease: RuntimeLease, *, runtime_status: str,
        checkpoint_ref: CheckpointRef | None = None,
    ) -> DirectorRuntimeControl:
        row = await self.check(lease)
        self._finish(row, runtime_status, checkpoint_ref)
        await self._session.flush()
        return row

    @staticmethod
    def _finish(
        row: DirectorRuntimeControl, status: str, checkpoint_ref: CheckpointRef | None = None,
    ) -> None:
        if checkpoint_ref is not None:
            validate_reference(row, checkpoint_ref)
            if checkpoint_ref.lease_epoch != row.lease_epoch:
                raise DirectorRuntimeControlService._stale_lease()
            row.checkpoint_ref = checkpoint_ref.model_dump(mode="json")
        row.lease_owner = None
        row.lease_expires_at = None
        row.status = {
            "completed": "completed",
            "failed": "failed",
            "cancelled": "stopped",
            "stale": "stale",
        }.get(status, "waiting")
        row.revision += 1

    async def for_turn(self, turn: DirectorTurn, *, lock: bool = False) -> DirectorRuntimeControl:
        bound_state(turn)
        assert turn.runtime_execution_id is not None
        row = await self._get(
            project_id=turn.project_id, runtime_execution_id=turn.runtime_execution_id, lock=lock,
        )
        if (
            row.turn_id != turn.id or row.engine_version != turn.engine_version
            or row.state_schema_version != turn.state_schema_version
        ):
            raise ConflictError(
                "Director runtime has a different immutable binding",
                details={"code": "DIRECTOR_ENGINE_BINDING_CONFLICT"},
            )
        return row

    async def fail_if_expired(
        self, turn: DirectorTurn, *, respect_turn_deadline: bool = True,
    ) -> bool:
        row = await self.for_turn(turn, lock=True)
        now = await database_time(self._session)
        deadline = self._normalized(turn.deadline)
        if self._active(row, now) and (
            not respect_turn_deadline or deadline is None or deadline > now
        ):
            return False
        if row.status not in {"stopped", "completed", "failed", "stale"}:
            self._finish(row, "failed")
        await self._session.flush()
        return True

    async def request_stop(
        self, *, project_id: UUID, runtime_execution_id: UUID,
    ) -> DirectorRuntimeControl:
        row = await self._get(
            project_id=project_id,
            runtime_execution_id=runtime_execution_id,
            lock=True,
        )
        if row.stop_requested_at is None:
            row.stop_requested_at = await database_time(self._session)
            row.status = "stopped"
            row.lease_owner = None
            row.lease_expires_at = None
            row.revision += 1
            await self._session.flush()
        return row

    async def mark_project_stale(self, *, project_id: UUID) -> int:
        """Fence existing executions while the caller owns project invalidation."""
        changed = await self._session.execute(
            update(DirectorRuntimeControl)
            .where(
                DirectorRuntimeControl.project_id == project_id,
                DirectorRuntimeControl.status.in_(("active", "waiting")),
            )
            .values(
                status="stale", lease_owner=None, lease_expires_at=None,
                revision=DirectorRuntimeControl.revision + 1,
            )
            .returning(DirectorRuntimeControl.runtime_execution_id)
        )
        return len(changed.scalars().all())

    async def claim_signal(self, *, signal: ResumeSignal, lease: RuntimeLease) -> bool:
        if signal.scope.project_id != lease.project_id or signal.turn_id != lease.turn_id:
            raise NotFoundError("Director runtime execution not found")
        row = await self.check(lease)
        existing = await self._session.scalar(
            select(DirectorRuntimeSignalClaim).where(
                DirectorRuntimeSignalClaim.signal_id == signal.signal_id,
                DirectorRuntimeSignalClaim.project_id == lease.project_id,
                DirectorRuntimeSignalClaim.runtime_execution_id == lease.runtime_execution_id,
            )
        )
        if existing is not None:
            self._require_same_signal(existing, signal)
            if existing.outcome is None and row.state_schema_version == WORKFLOW_STEPS:
                existing.lease_epoch = lease.epoch
                await self._session.flush()
            return False
        claim = DirectorRuntimeSignalClaim(
            signal_id=signal.signal_id,
            project_id=lease.project_id,
            runtime_execution_id=lease.runtime_execution_id,
            reason=signal.reason,
            reference_id=signal.reference_id,
            expected_revision=signal.expected_revision,
            lease_epoch=lease.epoch,
            request_hash=(
                fingerprint(signal.model_dump(mode="json"))
                if row.state_schema_version in {AGENT_V2, WORKFLOW_STEPS, WORKFLOW_V2} else None
            ),
        )
        try:
            async with self._session.begin_nested():
                self._session.add(claim)
                await self._session.flush()
            return True
        except IntegrityError:
            existing = await self._session.scalar(
                select(DirectorRuntimeSignalClaim).where(
                    DirectorRuntimeSignalClaim.signal_id == signal.signal_id,
                    DirectorRuntimeSignalClaim.project_id == lease.project_id,
                    DirectorRuntimeSignalClaim.runtime_execution_id == lease.runtime_execution_id,
                )
            )
            if existing is None:
                return False
            self._require_same_signal(existing, signal)
            return False

    async def signal_claimed(
        self, *, signal: ResumeSignal, runtime_execution_id: UUID,
    ) -> bool:
        existing = await self._session.scalar(
            select(DirectorRuntimeSignalClaim).where(
                DirectorRuntimeSignalClaim.signal_id == signal.signal_id,
                DirectorRuntimeSignalClaim.project_id == signal.scope.project_id,
                DirectorRuntimeSignalClaim.runtime_execution_id == runtime_execution_id,
            )
        )
        if existing is None:
            return False
        self._require_same_signal(existing, signal)
        return True

    async def signal_outcome(
        self, *, signal: ResumeSignal, runtime_execution_id: UUID,
    ) -> str | None:
        existing = await self._signal_row(signal, runtime_execution_id)
        return existing.outcome if existing is not None else None

    async def settle_signal(
        self, *, signal: ResumeSignal, runtime_execution_id: UUID,
        revision: int, obsolete: bool = False, lease_epoch: int | None = None,
    ) -> None:
        """Settle a claim while the caller holds the Control lock for this epoch."""
        row = await self._signal_row(signal, runtime_execution_id)
        if row is None or (lease_epoch is not None and lease_epoch != row.lease_epoch):
            raise self._stale_lease()
        if row.outcome is None:
            row.outcome = "obsolete" if obsolete else "applied"
            row.applied_runtime_revision = revision
            row.settled_at = await database_time(self._session)
            await self._session.flush()

    async def _signal_row(
        self, signal: ResumeSignal, execution_id: UUID,
    ) -> DirectorRuntimeSignalClaim | None:
        row = await self._session.get(
            DirectorRuntimeSignalClaim, (signal.signal_id, execution_id),
            populate_existing=True,
        )
        if row is not None:
            if row.project_id != signal.scope.project_id:
                raise NotFoundError("Director runtime signal not found")
            self._require_same_signal(row, signal)
        return row

    @staticmethod
    def _require_same_signal(
        existing: DirectorRuntimeSignalClaim, signal: ResumeSignal,
    ) -> None:
        if (
            existing.reason != signal.reason
            or existing.reference_id != signal.reference_id
            or existing.expected_revision != signal.expected_revision
            or (existing.request_hash is not None
                and existing.request_hash != fingerprint(signal.model_dump(mode="json")))
        ):
            raise ConflictError(
                "Director resume signal identity was reused",
                details={"code": "DIRECTOR_RESUME_SIGNAL_CONFLICT"},
            ) from None

    async def _get(
        self, *, project_id: UUID, runtime_execution_id: UUID, lock: bool,
    ) -> DirectorRuntimeControl:
        require_project_scope(self._session, project_id)
        statement = select(DirectorRuntimeControl).where(
            DirectorRuntimeControl.runtime_execution_id == runtime_execution_id,
            DirectorRuntimeControl.project_id == project_id,
        ).execution_options(populate_existing=True)
        if lock:
            statement = statement.with_for_update()
        row = await self._session.scalar(statement)
        if row is None:
            raise NotFoundError("Director runtime execution not found")
        return row

    @classmethod
    def _assert_owner(
        cls, row: DirectorRuntimeControl, turn_id: UUID, worker_id: str, epoch: int,
    ) -> None:
        if (
            row.turn_id != turn_id or row.lease_owner != worker_id or row.lease_epoch != epoch
        ):
            raise cls._stale_lease()

    @classmethod
    def _active(cls, row: DirectorRuntimeControl, now: datetime) -> bool:
        expiry = cls._normalized(row.lease_expires_at)
        return (
            row.status == "active" and row.stop_requested_at is None
            and expiry is not None and expiry > now
        )

    @staticmethod
    def _stale_lease() -> ConflictError:
        return ConflictError(
            "Director runtime lease is stale",
            details={"code": "DIRECTOR_RUNTIME_LEASE_STALE"},
        )

    @staticmethod
    def _normalized(value: datetime | None) -> datetime | None:
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=UTC)

    @staticmethod
    def _lease(row: DirectorRuntimeControl) -> RuntimeLease:
        assert row.lease_owner is not None and row.lease_expires_at is not None
        return RuntimeLease(
            project_id=row.project_id,
            turn_id=row.turn_id,
            runtime_execution_id=row.runtime_execution_id,
            worker_id=row.lease_owner,
            epoch=row.lease_epoch,
            expires_at=row.lease_expires_at,
        )


__all__ = ["DirectorRuntimeControlService", "RuntimeLease", "StepTicket"]
