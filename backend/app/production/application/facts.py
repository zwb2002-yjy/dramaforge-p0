"""Production-owned queries expose committed facts without leaking ORM rows."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.guard import require_project_scope, require_workspace_scope
from app.access.models import Project
from app.access.projects import ProjectListMediaQuery
from app.assets.models import Episode, Scene, Shot
from app.contracts.production_facts import (
    ExecutionFact,
    ExecutionTrackingFact,
    FlowExecutionObservation,
)
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.models import ExperimentBranch, GraphVersion, ProductionGraph
from app.shared.errors import ValidationAppError


class ProductionFacts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def project_list_media(self, workspace_id: UUID) -> ProjectListMediaQuery:
        """Select current, available Formal media without a separate list snapshot."""
        require_workspace_scope(self._session, workspace_id)
        usable = Artifact.storage_state == "available"
        counts = (
            select(
                Shot.project_id,
                func.count(Shot.id).label("shot_count"),
                func.count(Artifact.id).label("formal_video_count"),
            )
            .join(Project, Project.id == Shot.project_id)
            .outerjoin(
                Artifact,
                and_(
                    Artifact.id == Shot.formal_video_artifact_id,
                    Artifact.project_id == Shot.project_id,
                    Artifact.mime_type.like("video/%"),
                    Artifact.deleted_at.is_(None),
                    usable,
                ),
            )
            .where(Project.workspace_id == workspace_id, Project.deleted_at.is_(None))
            .group_by(Shot.project_id)
            .subquery()
        )
        cover = (
            select(Artifact.id)
            .select_from(Shot)
            .join(Artifact, Artifact.id == Shot.formal_keyframe_artifact_id)
            .join(Scene, Scene.id == Shot.scene_id)
            .join(Episode, Episode.id == Scene.episode_id)
            .where(
                Shot.project_id == Project.id,
                Episode.project_id == Project.id,
                Artifact.project_id == Project.id,
                Artifact.deleted_at.is_(None),
                usable,
                Artifact.mime_type.in_(("image/png", "image/jpeg", "image/webp", "image/avif")),
            )
            .order_by(Episode.episode_number, Scene.scene_number, Shot.shot_number, Shot.id)
            .limit(1)
            .correlate(Project)
            .scalar_subquery()
        )
        return ProjectListMediaQuery(counts=counts, cover_artifact_id=cover)

    async def flow_observation(
        self, project_id: UUID, node_run_id: UUID,
    ) -> FlowExecutionObservation | None:
        require_project_scope(self._session, project_id)
        node = await self._session.get(NodeRun, node_run_id, populate_existing=True)
        if node is None or node.project_id != project_id:
            return None
        raw_segments = node.input_snapshot.get("segment_run_ids")
        segment_ids = tuple(UUID(str(item)) for item in raw_segments) if isinstance(
            raw_segments, list,
        ) else ()
        operations = (await self._session.execute(
            select(ProviderOperation.id, ProviderOperation.status)
            .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
            .where(
                ProviderOperation.node_run_id.in_((node.id, *segment_ids)),
                NodeRun.project_id == project_id,
            )
            .order_by(ProviderOperation.attempt_no, ProviderOperation.id)
        )).all()
        artifact = (
            await self._session.get(Artifact, node.result_artifact_id)
            if node.result_artifact_id else None
        )
        artifact_id = (
            artifact.id if (
                artifact is not None and artifact.project_id == project_id
                and artifact.storage_state == "available" and artifact.deleted_at is None
            ) else None
        )
        return FlowExecutionObservation(
            node.id, node.status, node.error_code, artifact_id, segment_ids,
            tuple((row.id, row.status) for row in operations),
        )

    async def tracking(self, *, project_id: UUID, run_id: UUID) -> ExecutionTrackingFact:
        require_project_scope(self._session, project_id)
        result = await self._session.execute(
            select(NodeRun, ProductionGraph.scope_entity_id)
            .join(GraphVersion, GraphVersion.id == NodeRun.graph_version_id)
            .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
            .where(NodeRun.id == run_id, NodeRun.project_id == project_id,
                   ProductionGraph.project_id == project_id, ProductionGraph.scope_type == "shot")
            .execution_options(populate_existing=True)
        )
        row = result.one_or_none()
        if row is None:
            raise ValidationAppError("Execution tracking fact not found")
        run, shot_id = row
        snapshot = run.input_snapshot or {}
        plan = snapshot.get("workbench_plan")
        if not isinstance(plan, dict) or snapshot.get("shot_id") != str(shot_id):
            raise ValidationAppError("Execution tracking fact has no valid frozen plan")
        return ExecutionTrackingFact.model_validate({
            "id": run.id, "project_id": project_id, "shot_id": shot_id,
            "status": run.status, "stage": snapshot.get("stage", ""),
            "result_artifact_id": run.result_artifact_id, "input_hash": run.input_hash,
            "command_key": run.idempotency_key, "shot_version": plan.get("expected_shot_version"),
            "model_resolution": snapshot.get("execution_model_resolution") or {},
        })

    async def lock_experiment_ids_for_shots(
        self, project_id: UUID, shot_ids: list[UUID],
    ) -> list[UUID]:
        """Read exact branch membership under the caller's scene-change locks."""
        require_project_scope(self._session, project_id)
        return list(
            await self._session.scalars(
                select(ExperimentBranch.id)
                .where(
                    ExperimentBranch.project_id == project_id,
                    ExperimentBranch.source_shot_id.in_(shot_ids),
                )
                .order_by(ExperimentBranch.id)
                .with_for_update()
            )
        )

    async def executions(
        self, *, project_id: UUID, shot_id: UUID, run_ids: tuple[UUID, ...],
    ) -> tuple[ExecutionFact, ...]:
        require_project_scope(self._session, project_id)
        if not run_ids:
            raise ValidationAppError(
                "Execution fact lookup requires a run link",
                details={"code": "PRODUCTION_EXECUTION_LINK_MISSING"},
            )
        rows = (
            await self._session.execute(
                select(NodeRun)
                .join(GraphVersion, GraphVersion.id == NodeRun.graph_version_id)
                .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
                .where(
                    NodeRun.id.in_(run_ids),
                    NodeRun.project_id == project_id,
                    ProductionGraph.project_id == project_id,
                    ProductionGraph.scope_type == "shot",
                    ProductionGraph.scope_entity_id == shot_id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        facts = {
            row.id: ExecutionFact(
                id=row.id, project_id=project_id, shot_id=shot_id,
                status=row.status, stage=str((row.input_snapshot or {}).get("stage", "")),
                result_artifact_id=row.result_artifact_id,
            )
            for row in rows
        }
        if set(facts) != set(run_ids):
            raise ValidationAppError(
                "Execution link is missing or outside the requested scope",
                details={"code": "PRODUCTION_EXECUTION_LINK_MISSING"},
            )
        return tuple(facts[run_id] for run_id in run_ids)
