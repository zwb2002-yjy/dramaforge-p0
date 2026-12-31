"""Resolve background work from durable records and bind each unit to its owner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import Select, String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace


@dataclass(frozen=True)
class ProjectScope:
    """Owner and workspace reconstructed from the persisted project."""

    user_id: UUID
    workspace_id: UUID
    project_id: UUID


@dataclass(frozen=True)
class OutboxEventScope:
    """Persisted destination for an outbox event."""

    event_id: UUID
    workspace_id: UUID | None


async def _project_scope(session: AsyncSession, project_id: UUID) -> ProjectScope | None:
    row = (
        await session.execute(
            select(Workspace.owner_user_id, Workspace.id, Project.id)
            .select_from(Project)
            .join(Workspace, Workspace.id == Project.workspace_id)
            .join(User, User.id == Workspace.owner_user_id)
            .where(Project.id == project_id, Project.deleted_at.is_(None), User.is_active.is_(True))
        )
    ).one_or_none()
    return ProjectScope(*row) if row is not None else None


def _project_work(
    work_id: InstrumentedAttribute[UUID], project_id: InstrumentedAttribute[UUID],
) -> Select[tuple[UUID, UUID, UUID, UUID]]:
    return (
        select(work_id, Workspace.owner_user_id, Workspace.id, Project.id)
        .select_from(work_id.class_)
        .join(Project, Project.id == project_id)
        .join(Workspace, Workspace.id == Project.workspace_id)
        .join(User, User.id == Workspace.owner_user_id)
        .where(Project.deleted_at.is_(None), User.is_active.is_(True))
    )


async def resolve_node_run_scope(
    session: AsyncSession,
    *,
    node_run_id: UUID,
) -> ProjectScope | None:
    """Resolve worker ownership from persisted records, never queue payloads."""

    from app.execution.models import NodeRun

    run = await session.get(NodeRun, node_run_id)
    if run is None:
        return None
    return await _project_scope(session, run.project_id)


async def resolve_artifact_scope(
    session: AsyncSession,
    *,
    artifact_id: UUID,
) -> ProjectScope | None:
    """Resolve an Artifact's owner scope through its persisted owning project."""

    from app.execution.models import Artifact

    artifact = await session.get(Artifact, artifact_id)
    if artifact is None:
        return None
    return await _project_scope(session, artifact.project_id)


def queued_work_query(
    *,
    limit: int,
    project_id: UUID | None,
    source_commit: str | None,
    after_created_at: datetime | None = None,
    after_node_run_id: UUID | None = None,
) -> Select[tuple[UUID, UUID, UUID, UUID]]:
    from app.execution.models import NodeRun

    stmt = (
        _project_work(NodeRun.id, NodeRun.project_id)
        .where(
            or_(
                NodeRun.status == "queued",
                (NodeRun.status == "cancel_requested") & NodeRun.started_at.is_(None),
            ),
            or_(NodeRun.next_attempt_at.is_(None), NodeRun.next_attempt_at <= datetime.now(UTC)),
        )
        .order_by(NodeRun.created_at, NodeRun.id)
        .limit(max(0, min(500, limit)))
    )
    if project_id is not None:
        stmt = stmt.where(NodeRun.project_id == project_id)
    if source_commit is not None:
        stmt = stmt.where(NodeRun.input_snapshot["source_commit"].as_string() == source_commit)
    if after_created_at is not None and after_node_run_id is not None:
        # A keyset page must not rescan waiting tasks in the same prefix forever.
        stmt = stmt.where(
            or_(
                NodeRun.created_at > after_created_at,
                and_(
                    NodeRun.created_at == after_created_at,
                    NodeRun.id > after_node_run_id,
                ),
            )
        )
    return stmt


