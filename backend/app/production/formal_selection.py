"""P4-08 Keyframe formal selection (03 §38).

Formal selection picks a concrete keyframe *artifact* from a keyframe NodeRun of
the shot (candidates come from NodeRun + Artifact, no Candidate table).

Video execution (P4-09) defaults to the formal keyframe and MUST NOT fall back
to "the latest image" when no formal keyframe exists: :func:`require_formal_keyframe`
fails closed instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import historical_promotion_runs, matches_historical_promotion
from app.assets.models import Shot
from app.contracts.production_facts import SUCCESSFUL_NODE_RUN_STATUSES
from app.execution.models import Artifact, GraphNode, NodeRun
from app.production.models import GraphVersion, ProductionGraph
from app.shared.errors import ValidationAppError
from app.shared.execution_branch import is_experiment_run

if TYPE_CHECKING:
    from app.production.planned_selection import PlannedTechnicalSelection

_NO_FORMAL_KEYFRAME = (
    "shot has no formal keyframe; video execution requires a formal keyframe "
    "and must not fall back to the latest image"
)

# ``NodeRun`` is the durable execution status. Cached output and a run that
# observed cancellation after finishing are still successful immutable outputs;
# the declaration lives with the status vocabulary so no spelling can drift in.
_SUCCESSFUL_RUN_STATUSES = SUCCESSFUL_NODE_RUN_STATUSES
_AVAILABLE_ARTIFACT_STATES = {"available", "stored"}


class _ShotVersionConflict(ValidationAppError):
    """A formal-selection version conflict exposed as HTTP 409.

    The historical unit contract catches ``ValidationAppError`` for this
    service, so keep that inheritance while returning the correct conflict
    status at the API boundary.
    """

    def __init__(self, message: str = "shot changed concurrently") -> None:
        super().__init__(
            message,
            details={"code": "SHOT_VERSION_MISMATCH"},
        )
        self.code = "CONFLICT"
        self.status_code = 409


def _matches_candidate(artifact: Artifact, run: NodeRun, node: GraphNode, shot_id: UUID) -> bool:
    expected_type = "image" if node.node_type == "keyframe" else "video"
    expected_stage = "image_keyframe" if node.node_type == "keyframe" else "video"
    snapshot = run.input_snapshot or {}
    snapshot_shot = snapshot.get("shot_id")
    snapshot_stage = snapshot.get("stage")
    snapshot_node = snapshot.get("node_key")
    return (
        run.status in _SUCCESSFUL_RUN_STATUSES
        and artifact.artifact_type == expected_type
        and artifact.storage_state in _AVAILABLE_ARTIFACT_STATES
        and artifact.deleted_at is None
        and run.result_artifact_id in (None, artifact.id)
        and (snapshot_shot is None or str(snapshot_shot) == str(shot_id))
        and (snapshot_stage is None or str(snapshot_stage) == expected_stage)
        and (snapshot_node is None or str(snapshot_node) == node.node_key)
    )


def _eligible_run(
    artifact: Artifact,
    producer: NodeRun,
    node: GraphNode,
    shot_id: UUID,
    promotions: list[NodeRun],
) -> NodeRun | None:
    if not _matches_candidate(artifact, producer, node, shot_id):
        return None
    if not is_experiment_run(producer.input_snapshot):
        return producer
    for run in promotions:
        if (
            matches_historical_promotion(artifact, producer, run)
            and _matches_candidate(artifact, run, node, shot_id)
        ):
            return run
    return None


async def _candidate_lineage(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
    expected_stage: str,
    expected_artifact_type: str,
) -> tuple[Artifact, NodeRun, GraphNode] | None:
    """Return the verified NodeRun lineage for one formal candidate.

    The graph scope is the authoritative shot boundary.  The optional
    ``input_snapshot`` checks strengthen the boundary for newer Workbench
    runs while retaining read compatibility with historical runs that only
    recorded the graph node.  ``produced_by_run_id`` is the Artifact-side
    lineage; when a run has a result pointer it must agree with it as well.
    """
    row = (
        await session.execute(
            select(Artifact, NodeRun, GraphNode)
            .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
            .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
            .join(GraphVersion, GraphVersion.id == GraphNode.graph_version_id)
            .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
            .where(
                Artifact.id == artifact_id,
                Artifact.project_id == project_id,
                NodeRun.project_id == project_id,
                ProductionGraph.project_id == project_id,
                ProductionGraph.scope_type == "shot",
                ProductionGraph.scope_entity_id == shot_id,
                NodeRun.graph_version_id == GraphNode.graph_version_id,
                GraphNode.node_type == expected_stage,
            )
        )
    ).first()
    if row is None:
        return None

    artifact, producer, node = row
    if artifact.artifact_type != expected_artifact_type:
        return None
    promotions = await historical_promotion_runs(
        session, project_id=project_id, producers=[producer],
    )
    run = _eligible_run(artifact, producer, node, shot_id, promotions.get(producer.id, []))
    return (artifact, run, node) if run is not None else None


async def is_shot_media_candidate(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
    keyframe: bool,
) -> bool:
    """The same candidate lineage used by the Shot's review and Formal displays."""
    return (
        await _candidate_lineage(
            session,
            project_id=project_id,
            shot_id=shot_id,
            artifact_id=artifact_id,
            expected_stage="keyframe" if keyframe else "video",
            expected_artifact_type="image" if keyframe else "video",
        )
    ) is not None


