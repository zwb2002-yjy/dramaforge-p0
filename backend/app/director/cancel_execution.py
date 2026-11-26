"""Request cancellation only for original, accepted work owned by one MasterRun."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.master_run_models import DirectorMasterRun
from app.execution.models import NodeRun, ProviderOperation
from app.production.run_control import ProductionRunControl
from app.shared.errors import ConflictError, NotFoundError

_ACTIVE = {"queued", "running", "cancel_requested"}
_SUBMITTED = {"submission_started", "submitted", "running", "timed_out", "cancel_requested"}
_COMPLETE = {"completed", "cached", "completed_after_cancel"}


@dataclass(frozen=True)
class _RunExecution:
    node: NodeRun
    operations: set[str]
    unresolved_receipt: bool = False

    @property
    def unknown(self) -> bool:
        return (
            self.unresolved_receipt
            or "unknown_submission" in self.operations
            or self.node.status == "unknown_submission"
        )

    @property
    def in_flight(self) -> bool:
        return (
            self.node.status in _ACTIVE and bool(self.operations & _SUBMITTED) and not self.unknown
        )


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


async def _original_executions(
    session: AsyncSession,
    run: DirectorMasterRun,
) -> tuple[list[_RunExecution], int]:
    attempts = list(
        await session.scalars(
            select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.project_id == run.project_id,
                DirectorBusinessFlowStepAttempt.supervisor_run_id == run.id,
            )
        )
    )
    anchors: dict[UUID, list[DirectorBusinessFlowStepAttempt]] = {}
    unbound_unknown = 0
    for attempt in attempts:
        facts = attempt.receipt_ref or {}
        if facts.get("retained") is True:
            continue
        node_id = attempt.node_run_id
        if node_id is None and attempt.action_key == "complete_film.queue_export":
            node_id = _uuid(facts.get("node_run_id"))
        if node_id is not None:
            anchors.setdefault(node_id, []).append(attempt)
        elif attempt.unresolved_external:
            unbound_unknown += 1
    if not anchors:
        return [], unbound_unknown

    def owned(attempt: DirectorBusinessFlowStepAttempt, node: NodeRun) -> bool:
        scope = node.input_snapshot.get("planned_execution")
        if scope is None:
            return attempt.node_run_id == node.id
        return isinstance(scope, dict) and (
            scope.get("master_run_id") == str(run.id)
            and scope.get("plan_id") == str(attempt.plan_id)
            and scope.get("actor_id") == str(run.actor_id)
            and scope.get("command_key") == attempt.command_key
        )

    base = select(NodeRun).where(
        NodeRun.project_id == run.project_id, NodeRun.created_by == run.actor_id
    )
    nodes = {
        node.id: node
        for node in await session.scalars(
            base.where(NodeRun.id.in_(anchors)).execution_options(populate_existing=True),
        )
        if any(owned(attempt, node) for attempt in anchors[node.id])
    }
    segments: dict[UUID, tuple[NodeRun, int]] = {}
    for node in nodes.values():
        stored = node.input_snapshot.get("segment_run_ids")
        if isinstance(stored, list):
            for index, raw in enumerate(stored):
                if (identity := _uuid(raw)) is not None:
                    segments[identity] = (node, index)
    if segments:
        nodes.update(
            {
                node.id: node
                for node in await session.scalars(
                    base.where(NodeRun.id.in_(segments)).execution_options(populate_existing=True),
                )
                if (
                    node.graph_version_id == segments[node.id][0].graph_version_id
                    and node.idempotency_key
                    == f"{segments[node.id][0].idempotency_key}:seg{segments[node.id][1]}"
                )
            }
        )
    operation_states: dict[UUID, set[str]] = {}
    if nodes:
        rows = await session.execute(
            select(ProviderOperation.node_run_id, ProviderOperation.status).where(
                ProviderOperation.node_run_id.in_(nodes)
            )
        )
        for node_id, status in rows:
            operation_states.setdefault(node_id, set()).add(status)
    executions = {
        node.id: _RunExecution(node, operation_states.get(node.id, set()))
        for node in nodes.values()
    }
    unknown_segment_parents = {
        parent.id
        for identity, (parent, _) in segments.items()
        if identity in executions and executions[identity].unknown
    }
    for node_id, group in anchors.items():
        if not any(attempt.unresolved_external for attempt in group):
            continue
        if node_id not in executions:
            unbound_unknown += 1
        elif node_id not in unknown_segment_parents:
            original = executions[node_id]
            executions[node_id] = _RunExecution(original.node, original.operations, True)
    return list(executions.values()), unbound_unknown


async def stop_production_read(
    session: AsyncSession,
    run: DirectorMasterRun,
) -> dict[str, int]:
    executions, unbound_unknown = await _original_executions(session, run)
    return {
        "in_flight_count": sum(row.in_flight for row in executions),
        "cancellation_requested_count": sum(
            row.in_flight and row.node.status == "cancel_requested" for row in executions
        ),
        "completed_count": sum(
            row.node.status in _COMPLETE and row.node.result_artifact_id is not None
            for row in executions
        ),
        "completed_after_cancel_count": sum(
            row.node.status == "completed_after_cancel" and row.node.result_artifact_id is not None
            for row in executions
        ),
        "cancelled_count": sum(row.node.status == "cancelled" for row in executions),
        "cancelled_before_submission_count": sum(
            row.node.status == "cancelled"
            and (row.node.output_summary or {}).get("cancelled_before_submission") is True
            for row in executions
        ),
        "unresolved_external_count": unbound_unknown + sum(row.unknown for row in executions),
    }


async def request_stop_production(
    session: AsyncSession,
    *,
    project: Project,
    run: DirectorMasterRun,
) -> dict[str, int]:
    """Use existing cancellation admission without waiting on a finishing worker."""
    executions, _ = await _original_executions(session, run)
    eligible = [row.node.id for row in executions if row.node.status in _ACTIVE and not row.unknown]
    if eligible:
        unlocked = await session.scalars(
            select(NodeRun.id)
            .where(
                NodeRun.id.in_(eligible),
                NodeRun.project_id == project.id,
                NodeRun.status.in_(_ACTIVE),
            )
            .order_by(NodeRun.id)
            .with_for_update(skip_locked=True)
        )
        control = ProductionRunControl(session)
        for node_id in unlocked:
            try:
                async with session.begin_nested():
                    await control.request_cancel(project=project, run_id=node_id)
            except (ConflictError, NotFoundError):
                # The original worker might have settled since inspection.
                continue
    return await stop_production_read(session, run)