async def list_queued_node_run_scopes(
    session: AsyncSession,
    *,
    limit: int,
    project_id: UUID | None = None,
    source_commit: str | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    rows = await session.execute(
        queued_work_query(limit=limit, project_id=project_id, source_commit=source_commit)
    )
    return [
        (run, ProjectScope(owner, workspace, project)) for run, owner, workspace, project in rows
    ]


async def list_queued_node_run_page(
    session: AsyncSession,
    *,
    limit: int,
    project_id: UUID | None = None,
    source_commit: str | None = None,
    after_created_at: datetime | None = None,
    after_node_run_id: UUID | None = None,
) -> list[tuple[UUID, ProjectScope, datetime]]:
    """A keyset page of queued work with the cursor value for the next page."""
    from app.execution.models import NodeRun

    rows = await session.execute(
        queued_work_query(
            limit=limit,
            project_id=project_id,
            source_commit=source_commit,
            after_created_at=after_created_at,
            after_node_run_id=after_node_run_id,
        ).add_columns(NodeRun.created_at)
    )
    return [
        (run, ProjectScope(owner, workspace, project), created_at)
        for run, owner, workspace, project, created_at in rows
    ]


# Heavy attempts are hard-bounded at 1800s. A 60s margin also outlives Arq's
# in-progress grace/result retention. Recovery never steals a fresh attempt.
PROVIDER_RECOVERY_LEASE = timedelta(seconds=1860)


async def list_resumable_provider_node_run_scopes(
    session: AsyncSession,
    *,
    limit: int,
    source_commit: str | None = None,
    after_node_run_id: UUID | None = None,
    stale_before: datetime | None = None,
    include_due: bool = False,
    now: datetime | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Keyset-scan stale latest operations, exposing only persisted project owners."""
    now = now or datetime.now(UTC)
    minimum_age = now - PROVIDER_RECOVERY_LEASE
    cutoff = min(stale_before, minimum_age) if stale_before is not None else minimum_age
    limit = min(max(limit, 0), 50)

    from app.execution.models import NodeRun, ProviderOperation

    latest_operation = (
        select(ProviderOperation.id)
        .where(
            ProviderOperation.node_run_id == NodeRun.id,
            ProviderOperation.execution_path_version == "unified-v1",
        )
        .order_by(ProviderOperation.attempt_no.desc(), ProviderOperation.created_at.desc())
        .limit(1)
        .correlate(NodeRun)
        .scalar_subquery()
    )
    resumed_status = ProviderOperation.status.in_(
        {"submitted", "running", "timed_out", "cancel_requested"}
    )
    has_remote_id = ProviderOperation.provider_operation_id.is_not(None)
    has_synchronous_receipt = cast(
        ProviderOperation.response_summary["synchronous_result"]["schema_version"].as_string(),
        String,
    ) == "1"
    old = (
        NodeRun.status.in_({"running", "cancel_requested"})
        & (func.coalesce(NodeRun.started_at, NodeRun.created_at) < cutoff)
        & (
            func.coalesce(
                ProviderOperation.last_polled_at,
                ProviderOperation.submitted_at,
                ProviderOperation.created_at,
            )
            < cutoff
        )
        & or_(
            resumed_status & or_(has_remote_id, has_synchronous_receipt),
            (ProviderOperation.status == "submission_started")
            & ProviderOperation.provider_operation_id.is_(None)
            & (ProviderOperation.created_at < cutoff),
        )
    )
    admitted: ColumnElement[bool] = old
    if include_due:
        admitted = or_(
            old,
            NodeRun.status.in_({"queued", "cancel_requested"})
            & NodeRun.started_at.is_(None)
            & or_(NodeRun.next_attempt_at.is_(None), NodeRun.next_attempt_at <= now)
            & resumed_status
            & or_(
                has_remote_id & ProviderOperation.resume_token.is_not(None),
                has_synchronous_receipt,
            ),
        )
    stmt = (
        _project_work(NodeRun.id, NodeRun.project_id)
        .join(ProviderOperation, ProviderOperation.id == latest_operation)
        .where(admitted)
        .order_by(NodeRun.id)
        .limit(limit)
    )
    if after_node_run_id is not None:
        stmt = stmt.where(NodeRun.id > after_node_run_id)
    if source_commit is not None:
        stmt = stmt.where(NodeRun.input_snapshot["source_commit"].as_string() == source_commit)
    rows = await session.execute(stmt)
    return [
        (node_run_id, ProjectScope(owner, workspace, project))
        for node_run_id, owner, workspace, project in rows.tuples()
    ]


async def list_pending_outbox_event_scopes(
    session: AsyncSession,
    *,
    limit: int,
    project_id: UUID | None = None,
) -> list[OutboxEventScope]:
    """Find dispatchable event identities and their persisted workspaces."""

    from app.events.models import OutboxEvent
    from app.shared.enums import OutboxStatus

    now = datetime.now(UTC)
    stmt = (
        select(OutboxEvent.event_id, Project.workspace_id)
        .outerjoin(Project, Project.id == OutboxEvent.project_id)
        .where(
            or_(
                (OutboxEvent.status == OutboxStatus.PENDING.value)
                & (OutboxEvent.next_attempt_at <= now),
                (OutboxEvent.status == OutboxStatus.LEASED.value)
                & (OutboxEvent.leased_until < now),
            )
        )
        .order_by(OutboxEvent.created_at, OutboxEvent.event_id)
        .limit(limit)
    )
    if project_id is not None:
        stmt = stmt.where(OutboxEvent.project_id == project_id)
    rows = await session.execute(stmt)
    return [OutboxEventScope(event_id, workspace) for event_id, workspace in rows.tuples()]


async def list_recoverable_director_turn_scopes(
    session: AsyncSession,
    *,
    limit: int,
    stale_before: datetime | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Find stale interrupted/expired turns without trusting queue payloads."""

    now = datetime.now(UTC)
    cutoff = stale_before or now - timedelta(minutes=15)

    from app.director.runtime.models import DirectorRuntimeControl
    from app.director.runtime.versions import AGENT_V2
    from app.director.turn_models import DirectorTurn

    rows = await session.execute(
        _project_work(DirectorTurn.id, DirectorTurn.project_id)
        .outerjoin(
            DirectorRuntimeControl,
            (DirectorRuntimeControl.turn_id == DirectorTurn.id)
            & (DirectorRuntimeControl.project_id == Project.id),
        )
        .where(
            DirectorTurn.status.in_({"queued", "thinking", "awaiting_user", "awaiting_execution"}),
            or_(
                DirectorTurn.deadline <= now,
                (
                    (DirectorTurn.status == "thinking")
                    & (DirectorTurn.transport_status == "submission_started")
                    & (DirectorTurn.updated_at < cutoff)
                ),
                (
                    (DirectorTurn.turn_kind == "agent")
                    & (DirectorTurn.status == "thinking")
                    & (DirectorTurn.agent_lease_expires_at <= now)
                ),
                (
                    (DirectorTurn.turn_kind == "agent")
                    & (DirectorTurn.status == "thinking")
                    & (DirectorTurn.state_schema_version == AGENT_V2)
                    & or_(
                        DirectorRuntimeControl.lease_expires_at.is_(None),
                        DirectorRuntimeControl.lease_expires_at <= now,
                    )
                ),
            ),
        )
        .order_by(DirectorTurn.updated_at, DirectorTurn.id)
        .limit(max(0, limit))
    )
    return [
        (turn_id, ProjectScope(owner, workspace, project))
        for turn_id, owner, workspace, project in rows.tuples()
    ]


async def resolve_agent_turn_scope(
    session: AsyncSession,
    *,
    turn_id: UUID,
) -> ProjectScope | None:
    """Resolve one Agent Turn's ownership before any project-scoped read."""

    from app.director.turn_models import DirectorTurn

    turn = await session.get(DirectorTurn, turn_id)
    if turn is None or turn.turn_kind != "agent":
        return None
    return await _project_scope(session, turn.project_id)


async def list_pending_agent_turn_scopes(
    session: AsyncSession,
    *,
    limit: int,
    after_turn_id: UUID | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Find durably accepted Agent Turns a worker may adopt.

    The scan is the wakeup recovery path: a Redis job or Outbox publish that is
    lost cannot lose the work while the Turn row stays ``queued``.
    """

    from app.director.turn_models import DirectorTurn

    rows = await session.execute(
        _project_work(DirectorTurn.id, DirectorTurn.project_id)
        .where(
            DirectorTurn.turn_kind == "agent",
            DirectorTurn.status == "queued",
            or_(DirectorTurn.deadline.is_(None), DirectorTurn.deadline > datetime.now(UTC)),
        )
        .where(
            DirectorTurn.id > after_turn_id
            if after_turn_id is not None
            else DirectorTurn.id.is_not(None)
        )
        .order_by(DirectorTurn.id)
        .limit(max(0, limit))
    )
    return [
        (turn_id, ProjectScope(owner, workspace, project))
        for turn_id, owner, workspace, project in rows.tuples()
    ]


async def resolve_business_flow_scope(
    session: AsyncSession,
    *,
    instance_id: UUID,
) -> ProjectScope | None:
    """Resolve one flow instance's ownership before any project-scoped read."""

    from app.director.business_flow_models import DirectorBusinessFlowInstance

    instance = await session.get(DirectorBusinessFlowInstance, instance_id)
    if instance is None:
        return None
    return await _project_scope(session, instance.project_id)


async def list_pending_business_flow_scopes(
    session: AsyncSession,
    *,
    limit: int,
    after_instance_id: UUID | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Find non-terminal BusinessFlow instances that still have actionable steps.

    The scan is the durable wakeup path for the Director worker: a lost Redis
    job cannot lose a runnable step or its observation of an accepted shot batch.
    """

    from app.contracts.director_shot_batch import SHOT_BATCH_ACTION
    from app.director.business_flow_models import (
        DirectorBusinessFlowInstance,
        DirectorBusinessFlowStep,
        DirectorBusinessFlowStepAttempt,
    )

    actionable = (
        select(DirectorBusinessFlowStep.id)
        .where(
            DirectorBusinessFlowStep.instance_id == DirectorBusinessFlowInstance.id,
            or_(
                DirectorBusinessFlowStep.status.in_(("pending", "ready", "running")),
                (DirectorBusinessFlowStep.status == "waiting_execution") & select(
                    DirectorBusinessFlowStepAttempt.id,
                ).where(
                    DirectorBusinessFlowStepAttempt.step_id == DirectorBusinessFlowStep.id,
                    DirectorBusinessFlowStepAttempt.action_key == SHOT_BATCH_ACTION,
                    DirectorBusinessFlowStepAttempt.node_run_id.is_not(None),
                ).exists(),
            ),
        )
        .exists()
    )
    rows = await session.execute(
        _project_work(DirectorBusinessFlowInstance.id, DirectorBusinessFlowInstance.project_id)
        .where(
            DirectorBusinessFlowInstance.status.not_in(("succeeded", "failed", "cancelled")),
            actionable,
        )
        .where(
            DirectorBusinessFlowInstance.id > after_instance_id
            if after_instance_id is not None
            else DirectorBusinessFlowInstance.id.is_not(None)
        )
        .order_by(DirectorBusinessFlowInstance.id)
        .limit(max(0, limit))
    )
    return [
        (instance_id, ProjectScope(owner, workspace, project))
        for instance_id, owner, workspace, project in rows.tuples()
    ]


async def list_reconcilable_director_turn_scopes(
    session: AsyncSession,
    *,
    limit: int,
    after_turn_id: UUID | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Find turns whose current Proposal/NodeRun facts may advance a checkpoint."""

    from app.director.turn_models import DirectorTurn

    rows = await session.execute(
        _project_work(DirectorTurn.id, DirectorTurn.project_id)
        .where(
            DirectorTurn.turn_kind != "agent",
            or_(
                DirectorTurn.status == "awaiting_execution",
                (DirectorTurn.status == "awaiting_user")
                & or_(DirectorTurn.proposal_id.is_not(None), DirectorTurn.node_run_ids != []),
            ),
        )
        .where(
            DirectorTurn.id > after_turn_id
            if after_turn_id is not None
            else DirectorTurn.id.is_not(None)
        )
        .order_by(DirectorTurn.id)
        .limit(max(0, limit))
    )
    return [
        (turn_id, ProjectScope(owner, workspace, project))
        for turn_id, owner, workspace, project in rows.tuples()
    ]


async def resolve_research_turn_scope(
    session: AsyncSession,
    *,
    turn_id: UUID,
) -> ProjectScope | None:
    """Resolve one research-analysis Turn's ownership before any scoped read."""

    from app.director.turn_models import DirectorTurn

    turn = await session.get(DirectorTurn, turn_id)
    if turn is None or turn.scope_type != "research_analysis":
        return None
    return await _project_scope(session, turn.project_id)


async def list_pending_research_turn_scopes(
    session: AsyncSession,
    *,
    limit: int,
    after_turn_id: UUID | None = None,
) -> list[tuple[UUID, ProjectScope]]:
    """Find queued research-analysis Turns a worker may adopt.

    The Turn row is the durable wakeup: a lost Redis job cannot lose the work
    while the Turn stays ``queued``.
    """

    from app.director.turn_models import DirectorTurn

    rows = await session.execute(
        _project_work(DirectorTurn.id, DirectorTurn.project_id)
        .where(
            DirectorTurn.scope_type == "research_analysis",
            DirectorTurn.status == "queued",
            or_(DirectorTurn.deadline.is_(None), DirectorTurn.deadline > datetime.now(UTC)),
        )
        .where(
            DirectorTurn.id > after_turn_id
            if after_turn_id is not None
            else DirectorTurn.id.is_not(None)
        )
        .order_by(DirectorTurn.id)
        .limit(max(0, limit))
    )
    return [
        (turn_id, ProjectScope(owner, workspace, project))
        for turn_id, owner, workspace, project in rows.tuples()
    ]


async def select_node_run_scope(
    session: AsyncSession,
    *,
    node_run_id: UUID,
) -> ProjectScope | None:
    """Apply the workspace-owner scope for one NodeRun to this transaction."""
    scope = await resolve_node_run_scope(session, node_run_id=node_run_id)
    if scope is None:
        return None
    await select_access_scope(
        session,
        user_id=scope.user_id,
        workspace_id=scope.workspace_id,
        project_id=scope.project_id,
    )
    return scope


async def select_artifact_scope(
    session: AsyncSession,
    *,
    artifact_id: UUID,
    expected_workspace_id: UUID,
) -> ProjectScope | None:
    """Apply an Artifact's project scope only when it belongs to the workspace."""
    scope = await resolve_artifact_scope(session, artifact_id=artifact_id)
    if scope is None or scope.workspace_id != expected_workspace_id:
        return None
    await select_access_scope(
        session,
        user_id=scope.user_id,
        workspace_id=scope.workspace_id,
        project_id=scope.project_id,
    )
    return scope
