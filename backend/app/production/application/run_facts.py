"""Production facts and cancellation for work anchored by an approved run."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import ProjectAccessGuard, require_project_scope
from app.access.models import Project, User
from app.assets.agent_read_service import AgentReadService
from app.assets.models import Shot
from app.contracts.production_facts import (
    ACTIVE_NODE_RUN_STATUSES,
    IN_FLIGHT_PROVIDER_STATUSES,
    SUCCESSFUL_NODE_RUN_STATUSES,
    DiagnosticScope,
    ExecutionDiagnosticsInput,
    ExecutionDiagnosticsRead,
    FlowNodeActivity,
    RunProductionAnchor,
    RunProductionScope,
    RunProductionStop,
)
from app.contracts.production_film import CompleteFilmDialogueSpeaker, CompleteFilmSavedLastFrame
from app.execution.models import NodeRun, ProviderOperation
from app.production.formal_selection import is_shot_media_candidate
from app.production.run_control import ProductionRunControl
from app.production.scope_versions import (
    require_expected_versions,
    require_shot_in_scope,
    resolve_scope_versions,
)
from app.production.shot_reference_bindings import ShotReferenceService
from app.production.trace_query import load_execution_diagnostics
from app.shared.errors import ConflictError, NotFoundError


@dataclass(frozen=True)
class _RunExecution:
    node: NodeRun
    operations: set[str]
    unresolved_receipt: bool = False

    @property
    def unknown(self) -> bool:
        return self.unresolved_receipt or "unknown_submission" in self.operations

    @property
    def in_flight(self) -> bool:
        return (
            self.node.status in ACTIVE_NODE_RUN_STATUSES
            and bool(self.operations & IN_FLIGHT_PROVIDER_STATUSES) and not self.unknown
        )


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


class ProductionRunFacts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def is_shot_media_candidate(
        self, *, project_id: UUID, shot_id: UUID, artifact_id: UUID, keyframe: bool,
    ) -> bool:
        require_project_scope(self._session, project_id)
        return await is_shot_media_candidate(
            self._session, project_id=project_id, shot_id=shot_id, artifact_id=artifact_id,
            keyframe=keyframe,
        )

    async def saved_dialogue_speaker(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID, shot_version: int,
    ) -> CompleteFilmDialogueSpeaker | None:
        from app.production.film_voice import saved_shot_dialogue_speaker

        require_project_scope(self._session, project_id)
        await ProjectAccessGuard(self._session).project(project_id, actor_id)
        shot = await self._session.scalar(select(Shot).where(
            Shot.project_id == project_id, Shot.id == shot_id, Shot.version == shot_version,
        ).execution_options(populate_existing=True))
        return await saved_shot_dialogue_speaker(self._session, shot) if shot is not None else None

    async def saved_video_last_frame(
        self, *, project_id: UUID, actor_id: UUID, shot_id: UUID,
    ) -> CompleteFilmSavedLastFrame | None:
        require_project_scope(self._session, project_id)
        actor = await self._session.get(User, actor_id)
        if actor is None:
            raise NotFoundError("Director goal owner not found")
        saved = await ShotReferenceService(self._session).saved_video_last_frame(
            project_id=project_id, shot_id=shot_id, actor=actor,
        )
        if saved is None:
            return None
        binding, _ = saved
        return CompleteFilmSavedLastFrame(binding_id=binding.id, binding_version=binding.version)

    async def diagnostics(
        self, *, scope: DiagnosticScope, request: ExecutionDiagnosticsInput,
    ) -> ExecutionDiagnosticsRead:
        reader = AgentReadService(
            self._session, actor_id=scope.actor_id, workspace_id=scope.workspace_id,
            project_id=scope.project_id,
        )
        versions = await resolve_scope_versions(
            reader, scope_type=scope.scope_type, scope_entity_id=scope.scope_entity_id,
            expected_versions=scope.expected_versions,
        )
        shot = await reader.shot(request.shot_id)
        require_shot_in_scope(shot, versions)
        observed = dict(versions.observed)
        # Diagnostics always read their request shot; the shared helper only names
        # the rows of the scope itself.
        observed[f"shot:{shot.id}"] = shot.version
        require_expected_versions(scope.expected_versions, observed)
        with self._session.no_autoflush:
            result = await load_execution_diagnostics(
                self._session, project_id=versions.project.id, request=request,
            )
        return result.model_copy(update={"observed_versions": observed})

    async def activity(
        self, project_id: UUID, node_run_ids: tuple[UUID, ...],
    ) -> tuple[FlowNodeActivity, ...]:
        rows = await self._session.execute(
            select(NodeRun.id, NodeRun.status, NodeRun.error_code, ProviderOperation.status)
            .outerjoin(ProviderOperation, (ProviderOperation.node_run_id == NodeRun.id)
                       & (ProviderOperation.purpose == "primary"))
            .where(NodeRun.project_id == project_id, NodeRun.id.in_(node_run_ids))
        )
        return tuple(FlowNodeActivity(*row) for row in rows.tuples())

    async def first_send_never_started(self, project_id: UUID, node_run_id: UUID) -> bool:
        node = await self._session.scalar(select(NodeRun.id).where(
            NodeRun.id == node_run_id, NodeRun.project_id == project_id,
            NodeRun.status == "failed", NodeRun.error_code == "PLANNED_EXECUTION_STALE",
        ).with_for_update(read=True))
        if node is None:
            return False
        operation = await self._session.scalar(select(ProviderOperation.id).where(
            ProviderOperation.node_run_id == node_run_id,
        ).limit(1))
        return operation is None

    async def _original_executions(
        self, scope: RunProductionScope,
    ) -> tuple[list[_RunExecution], int]:
        anchors: dict[UUID, list[RunProductionAnchor]] = {}
        for anchor in scope.anchors:
            anchors.setdefault(anchor.node_run_id, []).append(anchor)
        unbound_unknown = scope.unbound_unknown
        if not anchors:
            return [], unbound_unknown

        def owned(anchor: RunProductionAnchor, node: NodeRun) -> bool:
            execution = node.input_snapshot.get("planned_execution")
            if execution is None:
                return anchor.linked_by_attempt
            return isinstance(execution, dict) and (
                execution.get("master_run_id") == str(scope.master_run_id)
                and execution.get("plan_id") == str(anchor.plan_id)
                and execution.get("actor_id") == str(scope.actor_id)
                and execution.get("command_key") == anchor.command_key
            )

        base = select(NodeRun).where(
            NodeRun.project_id == scope.project_id, NodeRun.created_by == scope.actor_id,
        )
        nodes = {
            node.id: node
            for node in await self._session.scalars(
                base.where(NodeRun.id.in_(anchors)).execution_options(populate_existing=True),
            )
            if any(owned(anchor, node) for anchor in anchors[node.id])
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
                    for node in await self._session.scalars(
                        base.where(NodeRun.id.in_(segments)).execution_options(
                            populate_existing=True,
                        ),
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
            rows = await self._session.execute(
                select(ProviderOperation.node_run_id, ProviderOperation.status).where(
                    ProviderOperation.node_run_id.in_(nodes),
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
            if not any(anchor.unresolved_external for anchor in group):
                continue
            if node_id not in executions:
                unbound_unknown += 1
            elif node_id not in unknown_segment_parents:
                original = executions[node_id]
                executions[node_id] = _RunExecution(original.node, original.operations, True)
        return list(executions.values()), unbound_unknown

    async def stop_status(self, scope: RunProductionScope) -> RunProductionStop:
        executions, unbound_unknown = await self._original_executions(scope)
        return RunProductionStop(
            in_flight_count=sum(row.in_flight for row in executions),
            cancellation_requested_count=sum(
                row.in_flight and row.node.status == "cancel_requested" for row in executions
            ),
            completed_count=sum(
                row.node.status in SUCCESSFUL_NODE_RUN_STATUSES
                and row.node.result_artifact_id is not None
                for row in executions
            ),
            completed_after_cancel_count=sum(
                row.node.status == "completed_after_cancel" and row.node.result_artifact_id
                is not None for row in executions
            ),
            cancelled_count=sum(row.node.status == "cancelled" for row in executions),
            cancelled_before_submission_count=sum(
                row.node.status == "cancelled"
                and (row.node.output_summary or {}).get("cancelled_before_submission") is True
                for row in executions
            ),
            unresolved_external_count=unbound_unknown + sum(row.unknown for row in executions),
        )

    async def request_stop(self, scope: RunProductionScope) -> RunProductionStop:
        """Use the original cancellation admission without waiting on a finishing worker."""
        executions, _ = await self._original_executions(scope)
        eligible = [
            row.node.id for row in executions
            if row.node.status in ACTIVE_NODE_RUN_STATUSES and not row.unknown
        ]
        if eligible:
            project = await self._session.get(Project, scope.project_id)
            if project is None:
                raise NotFoundError("project not found")
            unlocked = await self._session.scalars(
                select(NodeRun.id)
                .where(
                    NodeRun.id.in_(eligible),
                    NodeRun.project_id == scope.project_id,
                    NodeRun.status.in_(ACTIVE_NODE_RUN_STATUSES),
                )
                .order_by(NodeRun.id)
                .with_for_update(skip_locked=True)
            )
            control = ProductionRunControl(self._session)
            for node_id in unlocked:
                try:
                    async with self._session.begin_nested():
                        await control.request_cancel(project=project, run_id=node_id)
                except (ConflictError, NotFoundError):
                    # The original worker might have settled since inspection.
                    continue
        return await self.stop_status(scope)
