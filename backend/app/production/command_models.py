"""One explicitly approved action, persisted before autonomous submission."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.base import Base
from app.shared.db_types import JSON_DOCUMENT
from app.shared.errors import ConflictError, NotFoundError


class ProductionCommandAuthorization(Base):
    __tablename__ = "production_command_authorizations"
    __table_args__ = (
        UniqueConstraint("project_id", "command_key", name="uq_production_authorized_command"),
        UniqueConstraint("id", "project_id", name="uq_command_auth_scope"),
        CheckConstraint(
            "status IN ('approved','accepted','revoked')", name="ck_command_auth_status"
        ),
        CheckConstraint("profile_version > 0", name="ck_command_auth_profile_version"),
        CheckConstraint(
            "(status = 'accepted' AND node_run_id IS NOT NULL) OR "
            "(status <> 'accepted' AND node_run_id IS NULL)",
            name="ck_command_auth_receipt",
        ),
        CheckConstraint(
            "(shot_id IS NOT NULL AND asset_id IS NULL) OR "
            "(shot_id IS NULL AND asset_id IS NOT NULL)",
            name="ck_command_auth_target",
        ),
        Index("ix_command_auth_asset", "asset_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    shot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("shots.id", ondelete="CASCADE"), nullable=True
    )
    asset_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("assets.id", ondelete="CASCADE"), nullable=True
    )
    command_key: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    body: Mapped[dict[str, object]] = mapped_column(JSON_DOCUMENT)
    explicit_director_delegation: Mapped[bool] = mapped_column(server_default=false())
    profile_version: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="approved")
    node_run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("node_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )

    def require_director_authorization(self) -> None:
        if not self.command_key.startswith("approved:"):
            raise NotFoundError("Director authorization not found")
        if self.status == "accepted":
            return
        expiry = self.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if (
            self.status != "approved"
            or not self.explicit_director_delegation
            or expiry <= datetime.now(UTC)
        ):
            raise ConflictError(
                "Director authorization is retired, revoked or expired",
                details={"code": "PRODUCTION_AUTHORIZATION_INVALID"},
            )
