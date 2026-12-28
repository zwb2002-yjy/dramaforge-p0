"""P4-05 WorkbenchExecutionService (07 §16 / 03 §35).

Orchestrates one Professional shot execution without any legacy gate:

- Build Plan  (ExecutionModelResolver + P4-02 reference compiler + P4-01 plan)
- Freeze inputs (deterministic plan fingerprint)
- Resolve graph (GraphService, scope_type=shot)
- Create NodeRun (status=queued, worker picks it up)
- Persist snapshot (plan + identity, never secrets)
- Dispatch worker (queued NodeRun -> Worker)

Forbidden here: direct Provider HTTP, automatic model fallback, or Agent
approval. The resolved model identity is frozen into the Workbench plan.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any, Final, Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Episode, Scene, Shot
from app.assets.schemas import editable_shot_director_state
from app.config import get_settings
from app.consistency.identity_policy import identity_evidence_policy_snapshot
from app.contracts.planned_execution import PlannedExecution
from app.contracts.shot_reference import ShotReferenceIntent
from app.execution.models import Artifact, GraphEdge, GraphNode, NodeRun
from app.execution.shot_pipeline import (
    SHOT_PIPELINE_TEMPLATE_KEY,
    shot_pipeline_definition,
)
from app.production.execution_plan import (
    PendingSuggestion,
    WorkbenchExecutionPlan,
    generation_intent_from_plan,
)
from app.production.formal_selection import require_formal_keyframe
from app.production.media_egress import media_egress_preview
from app.production.models import GraphVersion, ProductionGraph, ShotReferenceBinding
from app.production.reference_intents import (
    PURPOSE_TO_ROLE,
    compile_references,
)
from app.production.service import GraphService
from app.providers.capabilities import Capability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.compile_preview import CompilePreview, PreviewReference, preview_compile
from app.providers.effective_options import resolve_generation_options
from app.providers.errors import ProviderError
from app.providers.manifest import (
    InputModeSpec,
    ModelCapabilityManifest,
    ParameterSpec,
    to_v3_model_manifest,
)
from app.providers.model_resolution import ExecutionModelResolution, ExecutionModelResolver
from app.providers.models import ProviderConnection, ProviderConnectionRevision
from app.providers.validator import validate_parameter
from app.providers.workbench_contract import (
    implemented_workbench_options,
    select_workbench_contract,
    validate_mode_roles,
    workbench_fixed_duration,
    workbench_ui_mode,
)
from app.shared.enums import GraphStatus
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

PlanStage = Literal["image_keyframe", "video"]

# Which zero-cost review proves a media candidate, and therefore which node must
# exist next to the media node. Selecting a Formal keyframe or video requires a
# stored human decision, and a decision requires the review run that produced the
# evidence, so the graph of a shot whose media is produced here must carry the
# review node. Without it the gate on `formal-keyframe` / `formal-video` would be
# unsatisfiable: the user could never approve what the pipeline never reviewed.
REVIEW_NODE_FOR_STAGE: Final[dict[PlanStage, tuple[str, str, str]]] = {
    "image_keyframe": ("identity_review", "identity_review", "Identity review"),
    "video": ("video_drift_review", "video_review", "Video drift review"),
}

_STAGE_CONTRACT: Final[dict[PlanStage, tuple[Capability, str, str]]] = {
    "image_keyframe": (
        Capability.IMAGE_GENERATE,
        "keyframe",
        "keyframe",
    ),
    "video": (
        Capability.VIDEO_IMAGE_TO_VIDEO,
        "video",
        "video",
    ),
}

_PURE_UPSTREAM_NODE_TYPES = frozenset({"prompt", "prompt_compose"})
_NODE_RUN_IDEMPOTENCY_MAX_LENGTH: Final[int] = 160


def workbench_request_hash(payload: Mapping[str, object]) -> str:
    """Fingerprint the validated command body, before mutable model resolution."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _workbench_idempotency_key(
    *,
    stage: PlanStage,
    override: str | None,
    plan_fingerprint: str,
) -> str:
    """Keep caller idempotency deterministic while respecting the DB contract."""
    raw = f"workbench:{stage}:{override}" if override else f"workbench:{stage}:{plan_fingerprint}"
    if len(raw) <= _NODE_RUN_IDEMPOTENCY_MAX_LENGTH:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"workbench:{stage}:sha256:{digest}"


async def ensure_stage_review_run(
    session: AsyncSession,
    *,
    project: Project,
    shot: Shot,
    artifact_id: UUID,
    stage: PlanStage,
    created_by: UUID,
    force: bool = False,
) -> NodeRun:
    """Queue (or return) the review run that admits this exact Artifact.

    A candidate can exist before its review evidence does — a graph published
    before the gate existed, or a candidate produced while the tail review was
    still bound to an earlier attempt.  The review page then reports missing
    evidence and the person cannot record any decision, so the candidate needs a
    supported way to obtain its evidence.  This queues the same zero-cost tail
    review; it contacts no Provider and invents no second truth.
    """

    artifact = await session.scalar(
        select(Artifact).where(
            Artifact.id == artifact_id,
            Artifact.project_id == project.id,
            Artifact.deleted_at.is_(None),
        )
    )
    if artifact is None:
        raise WorkbenchExecutionError(
            "artifact not found in project", details={"code": "ARTIFACT_NOT_FOUND"}
        )
    producer = None
    if artifact.produced_by_run_id is not None:
        producer = await session.get(NodeRun, artifact.produced_by_run_id)
    if producer is None or producer.project_id != project.id:
        raise WorkbenchExecutionError(
            "artifact has no admitted production run",
            details={"code": "ARTIFACT_PRODUCER_MISSING"},
        )
    shot_id = str((producer.input_snapshot or {}).get("shot_id") or "")
    if shot_id != str(shot.id):
        raise WorkbenchExecutionError(
            "artifact was not produced for this shot",
            details={"code": "ARTIFACT_SHOT_MISMATCH"},
        )
    review_run = await _queue_stage_review_run(
        session,
        run=producer,
        stage=stage,
        project=project,
        shot=shot,
        created_by=created_by,
        force=force,
    )
    if review_run is None:
        # The published graph carries no review node for this stage, so no
        # evidence can be produced without a new graph version.
        raise WorkbenchExecutionError(
            "the published graph has no review node for this stage",
            details={"code": "REVIEW_NODE_MISSING"},
        )
    return review_run


