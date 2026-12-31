"""Arq job registry — product NodeRun execution (Worker only)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from arq import Retry
from arq.connections import ArqRedis
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.access.models import Project
from app.access.work_scopes import select_node_run_scope
from app.config import get_settings
from app.model_registry import load_all_models as _load_all_models
from app.runtime.provider_recovery import provider_attempt_is_active
from app.runtime.provider_recovery import (
    recover_interrupted_provider_jobs as _recover_provider_jobs,
)
from app.shared.db import get_session_factory
from app.shared.errors import (
    AppError,
    NodeRunAlreadyClaimedError,
    ProviderRateLimitedError,
    ProviderTaskCancelledError,
    ProviderTaskPendingError,
)
from app.shared.production_source_evidence import SOURCE_ADMISSION_FAILURES
from app.shared.runtime_admission import record_ready
from app.storage.scratch import sweep_owned_media
from app.workers.heavy_redis import use_heavy_job_pool

# Ensure full MetaData / FK graph is registered in worker process (SQLAlchemy
# needs all related tables present when compiling FLUSH).
_load_all_models()
del _load_all_models
logger = logging.getLogger(__name__)


def _worker_failure_code(exc: Exception) -> str:
    message = str(exc).strip()
    prefix = message.partition(":")[0].strip()
    if prefix in {
        "CANONICAL_REFERENCE_REQUIRED",
        "PROVIDER_CREATE_FAILED",
        "PROVIDER_FAILED",
        "PROVIDER_MEDIA_INVALID",
        "PROVIDER_MEDIA_DOWNLOAD_FAILED",
        "PROVIDER_MEDIA_URL_INVALID",
        "PROVIDER_MEDIA_MISSING",
        "PROVIDER_NOT_CONFIGURED",
        "PROVIDER_RESPONSE_INVALID",
        "PROVIDER_SUBMISSION_UNKNOWN",
        "UPSTREAM_ARTIFACT_MISSING",
        "UPSTREAM_RUN_MISSING",
        "UPSTREAM_TERMINAL_FAILURE",
    }:
        return prefix
    if isinstance(exc, AppError):
        detail = exc.details.get("code")
        if isinstance(detail, str) and detail in SOURCE_ADMISSION_FAILURES | {
            "COMPLETE_FILM_INPUT_CHANGED",
            "FILM_EDIT_FORK_STALE",
            "FILM_PLAN_RETIRED",
            "PLANNED_EXECUTION_STALE",
            "PLANNED_EXECUTION_MISSING",
            "PLANNED_EXECUTION_UNAVAILABLE",
            "PLANNED_FORMAL_SELECTION_STALE",
            "PLANNED_SUBMISSION_LIMIT_REACHED",
            "PLANNED_TIMELINE_STALE",
            "COMPLETE_FILM_AWAITING_TECHNICAL_REVIEW",
            "EDIT_SOURCE_AUDIO_UNAVAILABLE",
            "RECOVERY_ORIGINAL_OPERATION_MISMATCH",
        }:
            return detail
        if exc.code != "VALIDATION_ERROR":
            return exc.code
    return "WORKER_ERROR"


async def recover_interrupted_provider_jobs(ctx: dict[str, Any]) -> dict[str, int]:
    """Compatibility startup entry; the resident dispatcher owns periodic scans."""
    redis = ctx.get("redis")
    if isinstance(redis, ArqRedis):
        await use_heavy_job_pool(redis)
    if get_settings().runtime_admission_mode == "maintenance":
        result = {"scanned": 0, "resumed": 0, "unknown": 0, "failed": 0, "timed_out": 0}
    else:
        await asyncio.to_thread(sweep_owned_media)
        result = await _recover_provider_jobs(ctx, session_factory=get_session_factory())
    record_ready("worker-heavy")
    return result


async def recover_interrupted_director_turns(ctx: dict[str, Any]) -> dict[str, int]:
    """Fail-stop stale text submissions and expired turns after restart.

    This recovery path only reads/updates DirectorTurn coordination facts. It
    never invokes a text model, creates a NodeRun, or submits media.
    """

    from app.access.guard import select_access_scope
    from app.access.work_scopes import list_recoverable_director_turn_scopes
    from app.director.agent_leases import recover_expired
    from app.director.stream_emitter import TurnStreamScope, notify_turn_changed
    from app.director.submission_review import review_pending_submissions
    from app.director.turn_service import DirectorTurnService

    # ARQ shallow-copies its context per job; initialize shared sweep state at
    # startup so cursor updates survive across cron invocations in this worker.
    ctx.setdefault("director_scan_state", {"cursor": None})
    factory = get_session_factory()
    recovered = 0
    unchanged = 0
    async with factory() as session:
        candidates = await list_recoverable_director_turn_scopes(session, limit=50)
        for turn_id, scope in candidates:
            await select_access_scope(
                session,
                user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                project_id=scope.project_id,
            )
            try:
                service = DirectorTurnService(session)
                before = await service.get(project_id=scope.project_id, turn_id=turn_id)
                if before.turn_kind == "agent":
                    await session.scalar(select(Project.id).where(
                        Project.id == scope.project_id,
                    ).with_for_update())
                    await session.refresh(before, with_for_update=True)
                    # An Agent Turn never resumes: a lost owner becomes terminal
                    # so a possibly billed text submission is never replayed.
                    changed = await recover_expired(
                        session, project_id=scope.project_id, turn=before
                    )
                    stream_scope = TurnStreamScope(
                        before.workspace_id, before.project_id, before.actor_id, before.id,
                    )
                    await session.commit()
                    if changed:
                        recovered += 1
                        await notify_turn_changed(stream_scope, get_settings())
                    else:
                        unchanged += 1
                    continue
                if before.runtime_execution_id is not None:
                    unchanged += 1
                    await session.rollback()
                    continue
                revision = before.revision
                after = await service.recover_interrupted(
                    project_id=scope.project_id,
                    turn_id=turn_id,
                )
                if after.revision != revision:
                    recovered += 1
                else:
                    unchanged += 1
                await session.commit()
            except Exception:  # noqa: BLE001 - one turn cannot block sibling recovery
                await session.rollback()
                logger.exception("Unable to recover DirectorTurn %s", turn_id)
        await review_pending_submissions(session)
        await session.commit()
    return {"recovered": recovered, "unchanged": unchanged}


async def reconcile_waiting_director_turns(ctx: dict[str, Any]) -> dict[str, int]:
    """Low-rate, browser-independent reconciliation for runtime-bound Director turns."""

    from app.access.guard import select_access_scope
    from app.access.work_scopes import list_reconcilable_director_turn_scopes
    from app.director.runtime.reconcile import DirectorRuntimeFactReconciler
    from app.director.turn_service import ACTIVE_TURN_STATUSES, DirectorTurnService
    from app.production.application.facts import ProductionFacts
    from app.shared.errors import ConflictError

    factory = get_session_factory()
    reconciled = 0
    unchanged = 0
    failed = 0
    async with factory() as session:
        scan_state = ctx.setdefault("director_scan_state", {"cursor": None})
        cursor = scan_state["cursor"]
        candidates = await list_reconcilable_director_turn_scopes(
            session, limit=50, after_turn_id=UUID(cursor) if cursor else None
        )
        # Stable keyset pagination advances past unchanged or invalid turns.
        # Restart begins a new sweep; reconciliation itself is idempotent.
        scan_state["cursor"] = str(candidates[-1][0]) if candidates else None
        for turn_id, scope in candidates:
            await select_access_scope(
                session,
                user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                project_id=scope.project_id,
            )
            try:
                service = DirectorTurnService(session)
                turn = await service.get(
                    project_id=scope.project_id,
                    turn_id=turn_id,
                )
                if turn.turn_kind == "agent":
                    unchanged += 1
                    await session.rollback()
                    continue
                if turn.runtime_execution_id is None:
                    if turn.status in ACTIVE_TURN_STATUSES:
                        await service.compare_and_set(
                            turn=turn,
                            expected_statuses=tuple(ACTIVE_TURN_STATUSES),
                            target_status="stale",
                            updates={
                                "wait_reason": "runtime_binding_missing",
                                "last_error": (
                                    "Director turn has no runtime binding; "
                                    "legacy coordination is not resumed."
                                ),
                            },
                        )
                        reconciled += 1
                    else:
                        unchanged += 1
                    await session.commit()
                    continue
                wakeup = await DirectorRuntimeFactReconciler(
                    session, read_tracking=ProductionFacts(session).tracking,
                ).reconcile(turn)
                if wakeup is None:
                    unchanged += 1
                else:
                    reconciled += 1
                await session.commit()
            except ConflictError as exc:
                failed += 1
                if exc.details.get("code") == "DIRECTOR_TURN_LIMIT_REACHED":
                    await session.commit()
                else:
                    await session.rollback()
            except Exception:  # noqa: BLE001 - one turn cannot block sibling reconciliation
                failed += 1
                await session.rollback()
                logger.exception("Unable to reconcile DirectorTurn %s", turn_id)
    return {"reconciled": reconciled, "unchanged": unchanged, "failed": failed}


async def execute_node_run(ctx: dict[str, Any], node_run_id: str) -> dict[str, Any]:
    """Worker job: execute media NodeRun via product_path (Adapter OK here)."""
    from sqlalchemy import select

    from app.execution.composite_media import composite_inputs_pending
    from app.execution.models import NodeRun, ProviderOperation
    from app.execution.product_path import claim_media_node_run, execute_media_node_run
    from app.execution.runtime_invariants import (
        evaluate_required_dependencies,
        fail_run_for_dependency,
    )
    from app.execution.scheduling import node_run_is_due, provider_retry_delay
    from app.production.planned_selection import notify_film_candidate_changed

    _ = ctx
    factory = get_session_factory()
    run_uuid = UUID(node_run_id)
    scope = None
    claimed_started_at: datetime | None = None
    async with factory() as session:
        try:
            mode = get_settings().runtime_admission_mode
            if mode == "maintenance":
                return {"status": "maintenance", "node_run_id": node_run_id}
            scope = await select_node_run_scope(session, node_run_id=run_uuid)
            if scope is None:
                return {"status": "failed", "error": "node_run not found"}
            # Serialize admission with recovery and other queue generations.
            # A running attempt owns started_at for at most the heavy timeout
            # (1800s) plus a 60s margin. Do not steal it, even when its last
            # Provider poll is old or an old queue delivers the same NodeRun.
            run = await session.scalar(
                select(NodeRun)
                .where(NodeRun.id == run_uuid)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if run is None:
                raise NodeRunAlreadyClaimedError()
            if mode == "recovery_only":
                from app.execution.models import GraphNode
                from app.execution.provider_recovery_audit import verified_observation

                if run.status in {"completed", "cached", "completed_after_cancel"}:
                    prior = await execute_media_node_run(
                        session, node_run_id=run_uuid, already_claimed=True
                    )
                    return {
                        "status": run.status,
                        "node_run_id": node_run_id,
                        "artifact_id": str(prior.artifact_id),
                    }
                node = await session.get(GraphNode, run.graph_node_id)
                operation = await session.scalar(
                    select(ProviderOperation)
                    .where(ProviderOperation.node_run_id == run.id)
                    .order_by(
                        ProviderOperation.attempt_no.desc(), ProviderOperation.created_at.desc()
                    )
                    .limit(1)
                )
                if (
                    run.status not in {"queued", "running", "cancel_requested"}
                    or node is None
                    or node.node_type not in {"keyframe", "video"}
                    or operation is None
                    or not verified_observation(run, operation)
                ):
                    return {"status": "recovery_only", "node_run_id": node_run_id}
            if not node_run_is_due(run, now=datetime.now(UTC)):
                await session.rollback()
                return {"status": "not_due", "node_run_id": node_run_id}
            resuming = run.status in {"running", "cancel_requested"}
            if resuming and provider_attempt_is_active(run.started_at, now=datetime.now(UTC)):
                raise NodeRunAlreadyClaimedError()

            if run.status == "cancelled":
                return {"status": "cancelled", "node_run_id": node_run_id}
            dependency = await evaluate_required_dependencies(session, run=run)
            if dependency.action == "defer":
                raise Retry(defer=5)
            if dependency.action == "fail":
                await fail_run_for_dependency(
                    session,
                    run=run,
                    decision=dependency,
                )
                await session.commit()
                return {
                    "status": "failed",
                    "node_run_id": node_run_id,
                    "error_code": dependency.error_code,
                }
            if await composite_inputs_pending(session, run=run):
                raise Retry(defer=5)
            await claim_media_node_run(session, node_run_id=run_uuid)
            if resuming:
                # claim_media_node_run already timestamps queued claims, but
                # historically returned resumable running rows without a new
                # timestamp. Persist this attempt's lease before polling/I/O.
                run.started_at = datetime.now(UTC)
                await session.commit()
                await select_node_run_scope(session, node_run_id=run_uuid)
            claimed_started_at = run.started_at
            from app.director.story_media_sources import recheck_workbench_story_media_sources
            from app.workers.planned_dispatch import require_node_run_dispatch

            result = await execute_media_node_run(
                session,
                node_run_id=run_uuid,
                already_claimed=True,
                check_workbench_story_sources=recheck_workbench_story_media_sources,
                before_planned_dispatch=require_node_run_dispatch,
            )
            terminal_status = run.status
            if terminal_status == "completed":
                snapshot = run.input_snapshot or {}
                if isinstance(snapshot.get("planned_execution"), dict):
                    await notify_film_candidate_changed(
                        session, project_id=run.project_id, node_run_id=run.id,
                    )
                elif snapshot.get("node_key") in {"identity_review", "video_drift_review"}:
                    upstream_id = snapshot.get("upstream_node_run_id")
                    upstream_artifact_id = snapshot.get("upstream_artifact_id")
                    if isinstance(upstream_id, str) and isinstance(upstream_artifact_id, str):
                        try:
                            review_target = UUID(upstream_id), UUID(upstream_artifact_id)
                        except ValueError:
                            pass  # Old review snapshots may lack canonical lineage.
                        else:
                            await notify_film_candidate_changed(
                                session, project_id=run.project_id, node_run_id=review_target[0],
                                artifact_id=review_target[1],
                            )
            await session.commit()
            return {
                "status": terminal_status,
                "node_run_id": str(result.node_run_id),
                "artifact_id": str(result.artifact_id),
                "object_key": result.object_key,
                "content_hash": result.content_hash,
                "byte_size": result.byte_size,
                "identity_status": result.identity_status,
                "node_type": result.node_type,
            }
        except NodeRunAlreadyClaimedError:
            await session.rollback()
            return {"status": "already_claimed", "node_run_id": node_run_id}
        except ProviderTaskPendingError:
            await session.rollback()
            return {"status": "provider_pending", "node_run_id": node_run_id}
        except ProviderTaskCancelledError:
            await session.rollback()
            return {"status": "cancelled", "node_run_id": node_run_id}
        except ProviderRateLimitedError as exc:
            await session.rollback()
            retry_after = provider_retry_delay(
                exc.details.get("retry_after_seconds"), now=datetime.now(UTC)
            )
            # Requeue the claimed run so the dispatcher re-enqueues it after
            # Retry-After (plan §11.2: 429 follows Retry-After, new attempt).
            try:
                async with factory() as s2:
                    if await select_node_run_scope(s2, node_run_id=run_uuid) is not None:
                        run2 = await s2.get(NodeRun, run_uuid)
                        if run2 is not None and run2.status == "running":
                            run2.status = "queued"
                            run2.started_at = None
                            try:
                                run2.next_attempt_at = datetime.now(UTC) + timedelta(
                                    seconds=retry_after
                                )
                            except OverflowError:
                                run2.next_attempt_at = datetime.max.replace(tzinfo=UTC)
                            await s2.commit()
            except Exception:  # noqa: BLE001 - requeue must not mask the Retry
                pass
            raise Retry(defer=max(retry_after, 1.0)) from None
        except asyncio.CancelledError:
            await session.rollback()
            raise
        except Retry:
            await session.rollback()
            raise
        except Exception as exc:  # noqa: BLE001
            await session.rollback()
            # Fail-stop after a claimed Provider attempt. Failed runs are not
            # automatically requeued, so an ambiguous remote outcome cannot
            # trigger a duplicate submission.
            try:
                async with factory() as s2:
                    if await select_node_run_scope(s2, node_run_id=run_uuid) is None:
                        return {"status": "failed", "error": str(exc)[:300]}
                    # Serialize terminal writes with a local render's commit / expiry sweep.
                    # The DB-error branch below uses its own skip-locked recovery decision.
                    run2 = await s2.get(
                        NodeRun, run_uuid, with_for_update=not isinstance(exc, DBAPIError)
                    )
                    if isinstance(exc, DBAPIError) and run2 is not None:
                        from app.execution.provider_execution import (
                            defer_remote_poll,
                            same_provider_attempt,
                        )

                        run2 = await s2.scalar(
                            select(NodeRun)
                            .where(NodeRun.id == run_uuid)
                            .with_for_update(skip_locked=True)
                            .execution_options(populate_existing=True)
                        )
                        if run2 is None or not same_provider_attempt(
                            run2.started_at, claimed_started_at
                        ):
                            return {"status": "already_claimed", "node_run_id": node_run_id}
                        operation = await s2.scalar(
                            select(ProviderOperation)
                            .where(
                                ProviderOperation.node_run_id == run_uuid,
                                ProviderOperation.execution_path_version == "unified-v1",
                            )
                            .order_by(
                                ProviderOperation.attempt_no.desc(),
                                ProviderOperation.created_at.desc(),
                            )
                            .limit(1)
                        )
                        from app.execution.synchronous_results import synchronous_image_receipt

                        if operation is not None and (
                            operation.provider_operation_id
                            or synchronous_image_receipt(run=run2, operation=operation) is not None
                        ):
                            operation.response_summary = {
                                **dict(operation.response_summary or {}),
                                "last_poll_error": "PERSISTENCE_OBSERVATION_LOST",
                            }
                            try:
                                await defer_remote_poll(
                                    s2,
                                    run=run2,
                                    operation=operation,
                                    delay_seconds=5,
                                    expected_started_at=claimed_started_at,
                                )
                            except ProviderTaskPendingError:
                                return {"status": "provider_pending", "node_run_id": node_run_id}
                        if operation is not None and operation.status == "submission_started":
                            operation.status = "unknown_submission"
                            operation.error_code = "PROVIDER_SUBMISSION_UNKNOWN"
                            operation.error_summary = (
                                "Submission persistence failed; reconcile before any new Create"
                            )
                            run2.status = "failed"
                            run2.error_code = operation.error_code
                            run2.error_summary = operation.error_summary
                            run2.output_summary = {
                                "status": "failed",
                                "error_code": operation.error_code,
                                "worker_boundary": True,
                            }
                            run2.finished_at = datetime.now(UTC)
                            operation.completed_at = run2.finished_at
                            await s2.commit()
                            return {"status": "failed", "error_code": "PROVIDER_SUBMISSION_UNKNOWN"}
                    if (
                        run2 is not None
                        and run2.status in {"queued", "cancel_requested"}
                        and run2.started_at is None
                        and (run2.output_summary or {}).get("status") == "provider_pending"
                    ):
                        logger.exception(
                            "Provider poll scheduling failed for NodeRun %s", node_run_id
                        )
                        return {
                            "status": "provider_pending",
                            "node_run_id": node_run_id,
                            "error_code": _worker_failure_code(exc),
                        }
                    if run2 is not None and run2.status in {
                        "queued",
                        "running",
                        "cancel_requested",
                    }:
                        run2.status = "failed"
                        run2.error_code = _worker_failure_code(exc)
                        # Some transport errors have an empty str() (e.g. a bare
                        # TimeoutError). Record the exception class so a transient
                        # network failure is diagnosable instead of an empty summary.
                        message = str(exc).strip()
                        run2.error_summary = (
                            message[:500] if message else f"{type(exc).__name__} (no message)"
                        )
                        run2.finished_at = datetime.now(UTC)
                        run2.output_summary = {
                            "status": "failed",
                            "error_code": run2.error_code,
                            "worker_boundary": True,
                        }
                        from app.production.final_film_uploads import sync_failed_export

                        await sync_failed_export(s2, run2)
                        await s2.commit()
            except Exception:
                logger.exception(
                    "Unable to persist failed NodeRun %s after worker exception",
                    node_run_id,
                )
            return {"status": "failed", "error": str(exc)[:300]}


# The resident dispatcher owns Outbox dispatch. This registry contains NodeRun jobs.
JOB_FUNCTIONS = [execute_node_run]