async def list_candidate_facts(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_ids: list[UUID],
) -> dict[UUID, list[dict[str, object]]]:
    """List successful image/video artifacts for the supplied shot scope.

    This is a read-side projection of the existing ``NodeRun`` + ``Artifact``
    lineage.  It deliberately does not introduce a Candidate table or a
    second formal-output truth. Archived experimental artifacts require their
    existing formal promotion receipt.
    """
    result: dict[UUID, list[dict[str, object]]] = {shot_id: [] for shot_id in shot_ids}
    if not shot_ids:
        return result

    rows = (
        await session.execute(
            select(Artifact, NodeRun, GraphNode, ProductionGraph)
            .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
            .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
            .join(GraphVersion, GraphVersion.id == GraphNode.graph_version_id)
            .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
            .where(
                Artifact.project_id == project_id,
                NodeRun.project_id == project_id,
                ProductionGraph.project_id == project_id,
                ProductionGraph.scope_type == "shot",
                ProductionGraph.scope_entity_id.in_(shot_ids),
                NodeRun.graph_version_id == GraphNode.graph_version_id,
                GraphNode.node_type.in_(("keyframe", "video")),
                Artifact.artifact_type.in_(("image", "video")),
            )
            .order_by(Artifact.created_at.desc())
        )
    ).all()
    promotions = await historical_promotion_runs(
        session, project_id=project_id, producers=[producer for _, producer, _, _ in rows],
    )
    for artifact, producer, node, graph in rows:
        run = _eligible_run(
            artifact, producer, node, graph.scope_entity_id, promotions.get(producer.id, []),
        )
        if run is None:
            continue
        stage = "image_keyframe" if node.node_type == "keyframe" else "video"
        result.setdefault(graph.scope_entity_id, []).append(
            {
                # ``id`` keeps the envelope convenient for existing opaque
                # candidate consumers; ``artifact_id`` is the explicit
                # command payload source used by the formal action.
                "id": artifact.id,
                "artifact_id": artifact.id,
                "node_run_id": run.id,
                "node_key": node.node_key,
                "stage": stage,
                "status": run.status,
                "artifact_type": artifact.artifact_type,
                "mime_type": artifact.mime_type,
                "content_hash": artifact.content_hash,
                "byte_size": artifact.byte_size,
                "storage_state": artifact.storage_state,
                "created_at": artifact.created_at,
            }
        )

    return result