def _chain_input_hash(payload: dict[str, object]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _review_node_spec(stage: PlanStage) -> dict[str, object]:
    """The JSON node spec for the review that proves this stage's candidate."""
    key, node_type, display_name = REVIEW_NODE_FOR_STAGE[stage]
    return {"key": key, "type": node_type, "display_name": display_name}


async def _queue_stage_review_run(
    session: AsyncSession,
    *,
    run: NodeRun,
    stage: PlanStage,
    project: Project,
    shot: Shot,
    created_by: UUID,
    force: bool = False,
) -> NodeRun | None:
    """Queue the zero-cost review run that admits this media candidate.

    Called right after the media run is created, so the review exists from the
    moment a candidate can be produced. It is the same graph's review node, it
    consumes the media run as its upstream (bound at execution time from the run's
    own artifact), and it contacts no Provider.

    A review of this exact producer is reused rather than queued twice
    (`prepare_formal_tail` materializes the same tail review, and two live runs
    for one node would break the (graph_node_id, attempt_no) identity).  A new
    media candidate gets its own attempt of the tail review, because a human
    decision is bound to the exact upstream Artifact.
    """
    review_key, _review_type, review_name = REVIEW_NODE_FOR_STAGE[stage]
    node = await session.scalar(
        select(GraphNode).where(
            GraphNode.graph_version_id == run.graph_version_id,
            GraphNode.node_key == review_key,
        ).with_for_update()
    )
    if node is None:
        # The graph was published without the review node (a shot created before
        # this stage gained a gate). The media run is already durable; the review
        # is added by the next graph version instead of being invented here.
        return None
    # The review must judge the candidate that was just produced: a decision is
    # bound to the exact upstream Artifact, so reusing the review of a previous
    # candidate would leave this one with evidence that can never be approved.
    # A review for this exact producer is reused; otherwise the new candidate
    # gets its own attempt of the tail review.
    producer_review = await session.scalar(
        select(NodeRun)
        .where(
            NodeRun.graph_node_id == node.id,
            NodeRun.input_snapshot["upstream_node_run_id"].as_string() == str(run.id),
        )
        .order_by(NodeRun.attempt_no.desc(), NodeRun.created_at.desc())
        .limit(1)
    )
    if producer_review is not None and not force:
        return producer_review
    latest = await session.scalar(
        select(NodeRun)
        .where(NodeRun.graph_node_id == node.id)
        .order_by(NodeRun.attempt_no.desc(), NodeRun.created_at.desc())
        .limit(1)
    )
    attempt_no = (latest.attempt_no if latest is not None else 0) + 1
    source_commit = get_settings().source_commit.strip() or "development"
    review_description = str(shot.visual_description or f"Shot {shot.shot_number}").strip()
    snapshot: dict[str, object] = {
        "shot_id": str(shot.id),
        "node_key": review_key,
        "project_id": str(project.id),
        "stage": stage,
        "source_commit": source_commit,
        "prompt": f"{review_name}: {review_description}",
        "plan": {"prompt": f"{review_name}: {review_description}"},
        "visual_description": review_description,
        "visual": review_description,
        # The pure review nodes validate the frozen identity evidence policy
        # before they run; a review run without it would fail closed.
        "identity_evidence_policy": identity_evidence_policy_snapshot(),
        "upstream_artifact_id": str(run.result_artifact_id) if run.result_artifact_id else None,
        "experiment_id": (run.input_snapshot or {}).get("experiment_id"),
        "upstream_node_run_id": str(run.id),
        "professional_unified": True,
        "execution_path": "unified-v1",
    }
    review_run = NodeRun(
        project_id=project.id,
        graph_version_id=run.graph_version_id,
        graph_node_id=node.id,
        attempt_no=attempt_no,
        parent_run_id=latest.id if latest is not None else None,
        idempotency_key=f"workbench:review:{review_key}:{shot.id}:{attempt_no}",
        input_hash=_chain_input_hash(snapshot),
        status="queued",
        input_snapshot=snapshot,
        created_by=created_by,
    )
    session.add(review_run)
    await session.flush()
    return review_run


async def _ensure_pure_chain_upstreams(
    session: AsyncSession,
    *,
    project_id: UUID,
    graph_version_id: UUID,
    target_node_id: UUID,
    shot_id: UUID,
    prompt: str,
    stage: PlanStage,
    created_by: UUID,
) -> None:
    """Create missing queued pure upstream runs for the shot pipeline.

    The Workbench API dispatches one concrete media NodeRun (keyframe/video).
    The frozen shot graph still requires its pure ``prompt`` upstream to have
    a durable run before a media run may execute.  These zero-provider runs
    are created here as queued facts and then picked up by the same
    dispatcher/worker path; the media run waits/retries until they complete.
    """
    edges = (
        (
            await session.execute(
                select(GraphEdge, GraphNode)
                .join(GraphNode, GraphNode.id == GraphEdge.upstream_node_id)
                .where(GraphEdge.graph_version_id == graph_version_id)
                .where(GraphEdge.downstream_node_id == target_node_id)
                .where(GraphEdge.required.is_(True))
                .order_by(GraphEdge.input_port, GraphEdge.position)
            )
        )
        .tuples()
        .all()
    )
    source_commit = get_settings().source_commit.strip() or "development"
    for _edge, node in edges:
        if node.node_type not in _PURE_UPSTREAM_NODE_TYPES:
            continue
        existing = list(
            (
                await session.execute(
                    select(NodeRun)
                    .where(NodeRun.project_id == project_id)
                    .where(NodeRun.graph_version_id == graph_version_id)
                    .where(NodeRun.graph_node_id == node.id)
                    .order_by(NodeRun.attempt_no.desc(), NodeRun.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        latest = existing[0] if existing else None
        if latest is not None and latest.status in {
            "queued",
            "running",
            "completed",
            "cached",
            "completed_after_cancel",
        }:
            continue
        attempt_no = (max((row.attempt_no or 0) for row in existing) + 1) if existing else 1
        payload: dict[str, object] = {
            "plan": {"prompt": prompt},
            "prompt": prompt,
            "project_id": str(project_id),
            "shot_id": str(shot_id),
            "node_key": node.node_key,
            "stage": stage,
            "source_commit": source_commit,
            "professional_unified": True,
            "execution_path": "unified-v1",
        }
        session.add(
            NodeRun(
                project_id=project_id,
                graph_version_id=graph_version_id,
                graph_node_id=node.id,
                attempt_no=attempt_no,
                idempotency_key=(f"workbench:chain:{stage}:{node.node_key}:{shot_id}:{attempt_no}"),
                input_hash=_chain_input_hash(payload),
                status="queued",
                input_snapshot=payload,
                created_by=created_by,
            )
        )
        await session.flush()


class WorkbenchExecutionError(ValidationAppError):
    """Raised when a workbench plan cannot be built or dispatched."""


class WorkbenchExecutionInput(BaseModel):
    """Inputs for one shot execution (image keyframe or video)."""

    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    shot_id: UUID
    experiment_branch_id: UUID | None = None
    stage: PlanStage
    prompt: str = Field(min_length=1)
    semantic_intent: dict[str, JsonValue] = Field(default_factory=dict)
    mode_id: str = Field(min_length=1, max_length=120)
    requested_binding_id: UUID | None = None
    accept_approximations: bool = False
    references: list[ShotReferenceIntent] = Field(default_factory=list)
    expected_shot_version: int | None = None


def _node_run_input_hash(snapshot: dict[str, object]) -> str:
    canonical = json.dumps(
        snapshot,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _deep_merge(left: Mapping[str, object], right: Mapping[str, object]) -> dict[str, object]:
    merged = dict(left)
    for key, value in right.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(
                cast(Mapping[str, object], merged[key]),
                value,
            )
        else:
            merged[key] = value
    return merged


def _skill_guidance(*snapshots: Mapping[str, object]) -> list[dict[str, object]]:
    ordered: dict[str, dict[str, object]] = {}
    for snapshot in snapshots:
        raw = snapshot.get("skill_guidance")
        if not isinstance(raw, list):
            continue
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("skill_key") or "")
            if key:
                ordered[key] = dict(item)
    return list(ordered.values())


def _compose_effective_prompt(
    *,
    base_prompt: str,
    effective_intent: Mapping[str, object],
    skill_guidance: list[dict[str, object]],
    shot_language: Mapping[str, object],
    continuity_context: Mapping[str, object],
) -> str:
    guidance = {
        "priority": ("saved user values > accepted proposal > project override > pack default"),
        "effective_intent": dict(effective_intent),
        "skills": [
            {
                "skill_key": row.get("skill_key"),
                "skill_version": row.get("skill_version"),
                "strategy": row.get("strategy"),
                "outputs": row.get("outputs", []),
            }
            for row in skill_guidance
        ],
        "shot_language": dict(shot_language),
        "continuity": dict(continuity_context),
    }
    if not any((effective_intent, skill_guidance, shot_language, continuity_context)):
        return base_prompt
    encoded = json.dumps(
        guidance,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(encoded) > 20_000:
        raise WorkbenchExecutionError(
            "frozen effective creative intent is too large",
            details={"code": "EFFECTIVE_CREATIVE_INTENT_TOO_LARGE"},
        )
    return f"{base_prompt}\n\n[FROZEN_EFFECTIVE_CREATIVE_INTENT]\n{encoded}"


async def preview_draft_prompt(
    session: AsyncSession, *, project_id: UUID, base_prompt: str,
) -> str:
    """Compose the exact project guidance available before a draft shot exists."""
    profile = await session.scalar(select(ProjectCreativeProfile).where(
        ProjectCreativeProfile.project_id == project_id,
    ).with_for_update(read=True))
    snapshot = _mapping(
        _mapping(profile.strategy_snapshot if profile else {}).get("creative_capabilities")
    )
    return _compose_effective_prompt(
        base_prompt=base_prompt,
        effective_intent=editable_shot_director_state(_mapping(snapshot.get("effective_intent"))),
        skill_guidance=_skill_guidance(snapshot),
        shot_language=_mapping(snapshot.get("shot_director_intent_patch")),
        continuity_context={},
    )


async def freeze_workbench_model_revision(
    session: AsyncSession, *, project: Project, model: ExecutionModelResolution,
) -> ExecutionModelResolution:
    """Use the same concrete connection revision for preview and actual execution."""
    if model.provider_connection_id is None:
        raise WorkbenchExecutionError("resolved provider connection revision is unavailable")
    connection = await session.get(ProviderConnection, model.provider_connection_id)
    if connection is None or connection.workspace_id != project.workspace_id:
        raise WorkbenchExecutionError("resolved provider connection is unavailable")
    revision = await session.scalar(select(ProviderConnectionRevision).where(
        ProviderConnectionRevision.connection_id == connection.id,
    ).order_by(ProviderConnectionRevision.revision_no.desc()).limit(1))
    if revision is None:
        raise WorkbenchExecutionError("resolved provider connection revision is unavailable")
    return model.model_copy(update={
        "provider_connection_revision_id": revision.id,
        "credential_revision_id": revision.credential_revision_id,
    })


class WorkbenchExecutionService:
    """Professional workbench execution orchestration (P4-05)."""

    def __init__(self, session: AsyncSession, *, user_id: UUID) -> None:
        self._session = session
        self._user_id = user_id

    async def hydrate_planned_private_references(
        self, *, project: Project, references: list[ShotReferenceIntent],
    ) -> list[ShotReferenceIntent]:
        """Use Workbench reference order for exact project members before a draft Shot exists."""
        if any(
            ref.source != "private" or ref.resolution_mode != "pinned_version"
            or ref.binding_id is not None or ref.publication_id is not None
            or ref.publication_item_id is not None or ref.public_asset_link_id is not None
            or ref.asset_version_id is None or ref.artifact_id is None
            for ref in references
        ):
            raise WorkbenchExecutionError(
                "draft references must pin private project version members",
                details={"code": "REFERENCE_IDENTITY_INVALID"},
            )
        return await self._hydrate_and_validate_references(
            project=project, shot_id=None, stage="video", references=references,
        )

    async def _hydrate_and_validate_references(
        self,
        *,
        project: Project,
        shot_id: UUID | None,
        stage: PlanStage,
        references: list[ShotReferenceIntent],
    ) -> list[ShotReferenceIntent]:
        """Validate reference lineage before model resolution or graph writes.

        ``ShotReferenceIntent`` deliberately carries identity rather than
        bytes/URLs.  UUID foreign keys therefore are not enough to prove that
        a reference belongs to this Project/Shot.  Resolve the persisted
        Binding/AssetVersion relationship here and hydrate MIME/fingerprint
        from the authoritative Artifact row so the compiler and the frozen
        plan cannot be driven by client-supplied display metadata.
        """

        if shot_id is not None:
            shot = await self._session.scalar(
                select(Shot).where(Shot.id == shot_id, Shot.project_id == project.id)
            )
            if shot is None:
                raise WorkbenchExecutionError(
                    "shot not found",
                    details={"code": "SHOT_NOT_FOUND"},
                )
        if not references:
            return []

        binding_ids = {reference.binding_id for reference in references if reference.binding_id}
        bindings: dict[UUID, ShotReferenceBinding] = {}
        if binding_ids and shot_id is not None:
            binding_rows = (
                (
                    await self._session.execute(
                        select(ShotReferenceBinding)
                        .where(
                            ShotReferenceBinding.id.in_(binding_ids),
                            ShotReferenceBinding.project_id == project.id,
                            ShotReferenceBinding.shot_id == shot_id,
                        )
                        .order_by(
                            ShotReferenceBinding.sort_order,
                            ShotReferenceBinding.created_at,
                            ShotReferenceBinding.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            bindings = {binding.id: binding for binding in binding_rows}

        artifact_ids = {reference.artifact_id for reference in references if reference.artifact_id}
        artifact_rows = (
            (
                await self._session.execute(
                    select(Artifact).where(
                        Artifact.id.in_(artifact_ids),
                        Artifact.project_id == project.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        artifacts = {artifact.id: artifact for artifact in artifact_rows}

        version_ids = {
            reference.asset_version_id for reference in references if reference.asset_version_id
        }
        versions: dict[UUID, AssetVersion] = {}
        if version_ids:
            version_rows = (
                (
                    await self._session.execute(
                        select(AssetVersion).where(
                            AssetVersion.id.in_(version_ids),
                            AssetVersion.project_id == project.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            versions = {version.id: version for version in version_rows}

        hydrated: list[ShotReferenceIntent] = []
        expected_stage = "image" if stage == "image_keyframe" else "video"
        for reference in references:
            binding: ShotReferenceBinding | None = None
            if reference.binding_id is not None:
                binding = bindings.get(reference.binding_id)
                if binding is None:
                    raise WorkbenchExecutionError(
                        "reference binding does not belong to the current shot",
                        details={"code": "REFERENCE_BINDING_MISMATCH"},
                    )
                if binding.purpose != reference.purpose:
                    raise WorkbenchExecutionError(
                        "reference purpose does not match its binding",
                        details={"code": "REFERENCE_BINDING_MISMATCH"},
                    )
                if binding.stage not in {"both", expected_stage}:
                    raise WorkbenchExecutionError(
                        "reference binding is not enabled for this execution stage",
                        details={"code": "REFERENCE_STAGE_MISMATCH"},
                    )
            if binding is not None and binding.public_asset_link_id is not None:
                from app.assets.public_asset_models import (
                    ProjectPublicAssetLink,
                    PublicAssetPublication,
                    PublicAssetPublicationItem,
                )

                link = await self._session.get(
                    ProjectPublicAssetLink, binding.public_asset_link_id
                )
                item = (
                    await self._session.get(
                        PublicAssetPublicationItem, binding.publication_item_id
                    )
                    if binding.publication_item_id is not None
                    else None
                )
                publication = (
                    await self._session.get(PublicAssetPublication, link.publication_id)
                    if link is not None
                    else None
                )
                source_version = (
                    await self._session.get(
                        AssetVersion, publication.source_asset_version_id
                    )
                    if publication is not None
                    else None
                )
                if (
                    link is None
                    or item is None
                    or publication is None
                    or source_version is None
                    or link.detached_at is not None
                    or publication.status != "available"
                    or publication.withdrawn_at is not None
                    or source_version.status != "formal"
                    or item.publication_id != publication.id
                ):
                    raise WorkbenchExecutionError(
                        "public reference is not available",
                        details={"code": "REFERENCE_NOT_RESOLVED"},
                    )
                public_artifact = await self._session.get(Artifact, item.artifact_id)
                if (
                    public_artifact is None
                    or public_artifact.deleted_at is not None
                    or public_artifact.storage_state not in {"available", "stored"}
                ):
                    raise WorkbenchExecutionError(
                        "reference media is unavailable",
                        details={"code": "REFERENCE_NOT_RESOLVED"},
                    )
                hydrated.append(
                    reference.model_copy(
                        update={
                            "source": "public",
                            "publication_id": publication.id,
                            "publication_item_id": item.id,
                            "public_asset_link_id": link.id,
                            "artifact_id": public_artifact.id,
                            "asset_version_id": None,
                            "mime_type": public_artifact.mime_type or reference.mime_type,
                            "fingerprint": public_artifact.content_hash,
                        }
                    )
                )
                continue
            if reference.artifact_id is None:
                raise WorkbenchExecutionError(
                    "reference is missing a concrete artifact_id",
                    details={"code": "REFERENCE_ARTIFACT_REQUIRED"},
                )
            artifact = artifacts.get(reference.artifact_id)
            if artifact is None:
                raise WorkbenchExecutionError(
                    "reference artifact does not belong to the current project",
                    details={"code": "REFERENCE_PROJECT_MISMATCH"},
                )

            if binding is not None and binding.asset_id is not None:
                asset = await self._session.get(Asset, binding.asset_id, populate_existing=True)
                if asset is None or asset.status == "recycled":
                    raise WorkbenchExecutionError(
                        "reference asset is unavailable",
                        details={"code": "REFERENCE_NOT_RESOLVED"},
                    )
            if artifact.deleted_at is not None or artifact.storage_state not in {
                "available",
                "stored",
            }:
                raise WorkbenchExecutionError(
                    "reference media is unavailable", details={"code": "REFERENCE_NOT_RESOLVED"}
                )

            version_id = reference.asset_version_id
            if binding is not None:
                if binding.resolution_mode == "direct_artifact":
                    if binding.artifact_id != artifact.id:
                        raise WorkbenchExecutionError(
                            "reference artifact does not match its binding",
                            details={"code": "REFERENCE_LINEAGE_MISMATCH"},
                        )
                elif binding.resolution_mode == "pinned_version":
                    version_id = binding.asset_version_id
                else:
                    asset = await self._session.scalar(
                        select(Asset).where(
                            Asset.id == binding.asset_id,
                            Asset.project_id == project.id,
                        )
                    )
                    if asset is None or asset.current_version_id is None:
                        raise WorkbenchExecutionError(
                            "reference asset has no current formal version",
                            details={"code": "REFERENCE_NOT_RESOLVED"},
                        )
                    version_id = asset.current_version_id

            if version_id is not None:
                version = versions.get(version_id)
                if version is None:
                    version = await self._session.scalar(
                        select(AssetVersion).where(
                            AssetVersion.id == version_id,
                            AssetVersion.project_id == project.id,
                        )
                    )
                if version is None:
                    raise WorkbenchExecutionError(
                        "reference asset version does not belong to the current project",
                        details={"code": "REFERENCE_PROJECT_MISMATCH"},
                    )
                linked = await self._session.scalar(
                    select(AssetVersionReference.id).where(
                        AssetVersionReference.asset_version_id == version.id,
                        AssetVersionReference.artifact_id == artifact.id,
                        AssetVersionReference.project_id == project.id,
                    )
                )
                if linked is None:
                    raise WorkbenchExecutionError(
                        "reference artifact is not part of the selected asset version",
                        details={"code": "REFERENCE_LINEAGE_MISMATCH"},
                    )

            hydrated.append(
                reference.model_copy(
                    update={
                        "asset_version_id": version_id,
                        "mime_type": artifact.mime_type or reference.mime_type,
                        "fingerprint": artifact.content_hash,
                    }
                )
            )
        # The saved binding order and asset-version reference order are the input
        # slots' authority. The client cannot change model numbering by shuffling IDs.
        binding_order = {binding.id: index for index, binding in enumerate(bindings.values())}
        version_order = (
            await self._session.scalars(
                select(AssetVersionReference)
                .where(
                    AssetVersionReference.project_id == project.id,
                    AssetVersionReference.asset_version_id.in_(
                        [ref.asset_version_id for ref in hydrated if ref.asset_version_id]
                    ),
                )
                .order_by(
                    AssetVersionReference.sort_order,
                    AssetVersionReference.label,
                    AssetVersionReference.id,
                )
            )
        ).all()
        artifact_order = {
            (item.asset_version_id, item.artifact_id): index
            for index, item in enumerate(version_order)
        }
        return sorted(
            hydrated,
            key=lambda ref: (
                binding_order.get(ref.binding_id, len(bindings))
                if ref.binding_id is not None
                else len(bindings),
                artifact_order.get((ref.asset_version_id, ref.artifact_id), 0)
                if ref.asset_version_id is not None and ref.artifact_id is not None
                else 0,
            ),
        )

    async def _compile_prompt_mentions(
        self,
        *,
        project: Project,
        prompt: str,
        references: list[ShotReferenceIntent],
        semantic_intent: dict[str, JsonValue],
    ) -> str:
        """Compile saved @labels into deterministic, auditable media ordinals.

        These are natural-language slot descriptions, not an invented provider
        token syntax. The same ordered Artifact list is consumed by the Worker.
        """
        source_prompt = semantic_intent.get("source_prompt")
        tokens = set(
            re.findall(r"@[\w-]*", source_prompt if isinstance(source_prompt, str) else prompt)
        )
        if not tokens:
            return prompt
        bindings = (
            await self._session.scalars(
                select(ShotReferenceBinding).where(
                    ShotReferenceBinding.project_id == project.id,
                    ShotReferenceBinding.id.in_(
                        [ref.binding_id for ref in references if ref.binding_id]
                    ),
                )
            )
        ).all()
        labels = {binding.id: binding for binding in bindings}
        counts: dict[str, int] = {}
        mappings: list[dict[str, JsonValue]] = []
        for reference in references:
            media = reference.mime_type.split("/", 1)[0]
            counts[media] = counts.get(media, 0) + 1
            binding = labels.get(reference.binding_id) if reference.binding_id is not None else None
            if binding is None or binding.label not in tokens:
                continue
            noun = {"image": "参考图片", "video": "参考视频", "audio": "参考音频"}.get(
                media, "参考素材"
            )
            mappings.append(
                {
                    "label": binding.label,
                    "binding_id": str(binding.id),
                    "binding_version": binding.version,
                    "asset_id": str(binding.asset_id) if binding.asset_id else None,
                    "asset_version_id": str(reference.asset_version_id)
                    if reference.asset_version_id
                    else None,
                    "artifact_id": str(reference.artifact_id),
                    "role": PURPOSE_TO_ROLE.get(reference.purpose),
                    "ordinal": counts[media],
                    "notation": f"{noun}{counts[media]}",
                }
            )
        for token in tokens:
            matches = [binding for binding in bindings if binding.label == token]
            if len(matches) != 1 or not any(item["label"] == token for item in mappings):
                raise WorkbenchExecutionError(
                    "prompt @reference is unresolved or ambiguous",
                    details={"code": "REFERENCE_MENTION_UNRESOLVED", "label": token},
                )
        semantic_intent["prompt_reference_map"] = cast(JsonValue, mappings)
        return re.sub(
            r"@[\w-]*",
            lambda match: (
                "、".join(
                    str(item["notation"]) for item in mappings if item["label"] == match.group()
                )
                if match.group() in tokens
                else match.group()
            ),
            prompt,
        )

    async def _authoritative_creative_input(
        self,
        *,
        project: Project,
        execution_input: WorkbenchExecutionInput,
    ) -> tuple[str, dict[str, JsonValue]]:
        shot = await self._session.scalar(
            select(Shot).where(
                Shot.id == execution_input.shot_id,
                Shot.project_id == project.id,
            )
        )
        if shot is None:
            raise WorkbenchExecutionError(
                "shot not found",
                details={"code": "SHOT_NOT_FOUND"},
            )
        if (
            execution_input.expected_shot_version is not None
            and shot.version != execution_input.expected_shot_version
        ):
            raise WorkbenchExecutionError(
                "shot changed before execution plan preview",
                details={
                    "code": "SHOT_VERSION_MISMATCH",
                    "expected_version": execution_input.expected_shot_version,
                    "actual_version": shot.version,
                },
            )
        configured_prompt = (
            shot.image_prompt if execution_input.stage == "image_keyframe" else shot.video_prompt
        )
        base_prompt = (configured_prompt or "").strip() or shot.visual_description.strip()
        if not base_prompt:
            raise WorkbenchExecutionError(
                "saved Shot has no executable prompt",
                details={"code": "SHOT_PROMPT_REQUIRED"},
            )
        if execution_input.prompt.strip() != base_prompt:
            raise WorkbenchExecutionError(
                "submitted prompt does not match the saved Shot design",
                details={"code": "EXECUTION_PROMPT_MISMATCH"},
            )

        scene = await self._session.scalar(
            select(Scene)
            .join(Episode, Episode.id == Scene.episode_id)
            .where(
                Scene.id == shot.scene_id,
                Episode.project_id == project.id,
            )
        )
        if scene is None:
            raise WorkbenchExecutionError(
                "scene not found",
                details={"code": "SCENE_NOT_FOUND"},
            )
        profile = await self._session.scalar(
            select(ProjectCreativeProfile).where(ProjectCreativeProfile.project_id == project.id)
        )
        project_snapshot = _mapping(
            _mapping(profile.strategy_snapshot if profile else {}).get("creative_capabilities")
        )
        scene_design = _mapping(scene.design_state)
        shot_state = editable_shot_director_state(shot.director_state or {})
        scene_snapshot = _mapping(scene_design.get("creative_capabilities"))
        shot_snapshot = _mapping(shot_state.get("creative_capabilities"))
        effective_intent = editable_shot_director_state(
            _deep_merge(
                _deep_merge(
                    _mapping(project_snapshot.get("effective_intent")),
                    _mapping(scene_snapshot.get("effective_intent")),
                ),
                _mapping(shot_snapshot.get("effective_intent")),
            )
        )
        value_sources = {
            **{
                str(key): "project_default"
                for key in _mapping(project_snapshot.get("value_sources"))
            },
            **{
                str(key): str(value)
                for key, value in _mapping(scene_snapshot.get("value_sources")).items()
            },
            **{
                str(key): str(value)
                for key, value in _mapping(shot_snapshot.get("value_sources")).items()
            },
        }
        skills = _skill_guidance(project_snapshot, scene_snapshot, shot_snapshot)
        shot_language = _deep_merge(
            _deep_merge(
                _mapping(project_snapshot.get("shot_director_intent_patch")),
                _mapping(scene_snapshot.get("shot_director_intent_patch")),
            ),
            _mapping(shot_snapshot.get("shot_director_intent_patch")),
        )
        continuity_context = _mapping(scene_design.get("continuity_context"))
        prompt = _compose_effective_prompt(
            base_prompt=base_prompt,
            effective_intent=effective_intent,
            skill_guidance=skills,
            shot_language=shot_language,
            continuity_context=continuity_context,
        )
        director_state = dict(shot_state)
        director_state.pop("creative_capabilities", None)
        request_tags = {
            key: value
            for key, value in execution_input.semantic_intent.items()
            if key in {"repair", "repair_request_id", "repair_step"}
        }
        semantic: dict[str, JsonValue] = {
            "intent": (
                "shot_keyframe" if execution_input.stage == "image_keyframe" else "shot_video"
            ),
            "project_id": str(project.id),
            "scene_id": str(scene.id),
            "shot_id": str(shot.id),
            "shot_version": shot.version,
            "scene_version": scene.version,
            "visual_description": shot.visual_description,
            "source_prompt": base_prompt,
            "director_state": cast(JsonValue, director_state),
            "effective_creative_intent": cast(JsonValue, effective_intent),
            "creative_value_sources": cast(JsonValue, value_sources),
            "skill_guidance": cast(JsonValue, skills),
            "shot_language": cast(JsonValue, shot_language),
            "continuity_context": cast(JsonValue, continuity_context),
            "creative_snapshot_hashes": cast(
                JsonValue,
                {
                    **(
                        {"project": project_snapshot.get("compiled_hash")}
                        if project_snapshot
                        else {}
                    ),
                    "scene": scene_snapshot.get("compiled_hash"),
                    "shot": shot_snapshot.get("compiled_hash"),
                },
            ),
            "request_tags": cast(JsonValue, request_tags),
        }
        # Only repair provenance is allow-listed caller metadata. Keep its historical
        # top-level shape for Worker/trace compatibility while also grouping
        # all caller tags under request_tags for inspection.
        semantic.update(request_tags)
        return prompt, semantic

    async def _pending_creative_suggestions(
        self,
        *,
        project: Project,
        semantic_intent: Mapping[str, object],
    ) -> list[PendingSuggestion]:
        """Template recommendations the creative profile records but this plan does not use.

        Execution only consumes the compiled creative snapshot; the profile's
        ``selected_*`` fields are what a template proposed at creation time.
        Reporting the difference keeps a recommendation from being presented as
        an applied Provider control.
        """
        profile = (
            await self._session.execute(
                select(ProjectCreativeProfile).where(
                    ProjectCreativeProfile.project_id == project.id
                )
            )
        ).scalar_one_or_none()
        if profile is None:
            return []
        raw_skill_rows = semantic_intent.get("skill_guidance")
        skill_rows: list[object] = raw_skill_rows if isinstance(raw_skill_rows, list) else []
        compiled_skills = {
            str(row.get("skill_key") or "")
            for row in skill_rows
            if isinstance(row, Mapping) and row.get("skill_key")
        }
        shot_language = _mapping(semantic_intent.get("shot_language"))
        suggestions: list[PendingSuggestion] = []
        project_snapshot = _mapping(
            _mapping(profile.strategy_snapshot).get("creative_capabilities")
        )
        uses_project_defaults = bool(project_snapshot.get("compiled_hash")) and _mapping(
            semantic_intent.get("creative_snapshot_hashes")
        ).get("project") == project_snapshot.get("compiled_hash")
        for style_id in profile.selected_style_ids or []:
            if (
                uses_project_defaults
                and _mapping(project_snapshot.get("style")).get("key") == style_id
            ):
                continue
            suggestions.append(
                PendingSuggestion(
                    key=f"style:{style_id}",
                    label=str(style_id),
                    reason=(
                        "模板选定的风格只写入项目创作档案，本次执行未使用它；"
                        "它不会作为 Provider 硬参数下发。"
                    ),
                )
            )
        for skill_id in profile.selected_skill_ids or []:
            if str(skill_id) in compiled_skills:
                continue
            suggestions.append(
                PendingSuggestion(
                    key=f"skill:{skill_id}",
                    label=str(skill_id),
                    reason=("该技能尚未编译进本镜头的创作快照，因此本次执行不会注入它的指导文本。"),
                )
            )
        selected_language = profile.selected_shot_language
        if selected_language and not shot_language:
            suggestions.append(
                PendingSuggestion(
                    key=f"shot_language:{selected_language}",
                    label=str(selected_language),
                    reason=(
                        "模板推荐的镜头语言尚未成为本镜头的已保存设计；"
                        "它现在只是建议，不会改变本次执行的镜头参数。"
                    ),
                )
            )
        if profile.selected_genre and not (
            uses_project_defaults
            and _mapping(project_snapshot.get("genre")).get("key") == profile.selected_genre
        ):
            # Unaccepted template recommendations remain annotations.
            suggestions.append(
                PendingSuggestion(
                    key=f"genre:{profile.selected_genre}",
                    label=str(profile.selected_genre),
                    reason=("题材仅作为项目档案记录；它不参与执行计划，也不作为模型参数。"),
                )
            )
        return suggestions

    async def saved_shot_references(
        self,
        *,
        project: Project,
        shot_id: UUID,
        stage: PlanStage,
    ) -> list[ShotReferenceIntent]:
        """Resolve the saved, non-experiment references for a repair preview.

        The same build_plan lineage validator/compiler admits these identities.
        Unresolved bindings fail closed instead of silently disappearing from
        the repaired shot. The resulting plan freezes each concrete artifact.
        """
        bindings = (
            await self._session.scalars(
                select(ShotReferenceBinding)
                .where(
                    ShotReferenceBinding.project_id == project.id,
                    ShotReferenceBinding.shot_id == shot_id,
                    ShotReferenceBinding.experiment_branch_id.is_(None),
                    ShotReferenceBinding.stage.in_(
                        ("both", "image" if stage == "image_keyframe" else "video")
                    ),
                )
                .order_by(
                    ShotReferenceBinding.sort_order,
                    ShotReferenceBinding.created_at,
                    ShotReferenceBinding.id,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        references: list[ShotReferenceIntent] = []
        for binding in bindings:
            version_id = binding.asset_version_id
            if binding.resolution_mode == "current_formal":
                asset = await self._session.scalar(
                    select(Asset)
                    .where(
                        Asset.id == binding.asset_id,
                        Asset.project_id == project.id,
                    )
                    .execution_options(populate_existing=True)
                )
                version_id = asset.current_version_id if asset else None
            if binding.resolution_mode == "direct_artifact":
                artifact_ids = [binding.artifact_id] if binding.artifact_id else []
            elif version_id is not None:
                artifact_ids = list(
                    await self._session.scalars(
                        select(AssetVersionReference.artifact_id)
                        .where(
                            AssetVersionReference.project_id == project.id,
                            AssetVersionReference.asset_version_id == version_id,
                        )
                        .order_by(
                            AssetVersionReference.sort_order,
                            AssetVersionReference.label,
                            AssetVersionReference.id,
                        )
                    )
                )
            else:
                artifact_ids = []
            if not artifact_ids:
                raise WorkbenchExecutionError(
                    "saved reference is unresolved; select its formal asset/version first",
                    details={"code": "REFERENCE_NOT_RESOLVED", "binding_id": str(binding.id)},
                )
            for artifact_id in artifact_ids:
                artifact = await self._session.get(Artifact, artifact_id, populate_existing=True)
                if (
                    artifact is None
                    or artifact.project_id != project.id
                    or artifact.deleted_at is not None
                    or artifact.storage_state not in {"available", "stored"}
                ):
                    raise WorkbenchExecutionError(
                        "saved reference media is unavailable",
                        details={"code": "REFERENCE_NOT_RESOLVED", "binding_id": str(binding.id)},
                    )
                references.append(
                    ShotReferenceIntent(
                        binding_id=binding.id,
                        purpose=binding.purpose,
                        asset_version_id=version_id,
                        artifact_id=artifact_id,
                        resolution_mode=binding.resolution_mode,
                    )
                )
        return references

    async def build_plan(
        self,
        *,
        project: Project,
        execution_input: WorkbenchExecutionInput,
        allow_unaccepted_approximations: bool = False,
        approved_output_options: Mapping[str, JsonValue] | None = None,
        legacy_current: bool = True,
    ) -> WorkbenchExecutionPlan:
        """Resolve model, compile references and freeze a WorkbenchExecutionPlan.

        Fails closed (raises) when the model is unavailable or when capability
        gaps remain (unsupported references are never silently dropped).
        """
        prompt, semantic_intent = await self._authoritative_creative_input(
            project=project,
            execution_input=execution_input,
        )
        from app.director.story_media_sources import (
            STORY_MEDIA_SOURCES,
            read_story_media_sources,
            require_story_media_sources,
        )

        story_sources = await read_story_media_sources(
            self._session, project=project, actor_id=self._user_id,
            shot_id=execution_input.shot_id, semantic=semantic_intent,
        )
        if story_sources:
            await require_story_media_sources(
                self._session, project=project, actor_id=self._user_id, raw=story_sources,
            )
            semantic_intent[STORY_MEDIA_SOURCES] = cast(JsonValue, story_sources)
        references = await self._hydrate_and_validate_references(
            project=project,
            shot_id=execution_input.shot_id,
            stage=execution_input.stage,
            references=list(execution_input.references),
        )
        capability, purpose, _node_key = _STAGE_CONTRACT[execution_input.stage]
        try:
            ui_mode_id = workbench_ui_mode(
                media_kind="video" if execution_input.stage == "video" else "image",
                mode_id=execution_input.mode_id,
            )
        except ValueError as exc:
            raise WorkbenchExecutionError(
                str(exc), details={"code": "MODEL_INPUT_MODE_UNSUPPORTED"}
            ) from exc
        text_video = execution_input.stage == "video" and execution_input.mode_id == "text_to_video"
        last_frame_video = (
            execution_input.stage == "video" and execution_input.mode_id == "last_frame"
        )
        first_last_video = (
            execution_input.stage == "video" and execution_input.mode_id == "first_last_frame"
        )
        reference_video = (
            execution_input.stage == "video" and execution_input.mode_id == "omni_reference"
        )
        if text_video:
            capability = Capability.VIDEO_TEXT_TO_VIDEO
        elif last_frame_video:
            capability = Capability.VIDEO_LAST_FRAME_TO_VIDEO
        elif first_last_video:
            capability = Capability.VIDEO_FIRST_LAST_FRAME
        elif reference_video:
            capability = Capability.VIDEO_REFERENCE_TO_VIDEO
            if not references or not any(
                reference.purpose
                in {
                    "identity",
                    "clothing",
                    "pose",
                    "style",
                    "scene_layout",
                    "scene_lighting",
                    "generic_reference",
                    "action",
                    "camera_language",
                    "audio_rhythm",
                }
                for reference in references
            ):
                raise WorkbenchExecutionError("reference video requires a saved media reference")
        resolution = await ExecutionModelResolver(self._session).resolve(
            project=project,
            capability=capability,
            purpose=purpose,
            mode_id=execution_input.mode_id,
            requested_binding_id=execution_input.requested_binding_id,
        )
        if resolution.status != "RESOLVED" or resolution.catalog_entry_id is None:
            missing_model = resolution.reason or resolution.status
            raise WorkbenchExecutionError(
                f"selected execution model is unavailable: {missing_model}",
                details={
                    "code": missing_model,
                    "resolution_status": resolution.status,
                },
            )

        resolution = await freeze_workbench_model_revision(
            self._session, project=project, model=resolution,
        )
        connection_revision_id = resolution.provider_connection_revision_id
        credential_revision_id = resolution.credential_revision_id

        entry = await self._session.get(ModelCatalogEntry, resolution.catalog_entry_id)
        if entry is None:
            raise WorkbenchExecutionError("resolved catalog entry not found")
        capability_manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
        operation = capability_manifest.operations.get("video.generate")
        if execution_input.stage == "video" and operation and operation.reference_media_limits:
            media = (
                await self._session.scalars(
                    select(Artifact).where(
                        Artifact.id.in_([ref.artifact_id for ref in references]),
                        Artifact.project_id == project.id,
                    )
                )
            ).all()
            durations = {
                artifact.id: float(artifact.duration_seconds)
                if artifact.duration_seconds is not None
                else None
                for artifact in media
            }
            try:
                operation.reference_media_limits.validate_metadata(
                    [
                        (
                            PURPOSE_TO_ROLE.get(ref.purpose, ""),
                            durations.get(ref.artifact_id) if ref.artifact_id is not None else None,
                        )
                        for ref in references
                    ]
                )
            except ValueError as exc:
                raise WorkbenchExecutionError(str(exc)) from exc
        v3_manifest = to_v3_model_manifest(
            capability_manifest,
            transport_profile_id="workbench",
        )

        shot = await self._session.get(Shot, execution_input.shot_id)
        if shot is None or shot.project_id != project.id:
            raise WorkbenchExecutionError("shot not found")

        if first_last_video and [ref.purpose for ref in execution_input.references] not in (
            ["last_frame"], ["first_frame", "last_frame"],
        ):
            raise WorkbenchExecutionError(
                "首尾帧模式只接受顺序固定的一张正式首帧和一张尾帧。",
                details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"},
            )
        if execution_input.stage == "video" and (last_frame_video or first_last_video):
            last_frames = [ref for ref in references if ref.purpose == "last_frame"]
            if len(last_frames) != 1:
                raise WorkbenchExecutionError("last-frame mode requires one saved last frame")

        if execution_input.stage == "video" and not (
            text_video or reference_video or last_frame_video
        ):
            # Video execution requires the shot formal keyframe; the latest
            # image must never be used as a fallback (03 §38/§39).
            try:
                formal = await require_formal_keyframe(
                    self._session,
                    project_id=project.id,
                    shot_id=execution_input.shot_id,
                )
            except ValidationAppError as exc:
                details = (
                    exc.details if exc.details.get("reason") == "REVIEW_DECISION_REJECTED" else None
                )
                raise WorkbenchExecutionError(str(exc), details=details) from exc
            requested_frames = [ref for ref in references if ref.purpose == "first_frame"]
            if any(ref.artifact_id != formal.id for ref in requested_frames):
                raise WorkbenchExecutionError(
                    "submitted first frame differs from the Formal keyframe",
                    details={"code": "FORMAL_KEYFRAME_SNAPSHOT_MISMATCH"},
                )
            if not requested_frames:
                references.insert(
                    0,
                    ShotReferenceIntent(
                        purpose="first_frame",
                        artifact_id=formal.id,
                        mime_type=formal.mime_type,
                    ),
                )
            # The Formal keyframe was inserted after initial hydration. Its
            # immutable fingerprint must be bound before preview, freezing and
            # worker compilation; otherwise D2 silently lacks media identity.
            references = await self._hydrate_and_validate_references(
                project=project,
                shot_id=execution_input.shot_id,
                stage=execution_input.stage,
                references=references,
            )
            if first_last_video:
                # Saved bindings normally sort before an implicit Formal frame.
                # For this exact two-slot contract, wire order is role order.
                references.sort(key=lambda reference: reference.purpose != "first_frame")

        effective_mode_id = execution_input.mode_id
        operation_key: Literal["image.generate", "video.generate"] = (
            "video.generate" if execution_input.stage == "video" else "image.generate"
        )
        operation_manifest = capability_manifest.operations.get(operation_key)
        matched_input_contract = None
        input_contract_id = None
        if operation_manifest is not None and operation_manifest.input_contracts:
            try:
                selected_contract = select_workbench_contract(
                    operation=operation_manifest,
                    media_kind="video" if execution_input.stage == "video" else "image",
                    references=[
                        (PURPOSE_TO_ROLE.get(ref.purpose, ""), ref.mime_type) for ref in references
                    ],
                    ui_mode_id=ui_mode_id,
                )
            except ValueError as exc:
                raise WorkbenchExecutionError(
                    str(exc), details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"}
                ) from exc
            effective_mode_id = selected_contract.contract_id
            input_contract_id = selected_contract.contract_id
            matched_input_contract = operation_manifest.input_contracts.get(effective_mode_id)
            resolution = resolution.model_copy(update={"mode_id": effective_mode_id})

        spec = v3_manifest.capability_specs.get(capability)
        mode_spec: InputModeSpec | None = None
        if spec is not None:
            try:
                mode_spec = spec.mode_spec(effective_mode_id)
            except ValueError as exc:
                raise WorkbenchExecutionError(
                    "Model input contract is not declared",
                    details={"code": "MODEL_INPUT_MODE_UNSUPPORTED"},
                ) from exc

        compiled = compile_references(
            manifest=v3_manifest,
            capability=capability,
            references=references,
            mode_id=effective_mode_id,
            accept_approximations=execution_input.accept_approximations,
        )
        prompt = await self._compile_prompt_mentions(
            project=project, prompt=prompt, references=references, semantic_intent=semantic_intent
        )
        pending_suggestions = await self._pending_creative_suggestions(
            project=project,
            semantic_intent=semantic_intent,
        )

        gen_settings = _mapping(_mapping(shot.director_state).get("generation_settings"))
        stage_settings = _mapping(gen_settings.get(execution_input.stage))
        source_contract_hash = stage_settings.get("source_contract_hash")
        if source_contract_hash is not None and source_contract_hash != resolution.manifest_hash:
            raise WorkbenchExecutionError(
                "Saved Shot options belong to a different model contract; "
                "review and save them again",
                details={"code": "MODEL_OPTIONS_CONTRACT_CHANGED"},
            )

        # Collect all declared options from contract / mode_spec / option_schema
        declared_all_options: dict[str, ParameterSpec] = {}
        if spec is not None:
            declared_all_options.update(spec.common_options)
            declared_all_options.update(spec.native_options)
            if mode_spec is not None:
                declared_all_options.update(mode_spec.common_options)
                declared_all_options.update(mode_spec.native_options)
        if matched_input_contract is not None:
            declared_all_options.update(matched_input_contract.common_options)
            declared_all_options.update(matched_input_contract.native_options)
        if operation_manifest is not None and operation_manifest.output_options:
            declared_all_options.update(operation_manifest.output_options)

        raw_option_schema = entry.capability_manifest_json.get("option_schema") or {}
        raw_options = (
            raw_option_schema.get("options") if isinstance(raw_option_schema, dict) else {}
        )
        if isinstance(raw_options, dict):
            for opt_k, opt_v in raw_options.items():
                if opt_k not in declared_all_options and isinstance(opt_v, dict):
                    opt_type = opt_v.get("type") or "string"
                    if opt_type in {"string", "integer", "number", "boolean", "array", "object"}:
                        declared_all_options[opt_k] = ParameterSpec.model_validate(
                            {
                                "type": opt_type,
                                "enum": opt_v.get("values"),
                                "default": opt_v.get("default"),
                                "minimum": opt_v.get("minimum"),
                                "maximum": opt_v.get("maximum"),
                            }
                        )

        user_common_options = _mapping(stage_settings.get("common_options"))
        user_native_options = _mapping(stage_settings.get("native_options"))
        if approved_output_options is not None:
            user_common_options = dict(approved_output_options)
            user_native_options = {}
            # These legacy models advertise a fixed output outside the options map.
            if ("aspect_ratio" not in declared_all_options
                    and user_common_options.get("aspect_ratio") == project.aspect_ratio):
                user_common_options.pop("aspect_ratio")
            duration_declared = {"duration_seconds", "duration"} & declared_all_options.keys()
            if not duration_declared and (
                "duration_seconds" in user_common_options
                and user_common_options["duration_seconds"]
                == workbench_fixed_duration(capability_manifest)
            ):
                user_common_options.pop("duration_seconds")

        try:
            merged_options = resolve_generation_options(
                declared=declared_all_options,
                profile_options=resolution.native_options,
                profile_source=resolution.source,
                common_options=user_common_options,
                native_options=user_native_options,
                allowed_options=implemented_workbench_options(capability_manifest),
            )
        except ValidationAppError as exc:
            raise WorkbenchExecutionError(str(exc), details=exc.details) from exc
        effective_options = merged_options.values
        option_sources = merged_options.sources

        selected_ratio = str(effective_options.get("aspect_ratio") or project.aspect_ratio)
        effective_options["aspect_ratio"] = selected_ratio
        option_sources.setdefault("aspect_ratio", "project")
        # Validate the same explicit ratio that preview and the Worker compile.
        # Reject a fixed or enumerated output mismatch in the read-only preview,
        # before a queued run can turn a predictable contract error into a failure.
        if mode_spec is not None:
            ratio_spec = mode_spec.common_options.get("aspect_ratio")
            if ratio_spec is not None and ratio_spec.enum != ["adaptive"]:
                try:
                    validate_parameter("aspect_ratio", selected_ratio, ratio_spec)
                except ProviderError as exc:
                    raise WorkbenchExecutionError(
                        f"Selected model cannot output project aspect ratio {selected_ratio}",
                        details={
                            "code": "MODEL_OUTPUT_ASPECT_RATIO_UNSUPPORTED",
                            "aspect_ratio": selected_ratio,
                            "supported": ratio_spec.enum,
                        },
                    ) from exc

        plan_duration: float | None = None
        if execution_input.stage == "video":
            # Shot.duration_seconds owns editing; the saved stage-specific setting
            # is the explicit generation request, not a timeline fallback.
            requested_duration = (
                stage_settings.get("request_duration_seconds")
                if approved_output_options is None else None
            )
            duration_options = [
                value
                for value in (
                    user_common_options.get("duration_seconds"),
                    user_common_options.get("duration"),
                    user_native_options.get("duration_seconds"),
                    user_native_options.get("duration"),
                )
                if value is not None
            ]
            duration_spec = declared_all_options.get(
                "duration_seconds"
            ) or declared_all_options.get("duration")
            if requested_duration is None:
                requested_duration = effective_options.get(
                    "duration_seconds", effective_options.get("duration")
                )
            elif not duration_options:
                option_sources["duration_seconds"] = "shot_duration"
            if requested_duration is not None:
                if duration_spec is None:
                    raise WorkbenchExecutionError(
                        "Selected model does not declare a video duration option",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    )
                try:
                    req_d = float(str(requested_duration))
                    option_durations = [float(str(value)) for value in duration_options]
                except (TypeError, ValueError, OverflowError) as exc:
                    raise WorkbenchExecutionError(
                        "Requested video duration is invalid",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    ) from exc
                if (
                    isinstance(requested_duration, bool)
                    or not math.isfinite(req_d)
                    or req_d <= 0
                    or not req_d.is_integer()
                    or any(value != req_d for value in option_durations)
                ):
                    raise WorkbenchExecutionError(
                        "Requested video duration must be a supported whole number of seconds",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    )
                plan_duration = req_d
            elif duration_spec is not None and (
                duration_spec.default is not None
                or duration_spec.enum is not None
                and len(duration_spec.enum) == 1
            ):
                try:
                    default_duration = (
                        duration_spec.default
                        if duration_spec.default is not None
                        else (duration_spec.enum or [None])[0]
                    )
                    plan_duration = float(str(default_duration))
                except (ValueError, TypeError, OverflowError) as exc:
                    raise WorkbenchExecutionError(
                        "Model contract has an invalid default video duration",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    ) from exc
                if (
                    not math.isfinite(plan_duration)
                    or plan_duration <= 0
                    or not plan_duration.is_integer()
                ):
                    raise WorkbenchExecutionError(
                        "Model contract has an unsupported default video duration",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    )
                option_sources["duration_seconds"] = "contract_default"
            elif (fixed_duration := workbench_fixed_duration(capability_manifest)) is not None:
                # Compiler-owned explicit default; there is no generic fallback.
                plan_duration = float(fixed_duration)
                option_sources["duration_seconds"] = "compiler_fixed_default"
            else:
                raise WorkbenchExecutionError(
                    "Selected model has no explicit video duration default",
                    details={"code": "MODEL_DURATION_REQUIRED"},
                )
            # Both integer and numeric contracts accept whole seconds; validating a
            # float (4.0) against an integer contract wrongly rejects a valid 4s.
            # Check implicit defaults too: never freeze an unsupported 5s fallback.
            if duration_spec is not None:
                try:
                    validate_parameter("duration_seconds", int(plan_duration), duration_spec)
                except ProviderError as exc:
                    raise WorkbenchExecutionError(
                        "Video duration is outside the selected model contract",
                        details={"code": "MODEL_DURATION_UNSUPPORTED"},
                    ) from exc
            effective_options["duration_seconds"] = int(plan_duration)
            if stage_settings.get("request_duration_seconds") is not None:
                option_sources["duration_seconds"] = "shot_duration"
                merged_options.requested["shot_duration"] = {
                    "duration_seconds": cast(JsonValue, stage_settings["request_duration_seconds"])
                }

        supports_prompt_override = False
        if (
            "prompt_override" in declared_all_options
            or (mode_spec is not None and "prompt_override" in mode_spec.input_slots)
            or (
                matched_input_contract is not None
                and "prompt_override" in matched_input_contract.input_slots
            )
            or (spec is not None and "prompt_override" in spec.input_slots)
        ):
            supports_prompt_override = True
        else:
            raw_op = (entry.capability_manifest_json.get("operations") or {}).get(
                operation_key
            ) or {}
            raw_prompt_spec = raw_op.get("prompt_spec") or {}
            if isinstance(raw_prompt_spec, dict) and (
                raw_prompt_spec.get("allow_override") is True
                or raw_prompt_spec.get("prompt_override") is True
            ):
                supports_prompt_override = True

        prompt_override = stage_settings.get("prompt_override")
        if prompt_override is not None:
            if not supports_prompt_override:
                raise WorkbenchExecutionError(
                    "Model contract does not declare an editable prompt override slot",
                    details={"code": "PROMPT_OVERRIDE_SLOT_UNDECLARED"},
                )
            override_str = str(prompt_override).strip()
            if not override_str:
                raise WorkbenchExecutionError(
                    "Prompt override cannot be blank",
                    details={"code": "PROMPT_CONTRACT_UNSUPPORTED", "reason": "blank"},
                )
            if len(override_str) > 4000:
                raise WorkbenchExecutionError(
                    "Prompt override exceeds contract length limit of 4000 "
                    f"(got {len(override_str)})",
                    details={
                        "code": "PROMPT_CONTRACT_UNSUPPORTED",
                        "max_length": 4000,
                        "actual_length": len(override_str),
                    },
                )
            # Validate against prompt_spec in operation manifest if declared
            op_manifest = capability_manifest.operations.get(operation_key)
            if op_manifest is not None:
                raw_op = (entry.capability_manifest_json.get("operations") or {}).get(
                    operation_key
                ) or {}
                raw_prompt_spec = raw_op.get("prompt_spec")
                if isinstance(raw_prompt_spec, dict):
                    max_len_info = raw_prompt_spec.get("max_length")
                    if isinstance(max_len_info, dict) and max_len_info.get("kind") == "bounded":
                        bound = max_len_info.get("value")
                        if isinstance(bound, (int, float)) and len(override_str) > bound:
                            raise WorkbenchExecutionError(
                                f"Prompt override length {len(override_str)} exceeds "
                                f"model contract limit of {bound}",
                                details={
                                    "code": "PROMPT_CONTRACT_UNSUPPORTED",
                                    "max_length": bound,
                                    "actual_length": len(override_str),
                                },
                            )
                    min_len_info = raw_prompt_spec.get("min_length")
                    if isinstance(min_len_info, dict) and min_len_info.get("kind") == "bounded":
                        bound = min_len_info.get("value")
                        if isinstance(bound, (int, float)) and len(override_str) < bound:
                            raise WorkbenchExecutionError(
                                f"Prompt override length {len(override_str)} is below "
                                f"model contract minimum of {bound}",
                                details={
                                    "code": "PROMPT_CONTRACT_UNSUPPORTED",
                                    "min_length": bound,
                                    "actual_length": len(override_str),
                                },
                            )
            # Recompile the override's character tokens and references.
            prompt = await self._compile_prompt_mentions(
                project=project,
                prompt=override_str,
                references=references,
                semantic_intent=semantic_intent,
            )
            prompt_override = override_str

        egress = await media_egress_preview(
            self._session,
            project=project,
            binding_id=resolution.provider_model_binding_id,
            purpose="image_generation"
            if execution_input.stage == "image_keyframe"
            else "video_generation",
            artifact_ids=[
                r.artifact_id
                for r in compiled.planned_references
                if r.artifact_id is not None and r.delivery != "unsupported"
            ],
            legacy_current=legacy_current,
        )
        plan = WorkbenchExecutionPlan(
            egress=egress,
            project_id=project.id,
            shot_id=execution_input.shot_id,
            experiment_branch_id=execution_input.experiment_branch_id,
            stage=execution_input.stage,
            prompt=prompt,
            semantic_intent=semantic_intent,
            mode_id=effective_mode_id,
            ui_mode_id=ui_mode_id,
            input_contract_id=input_contract_id,
            resolved_model=resolution,
            capability=capability,
            planned_references=compiled.planned_references,
            capability_gaps=compiled.capability_gaps,
            pending_suggestions=pending_suggestions,
            semantic_request_preview={
                "intent": semantic_intent,
                "references": len(compiled.planned_references),
            },
            connection_revision_id=connection_revision_id,
            credential_revision_id=credential_revision_id,
            accepted_approximations=compiled.accepted_approximations,
            expected_shot_version=execution_input.expected_shot_version,
            duration_seconds=plan_duration,
            prompt_override=prompt_override,
            effective_options=effective_options,
            option_sources=option_sources,
            requested_options=merged_options.requested,
            supports_prompt_override=supports_prompt_override,
        ).freeze()

        # Fail closed on any remaining capability gap (fatal gaps always remain;
        # warning gaps disappear only when the caller accepted approximations).
        blocking_gaps = [
            gap
            for gap in plan.capability_gaps
            if gap.severity == "fatal" or not allow_unaccepted_approximations
        ]
        if blocking_gaps:
            reasons = "; ".join(gap.reason for gap in blocking_gaps)
            raise WorkbenchExecutionError(f"workbench plan has capability gaps: {reasons}")
        if execution_input.stage == "video":
            try:
                validate_mode_roles(
                    media_kind="video",
                    ui_mode_id=ui_mode_id,
                    roles=[ref.role or "" for ref in plan.planned_references],
                )
            except ValueError as exc:
                raise WorkbenchExecutionError(
                    str(exc), details={"code": "MODEL_INPUT_COMBINATION_UNSUPPORTED"}
                ) from exc
        return plan

    async def preview_compiler_contract(
        self,
        *,
        project: Project,
        plan: WorkbenchExecutionPlan,
    ) -> CompilePreview | None:
        """Read-only adapter compilation, deliberately NOT the final wire request.

        All modes reuse the real Compiler; reference transports are normalized
        by immutable artifact ID, content hash and ordinal. Media bytes are
        reverified in the Worker immediately before the paid request.
        Do not create a NodeRun, ProviderOperation or ProviderRuntime here.
        """
        if plan.capability_gaps or any(
            ref.delivery == "unsupported" for ref in plan.planned_references
        ):
            return None
        identity = plan.resolved_model
        if (
            identity.catalog_entry_id is None
            or identity.provider_model_binding_id is None
            or not identity.invoke_model_value
        ):
            return None
        if plan.stage not in {"video", "image_keyframe"}:
            return None
        entry = await self._session.get(ModelCatalogEntry, identity.catalog_entry_id)
        if entry is None or entry.contract_manifest_hash != identity.manifest_hash:
            return None
        manifest = ModelCapabilityManifest.model_validate(entry.capability_manifest_json)
        references = [
            PreviewReference(
                role=cast(Any, ref.role),
                artifact_id=ref.artifact_id,
                fingerprint=ref.fingerprint,
                mime_type=ref.mime_type,
            )
            for ref in plan.planned_references
            if ref.artifact_id is not None and ref.role is not None and ref.fingerprint is not None
        ]
        if len(references) != len(plan.planned_references):
            return None
        intent = generation_intent_from_plan(plan, fallback_aspect_ratio=project.aspect_ratio)
        return await preview_compile(
            manifest=manifest,
            invoke_model_value=identity.invoke_model_value,
            intent=intent,
            references=references,
            expected_mode_id=plan.input_contract_id,
            include_redacted_wire=True,
            require_configured_reference_delivery=True,
        )

    async def lock_command_scope(self, *, project_id: UUID) -> None:
        # Command keys are unique per project, including accidental reuse on
        # different Shots. Serialize the short DB-only queueing transaction.
        project = await self._session.scalar(
            select(Project)
            .where(Project.id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if project is None or project.deleted_at is not None:
            raise NotFoundError("project not found")

    async def find_command_receipt(
        self,
        *,
        project_id: UUID,
        shot_id: UUID,
        stage: PlanStage,
        command_key: str | None,
        plan_fingerprint: str | None = None,
        expected_request_hash: str | None = None,
    ) -> NodeRun | None:
        """Read a committed frozen receipt; never resolve or submit a model."""
        if command_key is not None and not command_key.strip():
            raise ValidationAppError("Idempotency-Key must not be blank")
        if command_key is None and not plan_fingerprint:
            return None
        key = _workbench_idempotency_key(
            stage=stage,
            override=command_key,
            plan_fingerprint=plan_fingerprint or "",
        )
        run = await self._session.scalar(
            select(NodeRun).where(
                NodeRun.project_id == project_id,
                NodeRun.idempotency_key == key,
            )
        )
        if run is None:
            return None
        snapshot = run.input_snapshot or {}
        graph_shot = await self._session.scalar(
            select(ProductionGraph.scope_entity_id)
            .join(GraphVersion, GraphVersion.graph_id == ProductionGraph.id)
            .where(
                GraphVersion.id == run.graph_version_id,
                ProductionGraph.project_id == project_id,
                ProductionGraph.scope_type == "shot",
            )
        )
        if (
            graph_shot != shot_id
            or snapshot.get("shot_id") != str(shot_id)
            or snapshot.get("stage") != stage
        ):
            raise ConflictError(
                "Execution command key belongs to a different Shot or stage",
                details={"code": "EXECUTION_COMMAND_SCOPE_CONFLICT"},
            )
        if expected_request_hash is not None and (
            snapshot.get("workbench_request_hash") != expected_request_hash
            or (
                plan_fingerprint is not None
                and snapshot.get("plan_fingerprint") != plan_fingerprint
            )
        ):
            raise ConflictError(
                "Execution command key was already used with a different request",
                details={"code": "EXECUTION_COMMAND_REUSED", "node_run_id": str(run.id)},
            )
        return run

    async def create_and_dispatch(
        self,
        *,
        project: Project,
        execution_input: WorkbenchExecutionInput,
        idempotency_key_override: str | None = None,
        prepared_plan: WorkbenchExecutionPlan | None = None,
        request_hash: str | None = None,
        confirmed_compiler_wire_fingerprint: str | None = None,
        planned_execution: PlannedExecution | None = None,
    ) -> NodeRun:
        """Resolve the shot graph, create a queued NodeRun and persist the
        frozen plan snapshot for the worker.

        The NodeRun ``status="queued"`` is the dispatch: the worker claims and
        executes it. No direct Provider HTTP, no legacy budget / agent gate.
        """
        if planned_execution is not None and (
            planned_execution.project_id != project.id
            or planned_execution.workspace_id != project.workspace_id
            or planned_execution.actor_id != self._user_id
            or idempotency_key_override is None
        ):
            raise WorkbenchExecutionError("production execution does not match its approved scope")
        planned_snapshot = planned_execution.model_dump(mode="json") if planned_execution else None
        identity = request_hash or workbench_request_hash(execution_input.model_dump(mode="json"))
        await self.lock_command_scope(project_id=project.id)
        existing = await self.find_command_receipt(
            project_id=project.id,
            shot_id=execution_input.shot_id,
            stage=execution_input.stage,
            command_key=idempotency_key_override,
            plan_fingerprint=prepared_plan.plan_fingerprint if prepared_plan else None,
            expected_request_hash=identity,
        )
        if existing is not None:
            if existing.input_snapshot.get("planned_execution") != planned_snapshot:
                raise WorkbenchExecutionError("execution receipt belongs to a different plan")
            return existing
        plan = prepared_plan or await self.build_plan(
            project=project,
            execution_input=execution_input,
            legacy_current=planned_execution is None,
        )
        existing = await self.find_command_receipt(
            project_id=project.id,
            shot_id=execution_input.shot_id,
            stage=execution_input.stage,
            command_key=idempotency_key_override,
            plan_fingerprint=plan.plan_fingerprint,
            expected_request_hash=identity,
        )
        if existing is not None:
            if existing.input_snapshot.get("planned_execution") != planned_snapshot:
                raise WorkbenchExecutionError("execution receipt belongs to a different plan")
            return existing
        if (
            plan.plan_fingerprint is None
            or plan.project_id != project.id
            or plan.shot_id != execution_input.shot_id
            or plan.stage != execution_input.stage
        ):
            raise WorkbenchExecutionError(
                "prepared workbench plan does not match the execution input",
                details={"code": "EXECUTION_PLAN_INVALID"},
            )
        _capability, _purpose, node_key = _STAGE_CONTRACT[execution_input.stage]

        graphs = GraphService(self._session)
        # One graph per shot scope (P4-06): reuse the existing shot graph when
        # present, otherwise create it.
        graph = await self._session.scalar(
            select(ProductionGraph).where(
                ProductionGraph.project_id == project.id,
                ProductionGraph.scope_type == "shot",
                ProductionGraph.scope_entity_id == execution_input.shot_id,
            )
        )
        if graph is None:
            # The canonical shot pipeline is the graph, not a two-node subset.
            # Selecting a Formal keyframe or video requires a stored human
            # decision, and a decision requires the review run that produced its
            # evidence, so the graph has to describe the review nodes from the
            # start: `materialize_definition` refuses a relational node the frozen
            # definition does not name, and a graph without them could never admit
            # a candidate.
            definition = shot_pipeline_definition(
                shot_id=str(execution_input.shot_id),
                shot={"prompt": execution_input.prompt},
                workbench_plan=plan.model_dump(mode="json"),
            )
            graph = await graphs.create_graph(
                project_id=project.id,
                scope_type="shot",
                scope_entity_id=execution_input.shot_id,
                template_key=SHOT_PIPELINE_TEMPLATE_KEY,
                created_by=self._user_id,
                definition=definition,
            )
        assert graph.current_version_id is not None
        materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
        version = materialized.version
        if version.status == GraphStatus.DRAFT.value:
            version = await graphs.publish(
                version_id=version.id,
                published_by=self._user_id,
            )
        node = materialized.nodes[node_key]
        await self._session.execute(
            select(GraphNode.id).where(GraphNode.id == node.id).with_for_update()
        )
        previous_run = await self._session.scalar(
            select(NodeRun)
            .where(NodeRun.graph_node_id == node.id)
            .order_by(NodeRun.attempt_no.desc())
            .limit(1)
        )
        attempt_no = (previous_run.attempt_no if previous_run is not None else 0) + 1
        await _ensure_pure_chain_upstreams(
            self._session,
            project_id=project.id,
            graph_version_id=version.id,
            target_node_id=node.id,
            shot_id=execution_input.shot_id,
            prompt=plan.prompt,
            stage=plan.stage,
            created_by=self._user_id,
        )
        provider_connection_id = plan.resolved_model.provider_connection_id
        if provider_connection_id is None:
            raise WorkbenchExecutionError("frozen execution model has no provider connection")
        provider_connection = await self._session.get(ProviderConnection, provider_connection_id)
        if provider_connection is None or provider_connection.workspace_id != project.workspace_id:
            raise WorkbenchExecutionError("frozen provider connection is unavailable")

        snapshot: dict[str, object] = {
            "workbench_plan": plan.model_dump(mode="json"),
            "egress": plan.egress.model_dump(mode="json") if plan.egress else None,
            "workbench_request_hash": identity,
            # Keep the compiled selection visible at the NodeRun boundary as
            # well as inside the typed plan.  The Worker consumes this frozen
            # list; it must never re-resolve mutable Asset/Binding state.
            "references": [
                reference.model_dump(mode="json") for reference in plan.planned_references
            ],
            "plan_fingerprint": plan.plan_fingerprint,
            "confirmed_compiler_wire_fingerprint": confirmed_compiler_wire_fingerprint,
            "stage": plan.stage,
            "mode_id": plan.mode_id,
            "prompt": plan.prompt,
            "project_id": str(project.id),
            "shot_id": str(execution_input.shot_id),
            "node_key": node_key,
            "source_commit": get_settings().source_commit,
            # Professional Workbench media NodeRuns always enter the unified
            # Provider path. These keys make the frozen resolution explicit at
            # the worker boundary.
            "professional_unified": True,
            "execution_path": "unified-v1",
            "model_binding_id": str(plan.resolved_model.provider_model_binding_id),
            "capability_manifest_hash": plan.resolved_model.manifest_hash,
            "connection_revision_id": str(plan.connection_revision_id),
            "credential_revision_id": str(plan.credential_revision_id)
            if plan.credential_revision_id
            else None,
            "execution_model_resolution": plan.resolved_model.model_dump(mode="json"),
            "selection_plan": {
                "purpose": "keyframe" if plan.stage == "image_keyframe" else "video",
                "mode": plan.mode_id,
                "mode_id": plan.mode_id,
                "model_binding_id": str(plan.resolved_model.provider_model_binding_id),
                "provider_type": provider_connection.provider_type,
                "protocol_profile": provider_connection.protocol_profile,
                "catalog_entry_id": str(plan.resolved_model.catalog_entry_id),
                "model_id": plan.resolved_model.resolved_model_id.rsplit("/", 1)[-1]
                if plan.resolved_model.resolved_model_id
                else None,
                "invoke_model_value": plan.resolved_model.invoke_model_value,
                "connection_id": str(plan.resolved_model.provider_connection_id),
                "manifest_hash": plan.resolved_model.manifest_hash,
                "execution_model_resolution": plan.resolved_model.model_dump(mode="json"),
                "evidence": {"professional_unified": True},
            },
            "plan": {"prompt": plan.prompt},
        }
        if plan.stage == "video":
            if plan.duration_seconds is None:
                raise WorkbenchExecutionError(
                    "Execution plan has no frozen video duration",
                    details={"code": "MODEL_DURATION_REQUIRED"},
                )
            snapshot["duration_seconds"] = plan.duration_seconds
            snapshot["aspect_ratio"] = project.aspect_ratio
        if plan.effective_options:
            snapshot["options"] = plan.effective_options
            if "aspect_ratio" in plan.effective_options:
                snapshot["aspect_ratio"] = plan.effective_options["aspect_ratio"]
            if "duration_seconds" in plan.effective_options:
                snapshot["duration_seconds"] = plan.effective_options["duration_seconds"]
        if plan.prompt_override:
            snapshot["prompt_override"] = plan.prompt_override
        if planned_snapshot is not None:
            snapshot["planned_execution"] = planned_snapshot
        input_hash = _node_run_input_hash(snapshot)
        node_run = NodeRun(
            project_id=project.id,
            graph_version_id=version.id,
            graph_node_id=node.id,
            attempt_no=attempt_no,
            parent_run_id=previous_run.id if previous_run is not None else None,
            idempotency_key=_workbench_idempotency_key(
                stage=plan.stage,
                override=idempotency_key_override,
                plan_fingerprint=plan.plan_fingerprint or input_hash,
            ),
            input_hash=input_hash,
            status="queued",
            input_snapshot=snapshot,
            created_by=self._user_id,
        )
        self._session.add(node_run)
        await self._session.flush()
        # A decision can only approve evidence the pipeline actually produced, so
        # the review that admits this stage is queued with the run that will
        # produce the candidate.
        shot = await self._session.get(Shot, execution_input.shot_id)
        if shot is not None:
            await _queue_stage_review_run(
                self._session,
                run=node_run,
                stage=plan.stage,
                project=project,
                shot=shot,
                created_by=self._user_id,
            )
        return node_run

    async def get_recent_plan(
        self,
        *,
        project_id: UUID,
        shot_id: UUID,
        stage: PlanStage,
        limit: int = 20,
    ) -> list[WorkbenchExecutionPlan]:
        """Read back frozen plan snapshots (preview / trace support)."""
        rows = (
            (
                await self._session.execute(
                    select(NodeRun)
                    .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
                    .where(
                        NodeRun.project_id == project_id,
                        NodeRun.input_snapshot["shot_id"].as_string() == str(shot_id),
                        GraphNode.node_type == (
                            "keyframe" if stage == "image_keyframe" else "video"
                        ),
                        NodeRun.input_snapshot["workbench_plan"]["stage"].as_string() == stage,
                    )
                    .order_by(NodeRun.created_at.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        plans: list[WorkbenchExecutionPlan] = []
        for run in rows:
            raw = (run.input_snapshot or {}).get("workbench_plan")
            if not isinstance(raw, dict):
                continue
            try:
                plans.append(WorkbenchExecutionPlan.model_validate(raw))
            except Exception:  # noqa: BLE001 - tolerate malformed historical rows
                continue
        return plans
