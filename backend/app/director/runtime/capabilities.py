"""Read-only Director runtime capability + blocker read model.

The fixed Workflow uses the application database for durable business waits.
Report database configuration before admitting work that needs the worker.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from app.config import Settings
from app.shared.errors import ConflictError

DIRECTOR_BLOCKER_CHECKPOINT_NOT_CONFIGURED = "DIRECTOR_CHECKPOINT_NOT_CONFIGURED"


class DirectorCapabilitiesRead(BaseModel):
    """Secret-free description of what this deployment can actually run."""

    model_config = ConfigDict(extra="forbid")

    effective_engine: str
    runtime_turns_available: bool
    blocker_code: str | None = None
    blocker_message: str | None = None
    # MANUAL production never depends on the Director worker or this engine.
    manual_production_available: bool = True
    # Historical public field retained during the runtime dependency cutover.
    checkpoint_configured: bool = False


def build_director_capabilities(settings: Settings) -> DirectorCapabilitiesRead:
    """Describe the effective engine and why a new runtime turn may be blocked."""
    database_configured = settings.database_url.startswith(
        ("postgresql://", "postgresql+asyncpg://"),
    )
    if not database_configured:
        return DirectorCapabilitiesRead(
            effective_engine="python",
            runtime_turns_available=False,
            blocker_code=DIRECTOR_BLOCKER_CHECKPOINT_NOT_CONFIGURED,
            blocker_message=(
                "导演需要使用项目的 PostgreSQL 数据库来保存对话进度。"
            ),
            manual_production_available=True,
            checkpoint_configured=False,
        )
    return DirectorCapabilitiesRead(
        effective_engine="python",
        runtime_turns_available=True,
        blocker_code=None,
        blocker_message=None,
        manual_production_available=True,
        checkpoint_configured=False,
    )


def require_director_runtime_available(settings: Settings) -> None:
    """Reject an unavailable runtime before creating turns or calling text models."""
    capabilities = build_director_capabilities(settings)
    if not capabilities.runtime_turns_available:
        raise ConflictError(
            capabilities.blocker_message or "Director runtime is unavailable",
            details={
                "code": capabilities.blocker_code or "DIRECTOR_RUNTIME_UNAVAILABLE",
                "manual_ok": capabilities.manual_production_available,
            },
        )


__all__ = [
    "DIRECTOR_BLOCKER_CHECKPOINT_NOT_CONFIGURED",
    "DirectorCapabilitiesRead",
    "build_director_capabilities",
    "require_director_runtime_available",
]