async def list_formal_candidates(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_ids: list[UUID],
) -> dict[UUID, list[dict[str, object]]]:
    """Candidate facts enriched with the exact server Formal admission."""
    result = await list_candidate_facts(session, project_id=project_id, shot_ids=shot_ids)
    # Formal controls must be driven by the same server admission fact used by
    # the mutation, not by a transient client guess after returning from the
    # review page.  Enrich the existing candidate projection instead of
    # introducing a second candidate/status table.
    from app.production.review_gate import evaluate_artifact_admissions

    targets = [
        (
            shot_id,
            UUID(str(candidate["artifact_id"])),
            "formal_keyframe" if candidate.get("stage") == "image_keyframe" else "formal_video",
        )
        for shot_id, candidates in result.items()
        for candidate in candidates
    ]
    admissions = await evaluate_artifact_admissions(session, project_id=project_id, targets=targets)

    for shot_id, candidates in result.items():
        hash_counts: dict[tuple[object, object], int] = {}
        for candidate in candidates:
            identity = (candidate.get("stage"), candidate.get("content_hash"))
            hash_counts[identity] = hash_counts.get(identity, 0) + 1
        for candidate in candidates:
            stage = (
                "formal_keyframe" if candidate.get("stage") == "image_keyframe" else "formal_video"
            )
            admission = admissions[(shot_id, UUID(str(candidate["artifact_id"])), stage)]
            requirement = admission.requirements[0]
            candidate.update(
                {
                    "review_allowed": admission.allowed,
                    "review_decision": requirement.decision,
                    "review_blocked_reason": requirement.blocked_reason,
                    "review_node_run_id": requirement.review_node_run_id,
                    "duplicate_content": hash_counts.get(
                        (candidate.get("stage"), candidate.get("content_hash")), 0
                    )
                    > 1,
                }
            )
    return result


async def _is_keyframe_candidate(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
) -> bool:
    """True when the artifact is produced by a keyframe NodeRun of this shot."""
    return (
        await _candidate_lineage(
            session,
            project_id=project_id,
            shot_id=shot_id,
            artifact_id=artifact_id,
            expected_stage="keyframe",
            expected_artifact_type="image",
        )
    ) is not None


async def require_stage_admission(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
    stage: str,
) -> None:
    """Fail closed when a stage has no applicable human approval for this Artifact.

    Callers opt in explicitly. The product entry points (the Workbench formal
    selection API) enforce it; migration fixtures and pre-existing data paths
    stay ungated until they are deliberately moved onto the gate.
    """
    from app.production.review_gate import evaluate_artifact_admission

    admission = await evaluate_artifact_admission(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=artifact_id,
        stage=stage,
    )
    if admission.allowed:
        return
    reason = admission.blocker or "REVIEW_DECISION_MISSING"
    raise ValidationAppError(
        "the current artifact has not been approved by a human review decision",
        details={
            "code": "REVIEW_APPROVAL_REQUIRED",
            "reason": reason,
            "stage": stage,
            "review_kind": admission.review_kind,
            "artifact_id": str(artifact_id),
        },
    )


async def _admit_formal_selection(
    session: AsyncSession,
    *,
    shot: Shot,
    artifact_id: UUID,
    stage: str,
    technical_selection: PlannedTechnicalSelection | None,
) -> None:
    if technical_selection is None:
        await require_stage_admission(
            session, project_id=shot.project_id, shot_id=shot.id,
            artifact_id=artifact_id, stage=stage,
        )
        return
    from app.production.planned_selection import require_planned_selection

    expected_stage = "image_keyframe" if stage == "formal_keyframe" else "video"
    if (
        technical_selection.execution.project_id != shot.project_id
        or technical_selection.shot_id != shot.id
        or technical_selection.artifact_id != artifact_id
        or technical_selection.input_shot_version != shot.version
        or technical_selection.stage != expected_stage
    ):
        raise ValidationAppError("计划选用证据与当前候选或镜头版本不一致")
    await require_planned_selection(session, technical_selection)


