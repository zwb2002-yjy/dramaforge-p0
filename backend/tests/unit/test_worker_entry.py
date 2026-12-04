"""Worker entrypoint smoke tests (no Redis required)."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, Workspace
from app.config import clear_settings_cache
from app.delivery.models import Export
from app.execution.models import NodeRun, ProviderOperation
from app.shared.db import NodeRunRlsScope
from app.shared.errors import (
    ProviderRateLimitedError,
    ProviderTaskCancelledError,
    ValidationAppError,
)
from app.workers.jobs import _worker_failure_code, execute_node_run
from app.workers.main import describe_worker, main
from arq import Retry
from sqlalchemy.sql.dml import Update


def test_describe_worker_default() -> None:
    line = describe_worker("default")
    assert "kind=default" in line
    assert "status=ready" in line


def test_describe_worker_heavy() -> None:
    line = describe_worker("heavy")
    assert "kind=heavy" in line
    assert "status=ready" in line


def test_heavy_worker_reads_concurrency_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARQ_HEAVY_MAX_JOBS", "4")
    clear_settings_cache()
    from app.workers import heavy

    assert heavy.WorkerSettings.max_jobs == 4
    assert heavy.WorkerSettings.max_tries == 400
    clear_settings_cache()


def test_main_unknown_kind() -> None:
    assert main(["unknown"]) == 2


def test_main_default_ok() -> None:
    assert main(["default"]) == 0


@pytest.mark.parametrize(
    "code",
    [
        "PROVIDER_MEDIA_INVALID",
        "PROVIDER_MEDIA_MISSING",
        "UPSTREAM_ARTIFACT_MISSING",
        "UPSTREAM_TERMINAL_FAILURE",
    ],
)
def test_worker_preserves_typed_runtime_failure_code(code: str) -> None:
    assert _worker_failure_code(ValidationAppError(f"{code}: evidence")) == code


class _FakeSession:
    def __init__(
        self,
        run: NodeRun,
        *,
        project: SimpleNamespace | None = None,
        workspace: SimpleNamespace | None = None,
    ) -> None:
        self.run = run
        self.project = project
        self.workspace = workspace
        self.commits = 0
        self.rollbacks = 0
        self.locked_node_reads: list[UUID] = []
        self.updates: list[Update] = []

    async def get(
        self, model: object, ident: object, *, with_for_update: bool = False
    ) -> object | None:
        if model is NodeRun and ident == self.run.id:
            if with_for_update:
                self.locked_node_reads.append(self.run.id)
            return self.run
        if model is Project and self.project is not None and ident == self.run.project_id:
            return self.project
        if (
            model is Workspace
            and self.workspace is not None
            and self.project is not None
            and ident == self.project.workspace_id
        ):
            return self.workspace
        return None

    async def scalar(self, statement: object) -> NodeRun:
        # Worker admission now locks/reloads the NodeRun before taking its lease.
        return self.run

    async def execute(self, statement: Update) -> None:
        self.updates.append(statement)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _SessionContext(AbstractAsyncContextManager[_FakeSession]):
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> _FakeSession:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        return None


def _worker_scope(run: NodeRun) -> tuple[SimpleNamespace, SimpleNamespace]:
    workspace_id = uuid4()
    project = SimpleNamespace(id=run.project_id, workspace_id=workspace_id)
    workspace = SimpleNamespace(id=workspace_id, owner_user_id=uuid4())
    return project, workspace


@pytest.mark.asyncio
async def test_worker_persists_unhandled_provider_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = NodeRun(
        id=uuid4(),
        project_id=uuid4(),
        graph_version_id=uuid4(),
        graph_node_id=uuid4(),
        idempotency_key=f"worker:{uuid4()}",
        input_hash="a" * 64,
        status="queued",
        input_snapshot={},
        created_by=uuid4(),
    )
    project, workspace = _worker_scope(run)
    first = _FakeSession(run, project=project, workspace=workspace)
    fallback = _FakeSession(run, project=project, workspace=workspace)
    sessions = iter([first, fallback])
    scope_calls: list[dict[str, object]] = []

    def factory() -> _SessionContext:
        return _SessionContext(next(sessions))

    async def resolve_scope(*args: object, **kwargs: object) -> NodeRunRlsScope:
        _ = args
        scope_calls.append(kwargs)
        return NodeRunRlsScope(
            user_id=workspace.owner_user_id,
            workspace_id=workspace.id,
            project_id=run.project_id,
        )

    async def claim(*args: object, **kwargs: object) -> NodeRun:
        _ = args, kwargs
        run.status = "running"
        return run

    async def fail(*args: object, **kwargs: object) -> object:
        _ = args, kwargs
        raise ValidationAppError("PROVIDER_FAILED: hub overloaded")

    async def ready(*args: object, **kwargs: object) -> SimpleNamespace:
        _ = args, kwargs
        return SimpleNamespace(action="ready")

    monkeypatch.setattr("app.workers.jobs.get_session_factory", lambda: factory)
    monkeypatch.setattr("app.workers.jobs.set_node_run_rls_context", resolve_scope)
    monkeypatch.setattr(
        "app.execution.runtime_invariants.evaluate_required_dependencies",
        ready,
    )
    monkeypatch.setattr("app.execution.product_path.claim_media_node_run", claim)
    monkeypatch.setattr("app.execution.product_path.execute_media_node_run", fail)

    result = await execute_node_run({}, str(run.id))

    assert result["status"] == "failed"
    assert workspace.owner_user_id != run.created_by
    assert scope_calls[0] == {"node_run_id": run.id}
    assert first.rollbacks == 1
    assert fallback.locked_node_reads == [run.id]
    assert [update.table.name for update in fallback.updates] == [
        Export.__tablename__,
        ProviderOperation.__tablename__,
    ]
    assert fallback.commits == 1
    assert run.status == "failed"
    assert run.error_code == "PROVIDER_FAILED"
    assert run.error_summary == "PROVIDER_FAILED: hub overloaded"
    assert run.finished_at is not None
    assert run.finished_at <= datetime.now(UTC)
    assert run.output_summary == {
        "status": "failed",
        "error_code": "PROVIDER_FAILED",
        "worker_boundary": True,
    }


@pytest.mark.asyncio
async def test_worker_retries_composite_while_source_media_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = NodeRun(
        id=uuid4(),
        project_id=uuid4(),
        graph_version_id=uuid4(),
        graph_node_id=uuid4(),
        idempotency_key=f"worker:{uuid4()}",
        input_hash="a" * 64,
        status="queued",
        input_snapshot={"shot_id": str(uuid4()), "node_key": "composite"},
        created_by=uuid4(),
    )
    project, workspace = _worker_scope(run)
    first = _FakeSession(run, project=project, workspace=workspace)

    def factory() -> _SessionContext:
        return _SessionContext(first)

    async def resolve_scope(*args: object, **kwargs: object) -> NodeRunRlsScope:
        _ = args, kwargs
        return NodeRunRlsScope(
            user_id=workspace.owner_user_id,
            workspace_id=workspace.id,
            project_id=run.project_id,
        )

    async def pending(*args: object, **kwargs: object) -> bool:
        _ = args, kwargs
        return True

    async def claim(*args: object, **kwargs: object) -> NodeRun:
        raise AssertionError("pending composite must not be claimed")

    async def ready(*args: object, **kwargs: object) -> SimpleNamespace:
        _ = args, kwargs
        return SimpleNamespace(action="ready")

    monkeypatch.setattr("app.workers.jobs.get_session_factory", lambda: factory)
    monkeypatch.setattr("app.workers.jobs.set_node_run_rls_context", resolve_scope)
    monkeypatch.setattr(
        "app.execution.runtime_invariants.evaluate_required_dependencies",
        ready,
    )
    monkeypatch.setattr("app.execution.composite_media.composite_inputs_pending", pending)
    monkeypatch.setattr("app.execution.product_path.claim_media_node_run", claim)

    with pytest.raises(Retry):
        await execute_node_run({}, str(run.id))

    assert first.rollbacks == 1
    assert first.commits == 0
    assert run.status == "queued"


@pytest.mark.asyncio
async def test_worker_honors_provider_retry_after_and_requeues_same_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = NodeRun(
        id=uuid4(), project_id=uuid4(), graph_version_id=uuid4(), graph_node_id=uuid4(),
        idempotency_key=f"worker:{uuid4()}", input_hash="a" * 64, status="queued",
        input_snapshot={}, created_by=uuid4(),
    )
    project, workspace = _worker_scope(run)
    first = _FakeSession(run, project=project, workspace=workspace)
    fallback = _FakeSession(run, project=project, workspace=workspace)
    sessions = iter([first, fallback])

    def factory() -> _SessionContext:
        return _SessionContext(next(sessions))

    async def resolve_scope(*args: object, **kwargs: object) -> NodeRunRlsScope:
        _ = args, kwargs
        return NodeRunRlsScope(
            user_id=workspace.owner_user_id,
            workspace_id=workspace.id,
            project_id=run.project_id,
        )

    async def ready(*args: object, **kwargs: object) -> SimpleNamespace:
        _ = args, kwargs
        return SimpleNamespace(action="ready")

    async def claim(*args: object, **kwargs: object) -> NodeRun:
        _ = args, kwargs
        run.status = "running"
        return run

    async def rate_limited(*args: object, **kwargs: object) -> object:
        _ = args, kwargs
        raise ProviderRateLimitedError(retry_after_seconds=17)

    monkeypatch.setattr("app.workers.jobs.get_session_factory", lambda: factory)
    monkeypatch.setattr("app.workers.jobs.set_node_run_rls_context", resolve_scope)
    monkeypatch.setattr("app.execution.runtime_invariants.evaluate_required_dependencies", ready)
    monkeypatch.setattr("app.execution.product_path.claim_media_node_run", claim)
    monkeypatch.setattr("app.execution.product_path.execute_media_node_run", rate_limited)

    with pytest.raises(Retry) as retry:
        await execute_node_run({}, str(run.id))

    assert retry.value.defer_score == 17_000
    assert first.rollbacks == 1
    assert fallback.commits == 1
    assert run.status == "queued"
    assert run.started_at is None
    assert (run.next_attempt_at - datetime.now(UTC)).total_seconds() > 15
    assert run.id == first.run.id == fallback.run.id


@pytest.mark.asyncio
async def test_worker_reports_confirmed_provider_cancellation_without_failure_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = NodeRun(
        id=uuid4(), project_id=uuid4(), graph_version_id=uuid4(), graph_node_id=uuid4(),
        idempotency_key=f"worker:{uuid4()}", input_hash="a" * 64, status="queued",
        input_snapshot={}, created_by=uuid4(),
    )
    project, workspace = _worker_scope(run)
    first = _FakeSession(run, project=project, workspace=workspace)

    async def resolve_scope(*args: object, **kwargs: object) -> NodeRunRlsScope:
        _ = args, kwargs
        return NodeRunRlsScope(
            user_id=workspace.owner_user_id,
            workspace_id=workspace.id,
            project_id=run.project_id,
        )

    async def ready(*args: object, **kwargs: object) -> SimpleNamespace:
        _ = args, kwargs
        return SimpleNamespace(action="ready")

    async def claim(*args: object, **kwargs: object) -> NodeRun:
        _ = args, kwargs
        run.status = "running"
        return run

    async def cancelled(*args: object, **kwargs: object) -> object:
        _ = args, kwargs
        run.status = "cancelled"
        raise ProviderTaskCancelledError()

    def factory() -> _SessionContext:
        return _SessionContext(first)

    monkeypatch.setattr("app.workers.jobs.get_session_factory", lambda: factory)
    monkeypatch.setattr("app.workers.jobs.set_node_run_rls_context", resolve_scope)
    monkeypatch.setattr("app.execution.runtime_invariants.evaluate_required_dependencies", ready)
    monkeypatch.setattr("app.execution.product_path.claim_media_node_run", claim)
    monkeypatch.setattr("app.execution.product_path.execute_media_node_run", cancelled)

    result = await execute_node_run({}, str(run.id))

    assert result == {"status": "cancelled", "node_run_id": str(run.id)}
    assert run.status == "cancelled"
    assert run.error_code is None
