"""Access domain ORM models for private user-owned workspaces."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

# Same-domain leaf models: egress declarations/policy are registered through this
# access models entry so the shared registry keeps its recorded dependencies.
from app.access.egress_models import (  # noqa: F401  (registration only)
    ProjectEgressPolicyHead,
    ProjectEgressPolicyRevision,
    ProviderDestinationRevision,
)
from app.shared.base import Base
from app.shared.db_types import CURRENCY_CODE, JSON_DOCUMENT
from app.shared.enums import ProjectStage
from app.shared.pg_enums import PROJECT_STAGE, col_enum


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "name", name="uq_workspaces_owner_name"),
        UniqueConstraint("id", "owner_user_id", name="uq_workspaces_id_owner"),
        CheckConstraint("version > 0", name="ck_workspaces_version_positive"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("version > 0", name="ck_users_version_positive"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class InstanceBootstrapState(Base):
    """Singleton recording whether the first self-hosted Owner was created."""

    __tablename__ = "instance_bootstrap_state"
    __table_args__ = (
        CheckConstraint("singleton_id = 1", name="ck_instance_bootstrap_state_singleton"),
    )

    singleton_id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    owner_user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        Index(
            "uq_projects_workspace_name",
            "workspace_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("aspect_ratio IN ('9:16','16:9')", name="ck_projects_aspect"),
        CheckConstraint("budget_limit >= 0", name="ck_projects_budget"),
        CheckConstraint("version > 0", name="ck_projects_version"),
        UniqueConstraint("id", "workspace_id", name="uq_projects_id_workspace"),
        CheckConstraint(
            "work_type IS NULL OR work_type IN "
            "('animation_promo','single_comic','serial_comic')",
            name="ck_projects_work_type",
        ),
        CheckConstraint("length(creative_goal) <= 16000", name="ck_projects_creative_goal_length"),
        CheckConstraint("length(audience) <= 2000", name="ck_projects_audience_length"),
        CheckConstraint(
            "planned_duration_seconds IS NULL OR "
            "(planned_duration_seconds > 0 AND planned_duration_seconds < 1000000000)",
            name="ck_projects_planned_duration",
        ),
        CheckConstraint(
            "planned_episode_count IS NULL OR (planned_episode_count > 0 AND "
            "(work_type IS NULL OR "
            "(work_type = 'single_comic' AND planned_episode_count = 1) OR "
            "(work_type = 'serial_comic' AND planned_episode_count >= 2)))",
            name="ck_projects_episode_plan",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    stage: Mapped[ProjectStage | str] = mapped_column(
        col_enum(PROJECT_STAGE, 32),
        nullable=False,
        default=ProjectStage.DRAFT,
    )
    aspect_ratio: Mapped[str] = mapped_column(String(8), nullable=False)
    target_platform: Mapped[str] = mapped_column(String(40), nullable=False, default="general")
    work_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    creative_goal: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    audience: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    planned_duration_seconds: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    planned_episode_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    style_bible: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    budget_limit: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    budget_currency: Mapped[str] = mapped_column(CURRENCY_CODE, nullable=False, default="USD")
    provider_dispatch_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allow_external_cloud: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false(),
    )
    external_cloud_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class UserProjectPreference(Base):
    __tablename__ = "user_project_preferences"
    __table_args__ = (PrimaryKeyConstraint("user_id", "project_id"),)

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    workspace_state: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProjectCreativeProfile(Base):
    """One Creative Profile per project, with retained historical template provenance."""

    __tablename__ = "project_creative_profiles"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    start_type: Mapped[str] = mapped_column(String(16), nullable=False, default="FREE")
    created_from_template_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    template_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    template_contract_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    _retired_director_autonomy: Mapped[str | None] = mapped_column(
        "retired_director_autonomy", String(16), deferred=True
    )
    selected_genre: Mapped[str | None] = mapped_column(String(80), nullable=True)
    selected_style_ids: Mapped[list[str]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=list
    )
    selected_skill_ids: Mapped[list[str]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=list
    )
    selected_shot_language: Mapped[str | None] = mapped_column(String(80), nullable=True)
    asset_slot_requirements: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    strategy_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON_DOCUMENT, nullable=False, default=dict
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


Index(
    "idx_projects_workspace_stage",
    Project.__table__.c.workspace_id,
    Project.__table__.c.stage,
)
