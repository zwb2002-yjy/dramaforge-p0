"""Outbox publish + Arq enqueue only. Adapter execution is Worker-only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from redis.asyncio import Redis, from_url
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import select_access_scope
from app.access.models import Project
from app.access.work_scopes import (
    ProjectScope,
    list_pending_outbox_event_scopes,
    list_queued_node_run_page,
    list_queued_node_run_scopes,
    select_node_run_scope,
)
from app.config import get_settings
from app.contracts.production_film import PlannedMediaSourceProof
from app.contracts.story_media_sources import WorkbenchStorySourceCheck
from app.events.outbox import OutboxDispatcher, StreamPublisher
from app.execution.models import GraphNode, NodeRun
from app.execution.scheduling import (
    due_node_runs,
    node_run_dispatch_generation,
    provider_retry_delay,
)
from app.shared.errors import (
    AppError,
    NodeRunAlreadyClaimedError,
    NotFoundError,
    ProviderRateLimitedError,
    ProviderTaskCancelledError,
    ProviderTaskPendingError,
    ValidationAppError,
)
from app.shared.production_source_evidence import SOURCE_ADMISSION_FAILURES


def queue_scoped_job_id(
    *,
    queue_name: str,
    node_run_id: UUID,
    dispatch_generation: str | None = None,
) -> str:
    """Return an idempotency key that cannot leak across isolated Arq queues.

    Arq stores job definitions under a global Redis key. Reusing only the
    NodeRun id meant an old job key could survive after a formal stack switched
    to its commit-scoped queue: enqueue then returned ``None`` even though the
    current queue had no job to execute. Scoping the key to the target queue
    preserves idempotency within that queue while allowing recovery after a
    stack restart on a new source commit.
    """
    queue_fingerprint = hashlib.sha256(queue_name.encode("utf-8")).hexdigest()[:12]
    generation = f":{dispatch_generation}" if dispatch_generation else ""
    return f"node-run:{queue_fingerprint}:{node_run_id}{generation}"


def dispatch_source_commit() -> str | None:
    """Return the formal runtime commit used to isolate queued NodeRuns.

    Unit tests intentionally create historical fixture rows without a runtime
    binding, so they retain broad scheduling. The formal Compose runtime always
    provides a commit and therefore never replays rows from an earlier stack.
    """
    settings = get_settings()
    if settings.app_env == "test":
        return None
    return settings.source_commit.strip() or None


class RedisStreamPublisher(StreamPublisher):
    """Publish to Redis Streams. Formal path is fail-closed (no silent in-memory fallback)."""

    def __init__(self, redis_url: str) -> None:
        super().__init__()
        self._redis_url = redis_url
        self._redis: Redis[Any] | None = None

    def _client(self) -> Redis[Any]:
        if self._redis is None:
            self._redis = from_url(self._redis_url, decode_responses=True)
        return self._redis

    async def publish(self, topic: str, payload: dict[str, object]) -> str:
        try:
            client = self._client()
            fields = {
                key: (
                    json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
                    if isinstance(value, (dict, list))
                    else str(value)
                )
                for key, value in payload.items()
            }
            msg_id = await client.xadd(
                f"dramaforge:stream:{topic}",
                fields,
                maxlen=10_000,
                approximate=True,
            )
            return str(msg_id)
        except Exception as exc:
            # APP_ENV=test only: allow in-memory publisher for unit tests without Redis.
            settings = get_settings()
            if settings.app_env == "test":
                return await super().publish(topic, payload)
            raise ValidationAppError(
                f"OUTBOX_PUBLISH_FAILED: Redis Stream write failed "
                f"({type(exc).__name__}: {exc}). Outbox must not be marked published."
            ) from exc

    async def close(self) -> None:
        """Release the Redis connection held by one dispatcher iteration."""
        if self._redis is not None:
            await self._redis.close()
            self._redis = None


class NodeRunScheduler:
    """API-safe scheduler: Outbox claim/publish + Arq enqueue. Never calls Adapters."""

    def __init__(
        self,
        session: AsyncSession,
        publisher: StreamPublisher | None = None,
    ) -> None:
        self._session = session
        self._dispatcher = OutboxDispatcher(
            session,
            publisher=publisher if publisher is not None else RedisStreamPublisher(
                get_settings().redis_url
            ),
            sse_hub=None,
        )
        self.enqueued_job_ids: list[str] = []

    async def dispatch_pending(
        self,
        *,
        worker_id: str = "scheduler",
        project_id: UUID | None = None,
        scan_state: dict[str, object] | None = None,
    ) -> int:
        """Claim outbox + enqueue Arq jobs for queued NodeRuns (no Adapter here)."""
        count = 0
        event_scopes = await list_pending_outbox_event_scopes(
            self._session,
            limit=20,
            project_id=project_id,
        )
        for event_scope in event_scopes:
            # Outbox delivery uses the durable event identity. A pending notice can
            # outlive access to a project and must still leave the delivery queue.
            event = await self._dispatcher.claim_one_by_event_id(
                event_id=event_scope.event_id,
                worker_id=worker_id,
            )
            if event is None:
                await self._session.rollback()
                continue
            try:
                await self._dispatcher.publish_leased(
                    event,
                    workspace_id=event_scope.workspace_id,
                )
                await self._session.commit()
                count += 1
            except Exception as exc:  # noqa: BLE001
                try:
                    await self._dispatcher.fail_leased(event, error=str(exc))
                    await self._session.commit()
                except Exception:  # noqa: BLE001
                    await self._session.rollback()

        after_created_at = scan_state.get("after_created_at") if scan_state is not None else None
        after_run_id = scan_state.get("after_run_id") if scan_state is not None else None
        candidates = await list_queued_node_run_page(
            self._session,
            limit=50,
            project_id=project_id,
            source_commit=dispatch_source_commit(),
            after_created_at=after_created_at if isinstance(after_created_at, datetime) else None,
            after_node_run_id=after_run_id if isinstance(after_run_id, UUID) else None,
        )
        if scan_state is not None:
            if candidates:
                scan_state["after_created_at"] = candidates[-1][2]
                scan_state["after_run_id"] = candidates[-1][0]
            else:
                scan_state.pop("after_created_at", None)
                scan_state.pop("after_run_id", None)
        for run_id, node_run_scope, _created_at in candidates:
            try:
                await select_access_scope(
                    self._session,
                    user_id=node_run_scope.user_id,
                    workspace_id=node_run_scope.workspace_id,
                    project_id=node_run_scope.project_id,
                )
                candidate = await self._session.scalar(
                    select(NodeRun)
                    .where(
                        NodeRun.id == run_id,
                        NodeRun.project_id == node_run_scope.project_id,
                        due_node_runs(datetime.now(UTC)),
                    )
                    .with_for_update(skip_locked=True)
                    .execution_options(populate_existing=True)
                )
                if candidate is None:
                    await self._session.rollback()
                    continue
                job_id = await self._enqueue_node_run(run_id)
                await self._session.commit()
                self.enqueued_job_ids.append(job_id)
                count += 1
            except Exception as exc:  # noqa: BLE001
                await self._session.rollback()
                await select_access_scope(
                    self._session,
                    user_id=node_run_scope.user_id,
                    workspace_id=node_run_scope.workspace_id,
                    project_id=node_run_scope.project_id,
                )
                await self._mark_queue_failed(run_id, error=str(exc))
        await self._dispatcher.pending_count()
        return count

    async def stage_node_run_enqueue(self, run: NodeRun) -> None:
        """Stage durable dispatch in the caller's project transaction."""
        from uuid import uuid4

        from app.events.models import OutboxEvent
        from app.shared.enums import OutboxStatus

        node_run_id = run.id
        # Durable Outbox fact before Arq (NodeRun → Outbox → commit → Arq).
        # The lookup is pushed into SQL and served by the partial expression
        # index, so enqueue cost stays flat as a project's history grows.
        dispatch_generation = node_run_dispatch_generation(run)
        existing = await self._session.scalar(
            select(OutboxEvent.id)
            .where(
                OutboxEvent.project_id == run.project_id,
                OutboxEvent.topic == "node_run.enqueue",
                OutboxEvent.payload["node_run_id"].as_string() == str(node_run_id),
                func.coalesce(
                    OutboxEvent.payload["dispatch_generation"].as_string(), ""
                )
                == dispatch_generation,
            )
            .limit(1)
        )
        if existing is None:
            self._session.add(
                OutboxEvent(
                    event_id=uuid4(),
                    project_id=run.project_id,
                    topic="node_run.enqueue",
                    schema_version=1,
                    payload={
                        "node_run_id": str(node_run_id),
                        "status": run.status,
                        "project_id": str(run.project_id),
                        "dispatch_generation": dispatch_generation,
                    },
                    status=OutboxStatus.PENDING.value,
                    attempt_count=0,
                    next_attempt_at=datetime.now(UTC),
                )
            )
        await self._session.flush()

    async def enqueue_node_run_only(
        self,
        node_run_id: UUID,
        *,
        before_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        """Write Outbox, COMMIT, then enqueue Arq. Never executes Adapter.

        Order is intentional: Worker must never observe a Redis job before the
        NodeRun/Outbox rows are durable. ``before_commit`` lets a caller add facts
        (for example a replay audit) that must persist in the same transaction as
        the queue transition. On enqueue failure, NodeRun is marked failed with
        QUEUE_UNAVAILABLE (no silent 200+queued).
        """
        if await select_node_run_scope(self._session, node_run_id=node_run_id) is None:
            raise NotFoundError("node_run not found")
        run = await self._session.get(NodeRun, node_run_id)
        if run is None:
            raise NotFoundError("node_run not found")
        await self.stage_node_run_enqueue(run)
        if before_commit is not None:
            await before_commit()
            await self._session.flush()
        # COMMIT first — eliminate flush-then-Redis race
        await self._session.commit()
        try:
            if (
                await select_node_run_scope(
                    self._session,
                    node_run_id=node_run_id,
                )
                is None
            ):
                raise NotFoundError("node_run not found")
            job_id = await self._enqueue_node_run(node_run_id)
        except Exception as exc:
            await select_node_run_scope(
                self._session,
                node_run_id=node_run_id,
            )
            await self._mark_queue_failed(node_run_id, error=str(exc))
            raise
        return job_id

    async def _mark_queue_failed(self, node_run_id: UUID, *, error: str) -> None:
        run = await self._session.get(NodeRun, node_run_id)
        if run is None:
            return
        if (run.output_summary or {}).get("status") == "provider_pending":
            # A Redis outage cannot turn a known remote task into a new Create.
            # Due NodeRun/Outbox facts remain available to the next dispatcher.
            return
        if run.status == "queued":
            run.status = "failed"
            run.error_code = "QUEUE_UNAVAILABLE"
            run.error_summary = error[:500]

            run.finished_at = datetime.now(UTC)
            await self._session.commit()

    async def _enqueue_node_run(self, node_run_id: UUID) -> str:
        """Enqueue on Redis/Arq. Fail closed — never return local:* as success."""
        import asyncio

        from app.runtime.queue_pool import queue_pool

        settings = get_settings()
        run = await self._session.get(NodeRun, node_run_id)
        node = await self._session.get(GraphNode, run.graph_node_id) if run else None
        # Local FFmpeg work has its own queue and deployment-wide permit. Remote
        # media submission/polling stays on the heavy queue.
        local_encode = node is not None and (
            node.node_type == "composite"
            or getattr(node, "node_key", None)
            in {"final_film_assembly", "edit_session_render"}
        )
        remote_media = node is not None and node.node_type in {"keyframe", "video", "voice"}
        if local_encode:
            queue_name = settings.arq_encode_queue_name
        elif remote_media:
            queue_name = settings.arq_heavy_queue_name
        else:
            queue_name = settings.arq_default_queue_name
        stable_job_id = queue_scoped_job_id(
            queue_name=queue_name,
            node_run_id=node_run_id,
            dispatch_generation=node_run_dispatch_generation(run) if run is not None else None,
        )

        async def _arq() -> str:
            redis = await queue_pool(settings.redis_url)
            job = await redis.enqueue_job(
                "execute_node_run",
                str(node_run_id),
                _job_id=stable_job_id,
                _queue_name=queue_name,
            )
            if job is None:
                return stable_job_id
            return str(job.job_id)

        try:
            return await asyncio.wait_for(_arq(), timeout=8.0)
        except Exception as exc:
            raise ValidationAppError(
                f"QUEUE_UNAVAILABLE: Redis/Arq enqueue failed ({type(exc).__name__}: {exc}). "
                "Start Redis + workers (docker compose up -d)."
            ) from exc


class WorkerRuntime:
    """Worker-side poller: executes queued NodeRuns via product_path (Adapter OK here)."""

    def __init__(
        self, session: AsyncSession, *,
        check_workbench_story_sources: WorkbenchStorySourceCheck[Project] | None = None,
        before_planned_dispatch: (
            Callable[[AsyncSession, NodeRun], Awaitable[PlannedMediaSourceProof | None]] | None
        ) = None,
    ) -> None:
        self._session = session
        self._check_workbench_story_sources = check_workbench_story_sources
        self._before_planned_dispatch = before_planned_dispatch or self._unconfigured_dispatch

    @staticmethod
    async def _unconfigured_dispatch(_session: AsyncSession, _run: NodeRun) -> None:
        raise ValidationAppError(
            "新制作请求缺少可用的授权检查。",
            details={"code": "PLANNED_EXECUTION_UNAVAILABLE"},
        )

    async def _rollback_if_active(self) -> None:
        """Clear only an active transaction; do not expire committed ORM state."""
        if self._session.in_transaction():
            await self._session.rollback()

    async def _commit_if_active(self) -> None:
        """Close a transaction opened while inspecting a terminal run."""
        if self._session.in_transaction():
            await self._session.commit()

    async def _defer_rejected_create(self, run_id: UUID, error: ProviderRateLimitedError) -> None:
        await self._rollback_if_active()
        if await select_node_run_scope(self._session, node_run_id=run_id) is None:
            return
        run = await self._session.get(NodeRun, run_id)
        if run is not None and run.status == "running":
            run.status, run.started_at = "queued", None
            run.next_attempt_at = datetime.now(UTC) + timedelta(
                seconds=provider_retry_delay(
                    error.details.get("retry_after_seconds"),
                    now=datetime.now(UTC),
                )
            )
        await self._commit_if_active()

    async def process_queued(self, *, limit: int = 20) -> int:
        from app.execution.composite_media import composite_inputs_pending
        from app.execution.product_path import (
            claim_media_node_run,
            execute_media_node_run,
        )
        from app.execution.runtime_invariants import (
            evaluate_required_dependencies,
            fail_run_for_dependency,
        )

        candidates = await list_queued_node_run_scopes(self._session, limit=limit)
        n = 0
        deferred = candidates
        while deferred:
            next_deferred: list[tuple[UUID, ProjectScope]] = []
            progressed = False
            for run_id, scope in deferred:
                current: NodeRun | None = None
                try:
                    await select_access_scope(
                        self._session,
                        user_id=scope.user_id,
                        workspace_id=scope.workspace_id,
                        project_id=scope.project_id,
                    )
                    current = await self._session.get(NodeRun, run_id)
                    if current is None:
                        continue
                    if current.status == "cancelled":
                        # Do not carry this candidate's read transaction into the
                        # next iteration: a long loop must not keep an idle
                        # transaction (and its snapshot/locks) open.
                        await self._rollback_if_active()
                        progressed = True
                        continue
                    dependency = await evaluate_required_dependencies(self._session, run=current)
                    if dependency.action == "defer":
                        next_deferred.append((run_id, scope))
                        continue
                    if dependency.action == "fail":
                        await fail_run_for_dependency(
                            self._session,
                            run=current,
                            decision=dependency,
                        )
                        await self._session.commit()
                        progressed = True
                        n += 1
                        continue
                    # Composite-specific additional check (media key matching)
                    if await composite_inputs_pending(self._session, run=current):
                        next_deferred.append((run_id, scope))
                        continue
                    await claim_media_node_run(self._session, node_run_id=run_id)
                    await execute_media_node_run(
                        self._session,
                        node_run_id=run_id,
                        already_claimed=True,
                        check_workbench_story_sources=self._check_workbench_story_sources,
                        before_planned_dispatch=self._before_planned_dispatch,
                    )
                    await self._session.commit()
                    progressed = True
                except NodeRunAlreadyClaimedError:
                    await self._rollback_if_active()
                    continue
                except ProviderTaskPendingError:
                    await self._rollback_if_active()
                    next_deferred.append((run_id, scope))
                    continue
                except ProviderTaskCancelledError:
                    await self._commit_if_active()
                    progressed = True
                except ProviderRateLimitedError as exc:
                    await self._defer_rejected_create(run_id, exc)
                    next_deferred.append((run_id, scope))
                    continue
                except Exception as exc:  # noqa: BLE001
                    # Product execution can commit a terminal Provider/validation
                    # result before raising so the boundary cannot erase it. A
                    # read after that commit still autobegins a transaction, and
                    # rolling it back would expire ORM objects owned by callers.
                    if current is not None and current.status not in {"queued", "running"}:
                        await self._commit_if_active()
                    else:
                        await self._rollback_if_active()
                    if await select_node_run_scope(self._session, node_run_id=run_id) is None:
                        continue
                    current = await self._session.get(NodeRun, run_id)
                    if current is not None and current.status in {"queued", "running"}:
                        current.status = "failed"
                        detail = exc.details.get("code") if isinstance(exc, AppError) else None
                        current.error_code = (
                            detail
                            if isinstance(detail, str) and detail in SOURCE_ADMISSION_FAILURES
                            else getattr(exc, "code", None) or "NODE_EXECUTION_FAILED"
                        )
                        current.error_summary = str(exc)[:500]

                        current.finished_at = datetime.now(UTC)
                        await self._session.flush()
                    await self._commit_if_active()
                    progressed = True
                n += 1
            if not progressed:
                break
            deferred = next_deferred
        return n

    async def process_one(self, node_run_id: UUID) -> bool:
        from app.execution.product_path import (
            claim_media_node_run,
            execute_media_node_run,
        )
        from app.execution.runtime_invariants import (
            evaluate_required_dependencies,
            fail_run_for_dependency,
        )

        if await select_node_run_scope(self._session, node_run_id=node_run_id) is None:
            raise NotFoundError("node_run not found")
        current = await self._session.get(NodeRun, node_run_id)
        if current is None:
            raise NotFoundError("node_run not found")
        if current.status == "cancelled":
            return True
        dependency = await evaluate_required_dependencies(self._session, run=current)
        if dependency.action == "defer":
            return False
        if dependency.action == "fail":
            await fail_run_for_dependency(
                self._session,
                run=current,
                decision=dependency,
            )
            await self._session.commit()
            return True
        try:
            await claim_media_node_run(self._session, node_run_id=node_run_id)
        except NodeRunAlreadyClaimedError:
            await self._rollback_if_active()
            return False
        try:
            await execute_media_node_run(
                self._session,
                node_run_id=node_run_id,
                already_claimed=True,
                check_workbench_story_sources=self._check_workbench_story_sources,
                before_planned_dispatch=self._before_planned_dispatch,
            )
        except ProviderTaskPendingError:
            await self._rollback_if_active()
            return False
        except ProviderTaskCancelledError:
            await self._commit_if_active()
            return True
        except ProviderRateLimitedError as exc:
            await self._defer_rejected_create(node_run_id, exc)
            return False
        await self._session.commit()
        return True
