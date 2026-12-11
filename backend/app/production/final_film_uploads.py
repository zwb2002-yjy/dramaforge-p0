"""Recover upload keys journaled before Final Film object-store writes."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.access.work_scopes import select_node_run_scope
from app.delivery.models import Export
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.shared.db import get_session_factory
from app.shared.errors import ValidationAppError
from app.shared.observability import FINAL_FILM_CLEANUP_FAILURES
from app.storage.minio_store import ObjectStore, get_object_store

logger = logging.getLogger(__name__)
UPLOAD_LEASE = timedelta(minutes=31)


LOCAL_OPERATIONS = ("final_film.compose", "edit_session.compose")


async def sync_failed_export(session: AsyncSession, run: NodeRun) -> None:
    if run.status in {"failed", "cancelled"}:
        await session.execute(
            update(Export)
            .where(
                Export.project_id == run.project_id,
                Export.render_node_run_id == run.id,
                Export.result_artifact_id.is_(None),
            )
            .values(status=run.status)
        )
        await session.execute(
            update(ProviderOperation)
            .where(
                ProviderOperation.node_run_id == run.id,
                ProviderOperation.operation_kind.in_(LOCAL_OPERATIONS),
                ProviderOperation.actual_provider == "local_ffmpeg",
                ProviderOperation.status == "submission_started",
                ProviderOperation.provider_operation_id.is_(None),
            )
            .values(status=run.status, error_code=run.error_code, completed_at=run.finished_at)
        )


async def lock_active_render(session: AsyncSession, run: NodeRun) -> None:
    current = await session.scalar(
        select(NodeRun.status)
        .where(NodeRun.id == run.id, NodeRun.project_id == run.project_id)
        .with_for_update()
    )
    if current not in {"queued", "running"}:
        raise ValidationAppError("本地渲染已结束", details={"code": "FINAL_FILM_ATTEMPT_EXPIRED"})


async def reconcile_local_render(session: AsyncSession, run_id: UUID) -> None:
    if await select_node_run_scope(session, node_run_id=run_id) is None:
        await session.rollback()
        return
    run = await session.scalar(
        select(NodeRun)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(
            NodeRun.id == run_id,
            GraphNode.node_key.in_(("final_film_assembly", "edit_session_render")),
        )
        .with_for_update(skip_locked=True, of=NodeRun)
        .execution_options(populate_existing=True)
    )
    if run is None or run.result_artifact_id is not None:
        await session.rollback()
        return
    if run.status in {"running", "cancel_requested"}:
        started = run.started_at or run.created_at
        if started.replace(tzinfo=started.tzinfo or UTC) > datetime.now(UTC) - UPLOAD_LEASE:
            await session.rollback()
            return
        operations = list(
            await session.scalars(
                select(ProviderOperation)
                .where(ProviderOperation.node_run_id == run.id)
                .with_for_update()
            )
        )
        if any(
            op.operation_kind not in LOCAL_OPERATIONS
            or op.actual_provider != "local_ffmpeg"
            or op.provider_operation_id is not None
            for op in operations
        ):
            await session.rollback()
            return
        run.status = "cancelled" if run.status == "cancel_requested" else "failed"
        run.error_code = "LOCAL_RENDER_INTERRUPTED"
        run.error_summary = "本地渲染中断，请重新发起导出。"
        run.finished_at = datetime.now(UTC)
        for op in operations:
            if op.status == "submission_started":
                op.status = run.status
                op.error_code = run.error_code
                op.completed_at = run.finished_at
    await sync_failed_export(session, run)
    await session.commit()


async def cleanup_final_film_uploads(
    session: AsyncSession,
    *,
    node_run_id: UUID,
    store: ObjectStore,
) -> int:
    """Delete only journaled objects with no Artifact; retry failures next sweep.

    A stale local attempt is first fenced by its persisted operation status.
    Object IO happens after commit. Successful deliverables, including artifacts
    reused by a later export, are always retained. An expired/cancelled caller
    does not prove its storage write stopped: keep its keys until the writer
    confirms every put returned, so a late remote write remains discoverable.
    """
    if await select_node_run_scope(session, node_run_id=node_run_id) is None:
        await session.rollback()
        return 0
    run = await session.scalar(
        select(NodeRun).where(NodeRun.id == node_run_id).with_for_update(skip_locked=True)
    )
    if run is None:
        await session.rollback()
        return 0
    operation = await session.scalar(
        select(ProviderOperation)
        .where(
            ProviderOperation.node_run_id == node_run_id,
            ProviderOperation.operation_kind.in_(LOCAL_OPERATIONS),
            ProviderOperation.actual_provider == "local_ffmpeg",
            ProviderOperation.provider_operation_id.is_(None),
        )
        .with_for_update(skip_locked=True)
    )
    if operation is None:
        await session.rollback()
        return 0
    keys = (operation.request_summary or {}).get("upload_objects")
    if not isinstance(keys, list) or not keys:
        await session.rollback()
        return 0
    if operation.status == "submission_started":
        started = operation.submitted_at or operation.created_at
        if started.replace(tzinfo=started.tzinfo or UTC) > datetime.now(UTC) - UPLOAD_LEASE:
            await session.rollback()
            return 0
        if run.status not in {"running", "queued", "cancel_requested", "failed", "cancelled"}:
            await session.rollback()
            return 0
        operation.status = run.status = (
            "cancelled" if run.status in {"cancelled", "cancel_requested"} else "failed"
        )
        operation.error_code = run.error_code = "FINAL_FILM_ATTEMPT_EXPIRED"
        operation.error_summary = run.error_summary = "Interrupted local Final Film upload"
        operation.completed_at = run.finished_at = datetime.now(UTC)
        await sync_failed_export(session, run)
    elif operation.status not in {"succeeded", "failed", "cancelled"}:
        await session.rollback()
        return 0
    uploads_finished = (
        operation.status == "succeeded" or operation.request_summary.get("uploads_finished") is True
    )
    folder = "edit-exports" if operation.operation_kind == "edit_session.compose" else "final-film"
    prefix = f"projects/{run.project_id}/{folder}/{run.id}/"
    safe_keys = [
        key
        for key in keys
        if isinstance(key, str) and key.startswith(prefix) and key.endswith((".mp4", ".srt"))
    ]
    referenced = set(
        (
            await session.scalars(
                select(Artifact.object_key).where(Artifact.object_key.in_(safe_keys))
            )
        ).all()
    )
    # Rotate unresolved writers through the bounded scanner instead of letting
    # the oldest interrupted operations monopolize its first 50 slots.
    operation.updated_at = datetime.now(UTC)
    await session.commit()
    failures = []
    deleted = 0
    for key in safe_keys:
        if key in referenced:
            continue
        try:
            await store.delete_bytes(object_key=key)
            deleted += 1
        except Exception:
            FINAL_FILM_CLEANUP_FAILURES.inc()
            logger.warning("final_film_upload_cleanup_failed run=%s", node_run_id, exc_info=True)
            failures.append(key)
    await select_node_run_scope(session, node_run_id=node_run_id)
    await session.refresh(operation, with_for_update=True)
    if uploads_finished:
        cleared = set(safe_keys) - set(failures)
        current_keys = operation.request_summary.get("upload_objects", [])
        if not isinstance(current_keys, list):
            current_keys = []
        operation.request_summary = {
            **operation.request_summary,
            "upload_objects": [
                key for key in current_keys if not isinstance(key, str) or key not in cleared
            ],
        }
    operation.updated_at = datetime.now(UTC)
    await session.commit()
    return deleted


async def sweep_final_film_uploads(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """Bounded maintenance; the database scanner exposes only ownership IDs."""
    factory = session_factory or get_session_factory()
    async with factory() as session:
        candidates = list(
            await session.scalars(
                text("SELECT node_run_id FROM app.local_render_recovery_contexts(50)")
            )
        )
        await session.rollback()
        for run_id in candidates:
            try:
                await reconcile_local_render(session, run_id)
            except Exception:
                await session.rollback()
                logger.exception("local_render_recovery_failed run=%s", run_id)
        ids = (
            await session.scalars(
                text("SELECT node_run_id FROM app.final_film_upload_contexts(50)")
            )
        ).all()
        await session.rollback()
        for node_run_id in ids:
            try:
                await cleanup_final_film_uploads(
                    session,
                    node_run_id=node_run_id,
                    store=await asyncio.to_thread(get_object_store),
                )
            except Exception:
                await session.rollback()
                FINAL_FILM_CLEANUP_FAILURES.inc()
                logger.warning("final_film_upload_sweep_failed run=%s", node_run_id, exc_info=True)
