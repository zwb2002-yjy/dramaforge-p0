"""Process-local admission facts read only from the deployment configuration."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from uuid import uuid4

from app.config import Settings, get_settings
from app.shared.errors import AppError
from app.shared.observability import process_facts, process_start_tick


def unavailable(settings: Settings) -> AppError:
    if settings.runtime_admission_mode == "maintenance":
        return AppError(
            code="INSTANCE_MAINTENANCE", message="实例维护中，暂不能开始新操作。", status_code=503
        )
    return AppError(
        code="INSTANCE_RECOVERY_ONLY",
        message="实例仅恢复已有任务，暂不能开始新操作。",
        status_code=409,
    )


def require_new_work() -> None:
    settings = get_settings()
    if settings.runtime_admission_mode != "normal":
        raise unavailable(settings)


def _readiness_path(role: str) -> Path:
    return Path(f"/tmp/dramaforge-{role}-readiness.json")


def record_ready(role: str) -> None:
    state = process_facts(get_settings(), role)
    path = _readiness_path(role)
    tmp = path.with_name(f"{path.name}.{uuid4().hex}")
    with tmp.open("x", encoding="utf-8") as output:
        json.dump(state, output)
    os.replace(tmp, path)


def clear_ready(role: str) -> None:
    _readiness_path(role).unlink(missing_ok=True)


def read_ready(role: str) -> dict[str, str]:
    state = json.loads(_readiness_path(role).read_text(encoding="utf-8"))
    expected = process_facts(get_settings(), role)
    if any(
        state.get(key) != expected[key]
        for key in ("service", "mode_config_hash", "runtime_admission_mode", "source_commit")
    ):
        raise ValueError("process configuration mismatch")
    host, pid, tick = state["process_id"].rsplit(":", 2)
    if host != socket.gethostname() or process_start_tick(int(pid)) != tick:
        raise ValueError("process is no longer running")
    return {**expected, "process_id":f"{host}:{pid}:{tick}"}
