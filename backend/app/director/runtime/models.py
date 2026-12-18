"""Engine binding, lease fencing and durable resume claims for Director runtime."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.base import Base
from app.shared.db_types import HASH_64, JSON_DOCUMENT

CHECKPOINT_REF_SQL = """
    checkpoint_ref IS NULL OR (
        jsonb_typeof(checkpoint_ref) = 'object'
        AND checkpoint_ref->>'thread_id' =
            'dramaforge:' || project_id || ':' || turn_id || ':' || runtime_execution_id ||
            ':epoch:' || (checkpoint_ref->>'lease_epoch')
        AND length(checkpoint_ref->>'thread_id') <= 240
        AND length(checkpoint_ref->>'checkpoint_ns') <= 120
        AND length(checkpoint_ref->>'checkpoint_id') BETWEEN 1 AND 200
        AND (checkpoint_ref->>'state_hash') ~ '^[a-f0-9]{64}$'
        AND checkpoint_ref->>'engine_version' = engine_version
        AND checkpoint_ref->>'state_schema_version' = state_schema_version
        AND state_schema_version IN ('director-agent-v2', 'director-runtime-state-v2')
        AND jsonb_typeof(checkpoint_ref->'lease_epoch') = 'number'
        AND (checkpoint_ref->>'lease_epoch') ~ '^[1-9][0-9]*$'
        AND jsonb_typeof(checkpoint_ref->'runtime_revision') = 'number'
        AND (checkpoint_ref->>'runtime_revision') ~ '^[1-9][0-9]*$'
    ) IS TRUE
"""
SIGNAL_OUTCOME_SQL = """
    (outcome IS NULL AND settled_at IS NULL AND applied_runtime_revision IS NULL) OR
    (outcome = 'applied' AND settled_at IS NOT NULL AND applied_runtime_revision > 0) OR
    (outcome = 'obsolete' AND settled_at IS NOT NULL AND
        (applied_runtime_revision IS NULL OR applied_runtime_revision > 0))
"""


class DirectorRuntimeControl(Base):
    __tablename__ = "director_runtime_controls"
    __table_args__ = (
        ForeignKeyConstraint(
            ["turn_id", "project_id"],
            ["director_turns.id", "director_turns.project_id"],
            ondelete="CASCADE",
            name="fk_director_runtime_control_turn_scope",
        ),
        UniqueConstraint("turn_id", name="uq_director_runtime_control_turn"),
        UniqueConstraint(
            "runtime_execution_id", "project_id",
            name="uq_director_runtime_control_execution_scope",
        ),
        CheckConstraint("revision > 0", name="ck_director_runtime_control_revision"),
        CheckConstraint("lease_epoch >= 0", name="ck_director_runtime_control_epoch"),
        CheckConstraint(
            "status IN ('active','waiting','stopped','completed','failed','stale')",
            name="ck_director_runtime_control_status",
        ),
        CheckConstraint(
            "(lease_owner IS NULL AND lease_expires_at IS NULL) OR "
            "(lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_director_runtime_control_lease",
        ),
        CheckConstraint(
            CHECKPOINT_REF_SQL, name="ck_director_runtime_checkpoint_ref",
        ).ddl_if(dialect="postgresql"),
    )

    runtime_execution_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(nullable=False)
    turn_id: Mapped[UUID] = mapped_column(nullable=False)
    engine_version: Mapped[str] = mapped_column(String(120), nullable=False)
    state_schema_version: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    lease_owner: Mapped[str | None] = mapped_column(String(160))
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkpoint_ref: Mapped[dict[str, object] | None] = mapped_column(JSON_DOCUMENT)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False,
    )


class DirectorRuntimeSignalClaim(Base):
    __tablename__ = "director_runtime_signal_claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["runtime_execution_id", "project_id"],
            [
                "director_runtime_controls.runtime_execution_id",
                "director_runtime_controls.project_id",
            ],
            ondelete="CASCADE",
            name="fk_director_runtime_signal_execution_scope",
        ),
        CheckConstraint("expected_revision > 0", name="ck_director_runtime_signal_revision"),
        CheckConstraint("lease_epoch > 0", name="ck_director_runtime_signal_epoch"),
        CheckConstraint(
            f"({SIGNAL_OUTCOME_SQL}) IS TRUE", name="ck_director_runtime_signal_outcome",
        ),
    )

    signal_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID] = mapped_column(nullable=False)
    runtime_execution_id: Mapped[UUID] = mapped_column(primary_key=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_id: Mapped[UUID] = mapped_column(nullable=False)
    expected_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    lease_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    request_hash: Mapped[str | None] = mapped_column(HASH_64)
    outcome: Mapped[str | None] = mapped_column(String(16))
    applied_runtime_revision: Mapped[int | None] = mapped_column(Integer)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )


class DirectorRuntimeWakeup(Base):
    __tablename__ = "director_runtime_wakeups"
    __table_args__ = (
        ForeignKeyConstraint(
            ["runtime_execution_id", "project_id"],
            [
                "director_runtime_controls.runtime_execution_id",
                "director_runtime_controls.project_id",
            ],
            ondelete="CASCADE",
            name="fk_director_runtime_wakeup_execution_scope",
        ),
        UniqueConstraint(
            "project_id", "dedupe_key", name="uq_director_runtime_wakeup_dedupe",
        ),
        CheckConstraint(
            "kind IN ('start','resume','stop','recovery')",
            name="ck_director_runtime_wakeup_kind",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND attempt_count <= 5",
            name="ck_director_runtime_wakeup_attempts",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(nullable=False)
    runtime_execution_id: Mapped[UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict,
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dead_letter_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False,
    )


Index(
    "ix_director_runtime_wakeups_pending",
    DirectorRuntimeWakeup.__table__.c.next_attempt_at,
    DirectorRuntimeWakeup.__table__.c.id,
    postgresql_where=(
        DirectorRuntimeWakeup.__table__.c.completed_at.is_(None)
        & DirectorRuntimeWakeup.__table__.c.dead_letter_at.is_(None)
    ),
)


__all__ = [
    "DirectorRuntimeControl",
    "DirectorRuntimeSignalClaim",
    "DirectorRuntimeWakeup",
]
