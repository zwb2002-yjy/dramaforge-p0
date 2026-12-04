"""Execution-layer models for graph nodes, runs, artifacts and provider operations.

RLS policies land in S1-RLS-0.1. Product path must use Worker, not request-thread spike.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.shared.base import Base
from app.shared.db_types import CURRENCY_CODE, HASH_64, JSON_DOCUMENT

_node_type = Enum(
    "prompt_compose",
    "keyframe",
    "identity_review",
    "video",
    "video_review",
    "voice",
    "voice_concat",
    "subtitle",
    "composite",
    "continuity_review",
    "export",
    name="node_type",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)
_node_run_status = Enum(
    "queued",
    "running",
    "cancel_requested",
    "cached",
    "completed",
    "completed_after_cancel",
    "failed",
    "cancelled",
    name="node_run_status",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)
_artifact_type = Enum(
    "image",
    "video",
    "audio",
    "subtitle",
    "timeline",
    "export_package",
    "document",
    name="artifact_type",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)
_artifact_state = Enum(
    "quarantined",
    "available",
    "cold",
    "delete_requested",
    "deleted",
    name="artifact_state",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)
_provider_purpose = Enum(
    "primary",
    "schema_repair",
    "transport_retry",
    "provider_fallback",
    name="provider_operation_purpose",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)
_provider_status = Enum(
    "created",
    "submission_started",
    "submitted",
    "running",
    "cancel_requested",
    "cancelled",
    "succeeded",
    "failed",
    "timed_out",
    "unknown_submission",
    "rejected",
    name="provider_operation_status",
    create_constraint=False,
    native_enum=True,
    validate_strings=True,
)


class GraphNode(Base):
    __tablename__ = "graph_nodes"
    __table_args__ = (
        UniqueConstraint("graph_version_id", "node_key", name="uq_graph_nodes_version_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    graph_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_versions.id", ondelete="CASCADE"), nullable=False
    )
    node_key: Mapped[str] = mapped_column(String(120), nullable=False)
    node_type: Mapped[str] = mapped_column(
        _node_type.with_variant(String(40), "sqlite"), nullable=False
    )
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    input_schema: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    output_schema: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    config: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    cacheable: Mapped[bool] = mapped_column(nullable=False, default=True)
    latest_successful_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "node_runs.id",
            name="fk_graph_nodes_latest_successful_run",
            ondelete="SET NULL",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class GraphEdge(Base):
    __tablename__ = "graph_edges"
    __table_args__ = (
        UniqueConstraint(
            "graph_version_id",
            "upstream_node_id",
            "output_port",
            "downstream_node_id",
            "input_port",
            "position",
            name="graph_edges_graph_version_id_upstream_node_id_output_port_d_key",
        ),
        UniqueConstraint(
            "graph_version_id",
            "downstream_node_id",
            "input_port",
            "position",
            name="graph_edges_graph_version_id_downstream_node_id_input_port__key",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    graph_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_versions.id", ondelete="CASCADE"), nullable=False
    )
    upstream_node_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_nodes.id", ondelete="CASCADE"), nullable=False
    )
    output_port: Mapped[str] = mapped_column(String(80), nullable=False)
    downstream_node_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_nodes.id", ondelete="CASCADE"), nullable=False
    )
    input_port: Mapped[str] = mapped_column(String(80), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    required: Mapped[bool] = mapped_column(nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Artifact(Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "content_hash",
            "artifact_type",
            name="uq_artifacts_project_hash_type",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False
    )
    artifact_type: Mapped[str] = mapped_column(
        _artifact_type.with_variant(String(40), "sqlite"), nullable=False
    )
    storage_state: Mapped[str] = mapped_column(
        _artifact_state.with_variant(String(32), "sqlite"),
        nullable=False,
        default="quarantined",
    )
    object_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    content_hash: Mapped[str] = mapped_column(HASH_64, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(10, 3), nullable=True)
    produced_by_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "node_runs.id",
            name="fk_artifacts_produced_by_run",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        nullable=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(String(240), nullable=True)
    legal_hold: Mapped[bool] = mapped_column(nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class NodeRun(Base):
    __tablename__ = "node_runs"
    __table_args__ = (
        UniqueConstraint("project_id", "idempotency_key", name="uq_node_runs_idempotency"),
        UniqueConstraint("id", "project_id", name="uq_node_run_scope"),
        UniqueConstraint(
            "graph_node_id", "attempt_no", name="node_runs_graph_node_id_attempt_no_key"
        ),
        CheckConstraint(
            "(CAST(status AS TEXT) <> 'cached') OR reused_from_run_id IS NOT NULL",
            name="ck_node_runs_cached_reused",
        ),
        CheckConstraint(
            "(CAST(status AS TEXT) NOT IN ('completed', 'cached', 'completed_after_cancel')) "
            "OR result_artifact_id IS NOT NULL",
            name="ck_node_runs_completed_artifact",
        ),
        CheckConstraint(
            "(CAST(status AS TEXT) <> 'cached') OR (provider_cost = 0 AND platform_cost = 0)",
            name="ck_node_runs_cached_zero_cost",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    graph_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_versions.id", ondelete="RESTRICT"), nullable=False
    )
    graph_node_id: Mapped[UUID] = mapped_column(
        ForeignKey("graph_nodes.id", ondelete="RESTRICT"), nullable=False
    )
    parent_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("node_runs.id", ondelete="SET NULL"), nullable=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    input_hash: Mapped[str] = mapped_column(HASH_64, nullable=False)
    status: Mapped[str] = mapped_column(
        _node_run_status.with_variant(String(40), "sqlite"),
        nullable=False,
        default="queued",
    )
    input_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    output_summary: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_cost: Mapped[Decimal] = mapped_column(
        Numeric(20, 6), nullable=False, default=Decimal("0")
    )
    platform_cost: Mapped[Decimal] = mapped_column(
        Numeric(20, 6), nullable=False, default=Decimal("0")
    )
    avoided_cost_estimate: Mapped[Decimal] = mapped_column(
        Numeric(20, 6), nullable=False, default=Decimal("0")
    )
    result_artifact_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "artifacts.id",
            name="fk_node_runs_result_artifact",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        nullable=True,
    )
    reused_from_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("node_runs.id", ondelete="RESTRICT"), nullable=True
    )
    created_by: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ShotHumanLock(Base):
    """Durable human lock for a Shot — blocks unattended overwrite rework."""

    __tablename__ = "shot_human_locks"
    __table_args__ = (UniqueConstraint("project_id", "shot_id", name="uq_shot_lock"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    shot_id: Mapped[UUID] = mapped_column(
        ForeignKey("shots.id", ondelete="CASCADE"), nullable=False
    )
    locked: Mapped[bool] = mapped_column(nullable=False, default=True)
    locked_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProviderOperation(Base):
    __tablename__ = "provider_operations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    node_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("node_runs.id", ondelete="CASCADE"), nullable=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    purpose: Mapped[str] = mapped_column(
        _provider_purpose.with_variant(String(40), "sqlite"),
        nullable=False,
        default="primary",
    )
    operation_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    actual_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    actual_model: Mapped[str] = mapped_column(String(120), nullable=False)
    provider_operation_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    remote_secondary_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    protocol_profile: Mapped[str | None] = mapped_column(String(80), nullable=True)
    request_fingerprint: Mapped[str] = mapped_column(HASH_64, nullable=False)
    # Stage A+B: persisted execution provenance + resume context. Resume is
    # driven by these snapshots, never by current Feature Flags or Project
    # bindings. All snapshots are immutable once submission starts.
    connection_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "provider_connections.id",
            name="fk_provider_operations_connection",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    provider_connection_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "provider_connection_revisions.id",
            name="fk_provider_operations_connection_revision",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    credential_revision_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "encrypted_provider_credentials.id",
            name="fk_provider_operations_credential_revision",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    model_binding_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "provider_model_bindings.id",
            name="fk_provider_operations_model_binding",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    catalog_entry_id: Mapped[UUID | None] = mapped_column(
        ForeignKey(
            "provider_model_catalog_entries.id",
            name="fk_provider_operations_catalog_entry",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    capability_manifest_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    selection_plan: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    resume_token: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    execution_path_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(
        _provider_status.with_variant(String(40), "sqlite"),
        nullable=False,
        default="created",
    )
    request_summary: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    response_summary: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    token_usage: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_cost: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    currency: Mapped[str] = mapped_column(CURRENCY_CODE, nullable=False, default="USD")
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


Index(
    "idx_graph_edges_downstream",
    GraphEdge.__table__.c.graph_version_id,
    GraphEdge.__table__.c.downstream_node_id,
    GraphEdge.__table__.c.input_port,
    GraphEdge.__table__.c.position,
)
Index(
    "idx_artifacts_project_state",
    Artifact.__table__.c.project_id,
    Artifact.__table__.c.storage_state,
)
Index(
    "idx_node_runs_cache_lookup",
    NodeRun.__table__.c.project_id,
    NodeRun.__table__.c.graph_node_id,
    NodeRun.__table__.c.input_hash,
    NodeRun.__table__.c.status,
    NodeRun.__table__.c.finished_at.desc(),
)
Index(
    "idx_node_runs_reused_from",
    NodeRun.__table__.c.reused_from_run_id,
    postgresql_where=text("reused_from_run_id IS NOT NULL"),
)
# Match queued_node_run_contexts/due_node_runs, including cancellation before start.
# Due-time filtering remains in the query; the ordered index excludes terminal history.
Index(
    "idx_node_runs_queued_order",
    NodeRun.__table__.c.created_at,
    NodeRun.__table__.c.id,
    postgresql_where=text(
        "status = 'queued' OR (status = 'cancel_requested' AND started_at IS NULL)"
    ),
    sqlite_where=text(
        "status = 'queued' OR (status = 'cancel_requested' AND started_at IS NULL)"
    ),
)
# Director diagnostics read one Shot's runs newest-first. Without this index the
# JSON filter and the ordered page load scan the project's whole run history.
Index(
    "idx_node_runs_shot_created",
    NodeRun.__table__.c.project_id,
    NodeRun.__table__.c.input_snapshot.op("->>")("shot_id"),
    NodeRun.__table__.c.created_at.desc(),
    NodeRun.__table__.c.id.desc(),
)
Index("ix_provider_operations_connection_id", ProviderOperation.__table__.c.connection_id)
Index(
    "ix_provider_operations_connection_revision_id",
    ProviderOperation.__table__.c.provider_connection_revision_id,
)
Index(
    "ix_provider_operations_credential_revision_id",
    ProviderOperation.__table__.c.credential_revision_id,
)
Index(
    "ix_provider_operations_model_binding_id",
    ProviderOperation.__table__.c.model_binding_id,
)
Index(
    "ix_provider_operations_catalog_entry_id",
    ProviderOperation.__table__.c.catalog_entry_id,
)
Index(
    "uq_provider_operations_node_run",
    ProviderOperation.__table__.c.node_run_id,
    unique=True,
    postgresql_where=text("node_run_id IS NOT NULL"),
)
Index(
    "uq_provider_operations_remote",
    ProviderOperation.__table__.c.actual_provider,
    ProviderOperation.__table__.c.provider_operation_id,
    unique=True,
    postgresql_where=text("provider_operation_id IS NOT NULL"),
)
