"""Durable, bounded Director decision turns.

A DirectorTurn is the Director-layer record for one request and its text-model
evidence. It references canonical proposal/production facts but never replaces
NodeRun, ProviderOperation, Artifact, or the editable Scene/Shot truth.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

# Same-domain leaf models are registered through this existing models entry so
# the shared registry keeps its single recorded director dependency.
from app.director.business_flow_models import (  # noqa: F401  (registration only)
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.master_run_models import (  # noqa: F401  (registration only)
    DirectorMasterRun,
    DirectorMasterRunControlReceipt,
    DirectorMasterRunPlan,
)
from app.shared.base import Base
from app.shared.db_types import CURRENCY_CODE, HASH_64, JSON_DOCUMENT

DIRECTOR_TURN_STATUSES = (
    "queued",
    "thinking",
    "awaiting_user",
    "awaiting_execution",
    "completed",
    "failed",
    "cancelled",
    "stale",
)


class DirectorTurn(Base):
    """One idempotent Director request, context snapshot, and text invocation."""

    __tablename__ = "director_turns"
    __table_args__ = (
        UniqueConstraint("id", "project_id", name="uq_director_turn_scope"),
        UniqueConstraint("project_id", "request_key", name="uq_director_turn_request"),
        UniqueConstraint(
            "id", "project_id", "workspace_id", "actor_id", "thread_id", "turn_kind",
            name="uq_director_turn_origin_identity",
        ),
        UniqueConstraint(
            "id", "master_run_id", "project_id", name="uq_director_turn_run_scope",
        ),
        UniqueConstraint(
            "id", "master_run_id", "plan_revision", "project_id",
            name="uq_director_turn_plan_scope",
        ),
        ForeignKeyConstraint(
            ["master_run_id", "project_id"],
            ["director_master_runs.id", "director_master_runs.project_id"],
            ondelete="NO ACTION", name="fk_director_turn_master_run",
            deferrable=True, initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["master_run_id", "plan_revision", "project_id"],
            ["director_master_run_plans.master_run_id", "director_master_run_plans.revision",
             "director_master_run_plans.project_id"],
            ondelete="NO ACTION", name="fk_director_turn_master_plan",
            deferrable=True, initially="DEFERRED",
        ),
        CheckConstraint(
            "(plan_revision IS NULL OR plan_revision > 0) AND "
            "(plan_revision IS NULL OR master_run_id IS NOT NULL)",
            name="ck_director_turn_master_plan",
        ),
        ForeignKeyConstraint(
            ["thread_id", "project_id"], ["director_threads.id", "director_threads.project_id"],
            ondelete="CASCADE", name="fk_director_turn_thread_scope",
        ),
        ForeignKeyConstraint(
            ["origin_agent_turn_id", "project_id"],
            ["director_turns.id", "director_turns.project_id"],
            ondelete="CASCADE", name="fk_director_turn_origin_scope",
        ),
        ForeignKeyConstraint(
            [
                "business_flow_step_attempt_id", "master_run_id", "plan_revision",
                "project_id", "scope_type", "scope_entity_id",
            ],
            [
                "director_business_flow_step_attempts.id",
                "director_business_flow_step_attempts.supervisor_run_id",
                "director_business_flow_step_attempts.plan_revision",
                "director_business_flow_step_attempts.project_id",
                "director_business_flow_step_attempts.scope_type",
                "director_business_flow_step_attempts.scope_entity_id",
            ],
            ondelete="NO ACTION", name="fk_director_turn_flow_attempt",
            deferrable=True, initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["task_root_message_id"], ["director_messages.id"],
            ondelete="SET NULL", name="fk_director_turn_task_root_message", use_alter=True,
        ),
        CheckConstraint("turn_kind IN ('agent','workflow')", name="ck_director_turn_kind"),
        CheckConstraint(
            "business_flow_step_attempt_id IS NULL OR "
            "(master_run_id IS NOT NULL AND plan_revision IS NOT NULL)",
            name="ck_director_turn_flow_attempt_scope",
        ),
        CheckConstraint("agent_control_epoch >= 0", name="ck_director_turn_control_epoch"),
        CheckConstraint("revision > 0", name="ck_director_turn_revision_positive"),
        CheckConstraint("step_count >= 0", name="ck_director_turn_step_count_nonnegative"),
        CheckConstraint(
            "schema_repair_count >= 0 AND schema_repair_count <= 1",
            name="ck_director_turn_schema_repair_bounded",
        ),
        CheckConstraint(
            "status IN ('queued','thinking','awaiting_user','awaiting_execution',"
            "'completed','failed','cancelled','stale')",
            name="ck_director_turn_status",
        ),
        CheckConstraint(
            "cost_status IN ('unknown','reported')",
            name="ck_director_turn_cost_status",
        ),
        CheckConstraint(
            "(engine_version IS NULL AND state_schema_version IS NULL AND "
            "runtime_execution_id IS NULL) OR (engine_version IS NOT NULL AND "
            "state_schema_version IS NOT NULL AND runtime_execution_id IS NOT NULL)",
            name="ck_director_turn_engine_binding",
        ),
        CheckConstraint(
            "runtime_revision IS NULL OR runtime_revision > 0",
            name="ck_director_turn_runtime_revision",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    actor_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    thread_id: Mapped[UUID | None] = mapped_column(nullable=True)
    turn_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="workflow", server_default="workflow"
    )
    origin_agent_turn_id: Mapped[UUID | None] = mapped_column(nullable=True)
    task_root_message_id: Mapped[UUID | None] = mapped_column(nullable=True)
    agent_control_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    agent_lease_token: Mapped[UUID | None] = mapped_column(nullable=True)
    agent_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stop_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scope_type: Mapped[str] = mapped_column(String(24), nullable=False)
    scope_entity_id: Mapped[UUID] = mapped_column(nullable=False)
    request_key: Mapped[str] = mapped_column(String(200), nullable=False)
    context_hash: Mapped[str] = mapped_column(HASH_64, nullable=False)
    input_versions: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    intent_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    model_resolution: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    transport_record_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    transport_status: Mapped[str] = mapped_column(String(32), nullable=False, default="created")
    engine_version: Mapped[str | None] = mapped_column(String(120))
    state_schema_version: Mapped[str | None] = mapped_column(String(120))
    runtime_execution_id: Mapped[UUID | None] = mapped_column(unique=True)
    runtime_revision: Mapped[int | None] = mapped_column(Integer)
    request_summary: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    response_summary: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    token_usage: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    provider_cost: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    cost_status: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    currency: Mapped[str] = mapped_column(CURRENCY_CODE, nullable=False, default="USD")
    output_hash: Mapped[str | None] = mapped_column(HASH_64, nullable=True)
    output_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued")
    wait_reason: Mapped[str | None] = mapped_column(String(80), nullable=True)
    interjections_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    proposal_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("director_proposals.id", ondelete="SET NULL"), nullable=True
    )
    master_run_id: Mapped[UUID | None] = mapped_column(nullable=True)
    plan_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    business_flow_step_attempt_id: Mapped[UUID | None] = mapped_column(nullable=True)
    dispatched_command_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    node_run_ids: Mapped[list[object]] = mapped_column(JSON_DOCUMENT, nullable=False, default=list)
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    schema_repair_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


Index(
    "ix_director_turns_thread",
    DirectorTurn.__table__.c.thread_id,
    DirectorTurn.__table__.c.created_at,
)
Index(
    "ix_director_turns_origin",
    DirectorTurn.__table__.c.origin_agent_turn_id,
)
Index(
    "ix_director_turns_scope",
    DirectorTurn.__table__.c.project_id,
    DirectorTurn.__table__.c.scope_type,
    DirectorTurn.__table__.c.scope_entity_id,
)
Index(
    "ix_director_turns_status",
    DirectorTurn.__table__.c.project_id,
    DirectorTurn.__table__.c.status,
    DirectorTurn.__table__.c.updated_at,
)


__all__ = ["DIRECTOR_TURN_STATUSES", "DirectorTurn"]