async def set_formal_keyframe(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
    expected_shot_version: int | None = None,
    technical_selection: PlannedTechnicalSelection | None = None,
) -> Shot:
    """Validate and set ``Shot.formal_keyframe_artifact_id`` (03 §38)."""
    shot = await session.scalar(
        select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id).with_for_update()
    )
    if shot is None:
        raise ValidationAppError("shot not found", details={"code": "SHOT_NOT_FOUND"})
    if expected_shot_version is not None and (shot.version or 1) != expected_shot_version:
        raise _ShotVersionConflict()

    artifact = await session.get(Artifact, artifact_id)
    if artifact is None or artifact.project_id != project_id:
        raise ValidationAppError(
            "artifact not found in project",
            details={"code": "ARTIFACT_NOT_FOUND"},
        )
    if not await _is_keyframe_candidate(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=artifact_id,
    ):
        raise ValidationAppError(
            "artifact is not a keyframe result of this shot",
            details={"code": "NOT_KEYFRAME_CANDIDATE"},
        )
    await _admit_formal_selection(
        session,
        shot=shot,
        artifact_id=artifact_id,
        stage="formal_keyframe",
        technical_selection=technical_selection,
    )
    shot.formal_keyframe_artifact_id = artifact_id
    shot.version = (shot.version or 1) + 1
    return shot


async def require_formal_keyframe(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
) -> Artifact:
    """Return the formal keyframe artifact or fail closed (no latest-image
    fallback for video execution)."""
    shot = await session.get(Shot, shot_id)
    if shot is None or shot.project_id != project_id:
        raise ValidationAppError("shot not found", details={"code": "SHOT_NOT_FOUND"})
    if shot.formal_keyframe_artifact_id is None:
        raise ValidationAppError(
            _NO_FORMAL_KEYFRAME,
            details={"code": "NO_FORMAL_KEYFRAME"},
        )
    artifact = await session.get(Artifact, shot.formal_keyframe_artifact_id)
    if (
        artifact is None
        or artifact.project_id != project_id
        or artifact.artifact_type != "image"
        or artifact.storage_state not in _AVAILABLE_ARTIFACT_STATES
        or artifact.deleted_at is not None
    ):
        raise ValidationAppError(
            _NO_FORMAL_KEYFRAME,
            details={"code": "NO_FORMAL_KEYFRAME"},
        )
    from app.production.review_gate import require_unrejected_first_frame

    await require_unrejected_first_frame(
        session, project_id=project_id, shot_id=shot_id, artifact_id=artifact.id
    )
    return artifact


async def set_formal_video(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    artifact_id: UUID,
    expected_shot_version: int | None = None,
    technical_selection: PlannedTechnicalSelection | None = None,
) -> Shot:
    """Validate and set ``Shot.formal_video_artifact_id`` (03 §39)."""
    shot = await session.scalar(
        select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id).with_for_update()
    )
    if shot is None:
        raise ValidationAppError("shot not found", details={"code": "SHOT_NOT_FOUND"})
    if expected_shot_version is not None and (shot.version or 1) != expected_shot_version:
        raise _ShotVersionConflict()

    artifact = await session.get(Artifact, artifact_id)
    if artifact is None or artifact.project_id != project_id:
        raise ValidationAppError(
            "artifact not found in project",
            details={"code": "ARTIFACT_NOT_FOUND"},
        )
    lineage = await _candidate_lineage(
        session,
        project_id=project_id,
        shot_id=shot_id,
        artifact_id=artifact_id,
        expected_stage="video",
        expected_artifact_type="video",
    )
    if lineage is None:
        raise ValidationAppError(
            "artifact is not a video result of this shot",
            details={"code": "NOT_VIDEO_CANDIDATE"},
        )
    await _admit_formal_selection(
        session,
        shot=shot,
        artifact_id=artifact_id,
        stage="formal_video",
        technical_selection=technical_selection,
    )
    shot.formal_video_artifact_id = artifact_id
    shot.version = (shot.version or 1) + 1
    return shot
