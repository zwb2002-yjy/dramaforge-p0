"""Production API."""

from __future__ import annotations

import asyncio
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field, ValidationError
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, ProjectCreativeProfile, User
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.api.public_metadata import (
    public_film_plan_data,
    public_provider_request,
    public_provider_response,
    public_render_metadata,
    public_source_metadata,
)
from app.api.schemas.production import (
    ArchiveRequest,
    BusinessFlowPage,
    BusinessFlowRead,
    BusinessStepPage,
    BusinessStepRead,
    CapabilityCatalogBody,
    CapabilityCatalogItem,
    CompleteFilmModelChoiceRequest,
    CompleteFilmPlanRequest,
    CompleteFilmRetryRequest,
    CompleteFilmRetryTarget,
    ControlReceipt,
    ControlRequest,
    CreativeStateResponse,
    FlowCompletionRead,
    FlowScopeRead,
    FreezeCreativeBody,
    PlanRead,
    ProductionWorkflowOverviewResponse,
    PublicResultRef,
    RunPage,
    RunRead,
    ShotProductionWorkflowStateResponse,
    StepAttemptPage,
    StepAttemptRead,
)
from app.assets.models import AssetVersion, Episode, Scene, Shot
from app.assets.public_asset_models import ProjectPublicAssetLink
from app.assets.research_analysis_models import ResearchAnalysis
from app.assets.research_models import ResearchResultRevision
from app.assets.schemas import editable_shot_director_state
from app.assets.source_models import SourceExtraction
from app.contracts.director_shot_batch import SHOT_BATCH_SCHEMA, FrozenShotBatch, ShotBatchPreview
from app.contracts.production_commands import ExecutionReceipt
from app.delivery.models import Export
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.business_flows import BusinessFlowService
from app.director.complete_film_plan import (
    CompleteFilmPreview,
    CompleteFilmStepPreview,
)
from app.director.creative_capabilities.composer import (
    CreativeSkillComposer,
    ResolutionStatus,
)
from app.director.creative_capabilities.contracts import CreativeSkillSpec
from app.director.creative_capabilities.creative_compiler import (
    CreativeCapabilityCompiler,
)
from app.director.creative_capabilities.freeze import (
    freeze_scene_capabilities,
    freeze_shot_capabilities,
    serialize_compiled_creative_intent,
)
from app.director.creative_capabilities.packs_library import (
    GENRE_PROFILES,
    STYLE_PACKS,
)
from app.director.creative_capabilities.shot_language_library import (
    QUALITY_POLICIES,
    SHOT_LANGUAGE_PACKS,
)
from app.director.delivered_film import delivered_film_input
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.plan_retirement import is_retired_film_plan
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.workflows.workflow_read_models import (
    build_project_production_overview,
    build_shot_production_workflow,
)
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.application.batch_production import (
    BatchProductionDispatchBody,
    BatchProductionDispatchRead,
    BatchProductionPreviewRead,
    ProductionTodoQueueRead,
)
from app.production.application.batch_production import (
    dispatch_batch_production as dispatch_batch_production_service,
)
from app.production.application.batch_production import (
    preview_batch_production as preview_batch_production_service,
)
from app.production.application.batch_production import (
    read_production_todos as read_production_todos_service,
)
from app.production.application.run_facts import ProductionRunFacts
from app.production.asset_batch import (
    AssetBatchDispatchBody,
    AssetBatchDispatchRead,
    AssetBatchPreviewBody,
    AssetBatchPreviewRead,
    dispatch_asset_batch,
    preview_asset_batch,
)
from app.production.batch_plan import ProductionBatchPlanRead, ProductionBatchPlanService
from app.production.film_port import FilmProduction
from app.production.models import GraphVersion, ProductionGraph
from app.production.read_models import (
    ArtifactRead,
    CandidateBranchHistoryPage,
    NodeRunRead,
    ProductionArtifactPage,
    ProductionRunCancelRead,
    ProductionRunPage,
    ProductionRunStatusRead,
    ProductionSummaryRead,
    ProjectSnapshot,
    ProviderOperationRead,
    UpstreamDependencyRead,
)
from app.production.read_service import ProductionReadService
from app.production.readiness import (
    ProductionReadinessRead,
    read_production_readiness,
)
from app.production.run_control import ProductionRunControl
from app.production.workbench_execution import PlanStage
from app.shared.errors import NotFoundError, ValidationAppError
from app.shared.vision import (
    ArtifactVisionInput,
    FileVisionInput,
    PublicVisionInput,
    SourceMediaInput,
    VisionTransform,
)

router = APIRouter(tags=["production"], dependencies=[Depends(require_selected_workspace)])


@router.get(
    "/projects/{project_id}/artifacts/{artifact_id}/content",
)
async def get_artifact_content(
    project_id: UUID,
    artifact_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    request: Request,
    edit_asset_version_reference_id: UUID | None = None,
    edit_content_hash: str | None = None,
    edit_session_id: UUID | None = None,
    edit_clip_id: str | None = None,
    edit_audio: bool = False,
) -> Response:
    """Deliver authenticated Artifact bytes, including ranges for native media seek."""
    from app.storage.http_range import byte_range
    from app.storage.minio_store import get_object_store

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    from app.assets.from_artifact_service import MediaSource

    art: Artifact | MediaSource
    edit_preview = bool(
        edit_asset_version_reference_id or edit_content_hash or edit_session_id
        or edit_clip_id or edit_audio
    )
    if edit_preview:
        from app.assets.private_edit_media import read_private_edit_media
        from app.editing.timeline_schema import read_saved_edit_media

        if edit_content_hash is None:
            raise NotFoundError("edit media not found")
        try:
            if edit_session_id and edit_clip_id and edit_asset_version_reference_id is None:
                art = await read_saved_edit_media(
                    session, project_id=project_id, edit_session_id=edit_session_id,
                    clip_id=edit_clip_id, audio=edit_audio, artifact_id=artifact_id,
                    content_hash=edit_content_hash,
                )
            elif edit_asset_version_reference_id and not (edit_session_id or edit_clip_id):
                verified = await read_private_edit_media(
                    session, project_id=project_id, reference_id=edit_asset_version_reference_id,
                    media_kinds=("image", "video", "audio"), purpose="creation",
                )
                art = verified.artifact
            else:
                raise NotFoundError("edit media not found")
        except ValidationAppError as exc:
            raise NotFoundError("edit media not found") from exc
        if art.id != artifact_id or art.content_hash != edit_content_hash:
            raise NotFoundError("edit media not found")
    else:
        artifact = await session.get(Artifact, artifact_id)
        if (
            artifact is None
            or artifact.project_id != project_id
            or artifact.storage_state != "available"
            or artifact.deleted_at is not None
        ):
            raise NotFoundError("artifact not found")
        art = artifact
    store = get_object_store()
    media = art.mime_type or "application/octet-stream"
    etag = f'"{art.content_hash}"'
    headers = {
        "Accept-Ranges": "bytes", "ETag": etag,
        "Cache-Control": "private, no-store" if edit_preview else "private, max-age=0",
    }
    total = art.byte_size or 0
    object_key = art.object_key
    # Authorization/metadata are settled before any object IO or response stream.
    await session.commit()
    try:
        stored_total = await store.get_size(object_key=object_key)
    except KeyError as exc:
        raise NotFoundError("artifact bytes not in object store") from exc
    if (
        request.headers.get("range")
        and request.headers.get("if-range", etag) == etag
        and total != stored_total
    ):
        raise ValidationAppError(
            "artifact metadata does not match stored bytes",
            details={
                "code": "ARTIFACT_SIZE_MISMATCH",
                "artifact_id": str(artifact_id),
                "metadata_byte_size": total,
                "stored_byte_size": stored_total,
            },
        )
    range_header = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if range_header and (if_range is None or if_range == etag):
        # A HEAD/stat checks the total without fetching the full object. A
        # successful small slice alone cannot detect overstated/understated
        # database metadata and would produce a false Content-Range total.
        try:
            start, end = byte_range(range_header, total)
        except ValueError:
            return Response(
                status_code=416, headers={**headers, "Content-Range": f"bytes */{total}"}
            )
        if end - start + 1 > 64 * 1024:
            return StreamingResponse(
                store.iter_bytes(object_key=object_key, offset=start, length=end - start + 1),
                media_type=media,
                status_code=206,
                headers={
                    **headers,
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(end - start + 1),
                },
            )
        # Range requests read only the requested segment from the object
        # store; a media seek must not pull the whole object first
        # (backend-review 1.3).
        try:
            segment = await store.get_range(
                object_key=art.object_key, offset=start, length=end - start + 1
            )
        except KeyError as exc:
            raise NotFoundError("artifact bytes not in object store") from exc
        except IndexError as exc:
            raise ValidationAppError(
                "artifact metadata does not match stored bytes",
                details={
                    "code": "ARTIFACT_SIZE_MISMATCH",
                    "artifact_id": str(artifact_id),
                    "metadata_byte_size": total,
                    "segment_start": start,
                },
            ) from exc
        if len(segment) != end - start + 1:
            # The response length is computed from Artifact.byte_size; serving
            # a short segment would emit a 206 with a lying Content-Range.
            # Fail closed on the metadata inconsistency instead.
            raise ValidationAppError(
                "artifact metadata does not match stored bytes",
                details={
                    "code": "ARTIFACT_SIZE_MISMATCH",
                    "artifact_id": str(artifact_id),
                    "metadata_byte_size": total,
                    "segment_start": start,
                    "segment_length": len(segment),
                },
            )
        return Response(
            content=segment,
            media_type=media,
            status_code=206,
            headers={**headers, "Content-Range": f"bytes {start}-{end}/{total}"},
        )
    return StreamingResponse(
        store.iter_bytes(object_key=object_key, length=stored_total),
        media_type=media,
        headers={**headers, "Content-Length": str(stored_total)},
    )


def _vision_transform(
    frame_time_ms: Annotated[int | None, Query(ge=0)] = None,
    max_edge: Annotated[int, Query(ge=1, le=1024)] = 1024,
    crop: Annotated[list[float] | None, Query(min_length=4, max_length=4)] = None,
) -> VisionTransform:
    try:
        return VisionTransform.model_validate(
            {"frame_time_ms": frame_time_ms, "crop": crop, "max_edge": max_edge}
        )
    except ValueError as exc:
        raise ValidationAppError("取景范围无效") from exc


async def _preview_visual(
    project_id: UUID, user: CurrentUser, session: SessionDep, part: SourceMediaInput
) -> Response:
    from app.assets.vision_media import prepare_vision_frame, resolve_visual_source
    from app.storage.minio_store import get_object_store

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    source = await resolve_visual_source(session, project_id, part, preview=True)
    await session.commit()
    frame = await prepare_vision_frame(source, part, get_object_store())
    return Response(
        content=frame.png, media_type="image/png", headers={"Cache-Control": "private, no-store"}
    )


@router.get(
    "/projects/{project_id}/artifacts/{artifact_id}/vision-preview", response_class=Response
)
async def preview_director_frame(
    project_id: UUID,
    artifact_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    expected_content_hash: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    transform: Annotated[VisionTransform, Depends(_vision_transform)],
) -> Response:
    return await _preview_visual(
        project_id,
        user,
        session,
        ArtifactVisionInput(
            kind="artifact",
            artifact_id=artifact_id,
            expected_content_hash=expected_content_hash,
            transform=transform,
        ),
    )


@router.get(
    "/projects/{project_id}/public-asset-links/{link_id}/items/{item_id}/vision-preview",
    response_class=Response,
)
async def preview_public_frame(
    project_id: UUID,
    link_id: UUID,
    item_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    expected_content_hash: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    transform: Annotated[VisionTransform, Depends(_vision_transform)],
) -> Response:
    return await _preview_visual(
        project_id, user, session,
        PublicVisionInput(
            kind="public_asset", public_asset_link_id=link_id, publication_item_id=item_id,
            expected_content_hash=expected_content_hash, transform=transform,
        ),
    )


@router.get(
    "/projects/{project_id}/file-revisions/{file_revision_id}/fragments/{source_fragment_id}/vision-preview",
    response_class=Response,
)
async def preview_file_fragment(
    project_id: UUID,
    file_revision_id: UUID,
    source_fragment_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    expected_content_hash: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    transform: Annotated[VisionTransform, Depends(_vision_transform)],
) -> Response:
    return await _preview_visual(
        project_id,
        user,
        session,
        FileVisionInput(
            kind="file",
            file_revision_id=file_revision_id,
            source_fragment_id=source_fragment_id,
            expected_content_hash=expected_content_hash,
            transform=transform,
        ),
    )


@router.get("/projects/{project_id}/artifacts/{artifact_id}/video-frames/{role}")
async def get_artifact_video_frame(
    project_id: UUID,
    artifact_id: UUID,
    role: str,
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    """Return a deterministic start, middle, or end frame for human review."""
    from app.consistency.video_drift import extract_video_samples
    from app.storage.minio_store import get_object_store

    if role not in {"start", "mid", "end", "scene_change_1", "scene_change_2"}:
        raise ValidationAppError(
            "video frame role must be start, mid, end, scene_change_1, or scene_change_2",
            details={"code": "VIDEO_FRAME_ROLE_INVALID"},
        )
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    artifact = await session.get(Artifact, artifact_id)
    if (
        artifact is None
        or artifact.project_id != project_id
        or artifact.storage_state != "available"
        or artifact.deleted_at is not None
        or not artifact.mime_type.startswith("video/")
    ):
        raise NotFoundError("video Artifact not found")
    object_key = artifact.object_key
    await session.commit()
    try:
        with tempfile.TemporaryDirectory(prefix="dramaforge-review-frame-") as directory:
            path = Path(directory) / "source.mp4"
            with path.open("wb") as output:
                async for chunk in get_object_store().iter_bytes(object_key=object_key):
                    await asyncio.to_thread(output.write, chunk)
            samples = await asyncio.to_thread(extract_video_samples, path)
            sample = next(item for item in samples if item.role == role)
    except (KeyError, StopIteration, ValueError) as exc:
        raise ValidationAppError(
            "video frame evidence could not be decoded",
            details={"code": "VIDEO_FRAME_EVIDENCE_UNAVAILABLE"},
        ) from exc
    return Response(
        content=sample.image_bytes,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/projects/{project_id}/snapshot", response_model=ProjectSnapshot)
async def project_snapshot(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProjectSnapshot:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    runs = list(
        (
            await session.execute(
                select(NodeRun)
                .where(NodeRun.project_id == project_id)
                .order_by(NodeRun.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    arts = list(
        (
            await session.execute(
                select(Artifact)
                .where(Artifact.project_id == project_id)
                .order_by(Artifact.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    operations = (
        list(
            (
                await session.execute(
                    select(ProviderOperation)
                    .where(ProviderOperation.node_run_id.in_([run.id for run in runs]))
                    .order_by(ProviderOperation.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        if runs
        else []
    )
    from app.execution.runtime_invariants import evaluate_required_dependencies_many

    nodes = {
        node.id: node
        for node in (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.graph_version_id.in_({run.graph_version_id for run in runs})
                )
            )
        )
        .scalars()
        .all()
    }
    dependency_by_run: dict[UUID, list[UpstreamDependencyRead]] = {}
    decisions = await evaluate_required_dependencies_many(session, runs=runs)
    for run in runs:
        decision = decisions[run.id]
        dependency_by_run[run.id] = [
            UpstreamDependencyRead(
                node_key=dependency.node_key,
                run_id=dependency.run_id,
                status=dependency.status,
                result_artifact_id=dependency.result_artifact_id,
            )
            for dependency in decision.dependencies
        ]
    return ProjectSnapshot(
        project_id=project.id,
        name=project.name,
        node_runs=[
            _node_run_read(run, nodes[run.graph_node_id], dependency_by_run[run.id])
            for run in runs
        ],
        artifacts=[
            ArtifactRead(
                id=a.id,
                object_key=a.object_key,
                content_hash=a.content_hash,
                byte_size=a.byte_size,
                mime_type=a.mime_type,
                storage_state=a.storage_state,
                produced_by_run_id=a.produced_by_run_id,
                width=a.width,
                height=a.height,
                duration_seconds=(
                    str(a.duration_seconds) if a.duration_seconds is not None else None
                ),
            )
            for a in arts
        ],
        provider_operations=[_provider_operation_read(operation) for operation in operations],
    )


def _node_run_read(
    run: NodeRun, node: GraphNode, dependencies: list[UpstreamDependencyRead],
) -> NodeRunRead:
    inputs = public_render_metadata(run.input_snapshot)
    outputs = public_render_metadata(run.output_summary)
    return NodeRunRead(
        id=run.id,
        attempt_no=run.attempt_no,
        status=run.status,
        node_key=node.node_key,
        input_hash=run.input_hash,
        result_artifact_id=run.result_artifact_id,
        provider_cost=str(run.provider_cost),
        output_summary=outputs.values,
        input_snapshot=inputs.values,
        source_evidence_redacted=inputs.source_evidence_redacted
        or outputs.source_evidence_redacted,
        idempotency_key=str(run.idempotency_key or ""),
        started_at=run.started_at.isoformat() if run.started_at else None,
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        error_code=run.error_code,
        error_summary=(run.error_summary or "")[:500] or None,
        upstream_dependencies=dependencies,
    )


def _provider_operation_read(operation: ProviderOperation) -> ProviderOperationRead:
    request = public_provider_request(operation.request_summary)
    response = public_provider_response(operation.response_summary)
    return ProviderOperationRead(
        id=operation.id,
        node_run_id=operation.node_run_id,
        operation_kind=operation.operation_kind,
        actual_provider=operation.actual_provider,
        actual_model=operation.actual_model,
        provider_request_id=operation.provider_operation_id,
        protocol_profile=operation.protocol_profile,
        status=operation.status,
        request_fingerprint=operation.request_fingerprint,
        request_summary=request.values,
        response_summary=response.values,
        source_evidence_redacted=request.source_evidence_redacted
        or response.source_evidence_redacted,
        model_binding_id=operation.model_binding_id,
        catalog_entry_id=operation.catalog_entry_id,
        capability_manifest_hash=operation.capability_manifest_hash,
        connection_id=operation.connection_id,
        provider_connection_revision_id=operation.provider_connection_revision_id,
        credential_revision_id=operation.credential_revision_id,
        execution_path_version=operation.execution_path_version,
        provider_cost=str(operation.provider_cost) if operation.provider_cost is not None else None,
        currency=operation.currency,
        submitted_at=operation.submitted_at.isoformat() if operation.submitted_at else None,
        completed_at=operation.completed_at.isoformat() if operation.completed_at else None,
    )


@router.get("/projects/{project_id}/production-summary", response_model=ProductionSummaryRead)
async def production_summary(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProductionSummaryRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionReadService(session).summary(project_id=project_id)


@router.get(
    "/projects/{project_id}/production-readiness",
    response_model=ProductionReadinessRead,
)
async def production_readiness(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProductionReadinessRead:
    """Work-type readiness read model; no Graph, NodeRun or Provider call."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await read_production_readiness(session, project_id=project_id)


@router.get(
    "/projects/{project_id}/production-batches/preview",
    response_model=ProductionBatchPlanRead,
)
async def production_batch_preview(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    stage: Annotated[str, Query(max_length=40)] = "image_keyframe",
    shot_id: Annotated[list[UUID] | None, Query(max_length=200)] = None,
) -> ProductionBatchPlanRead:
    """Preview a project production batch; writes nothing and calls no Provider."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionBatchPlanService(session, user_id=user.id).preview(
        project=project,
        stage=cast(PlanStage, stage),
        shot_ids=shot_id or None,
    )


@router.get("/projects/{project_id}/node-runs/status", response_model=list[ProductionRunStatusRead])
async def production_run_statuses(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    run_id: Annotated[list[UUID], Query(min_length=1, max_length=100)],
) -> list[ProductionRunStatusRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionReadService(session).statuses(project_id=project_id, run_ids=run_id)


@router.get("/projects/{project_id}/production-history/runs", response_model=ProductionRunPage)
async def production_run_history(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> ProductionRunPage:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionReadService(session).runs(
        project_id=project_id,
        limit=limit,
        cursor=cursor,
    )


@router.get(
    "/projects/{project_id}/production-history/artifacts",
    response_model=ProductionArtifactPage,
)
async def production_artifact_history(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
    usable_audio: bool = False,
) -> ProductionArtifactPage:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionReadService(session).artifacts(
        project_id=project_id,
        limit=limit,
        cursor=cursor,
        usable_audio=usable_audio,
    )


@router.get(
    "/projects/{project_id}/production-history/candidate-branches",
    response_model=CandidateBranchHistoryPage,
)
async def production_candidate_branch_history(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    shot_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> CandidateBranchHistoryPage:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return await ProductionReadService(session).candidate_branches(
        project_id=project_id, shot_id=shot_id, limit=limit, cursor=cursor,
    )


@router.post(
    "/projects/{project_id}/node-runs/{run_id}/cancel",
    response_model=ProductionRunCancelRead,
)
async def cancel_production_run(
    project_id: UUID,
    run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> ProductionRunCancelRead:
    """Request cancellation of one project-owned run; the remote task is kept."""
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    run = await ProductionRunControl(session).request_cancel(project=project, run_id=run_id)
    await session.commit()
    return ProductionRunCancelRead(
        id=run.id,
        status=run.status,
        cancellation_requested_at=run.cancellation_requested_at,
    )


BatchDispatchBody = Annotated[
    BatchProductionDispatchBody | AssetBatchDispatchBody,
    Field(discriminator="stage"),
]


@router.post(
    "/projects/{project_id}/batch-production/preview",
    response_model=AssetBatchPreviewRead,
)
async def preview_asset_batch_route(
    project_id: UUID,
    body: AssetBatchPreviewBody,
    user: CurrentUser,
    session: SessionDep,
) -> AssetBatchPreviewRead:
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    return await preview_asset_batch(session, project=project, body=body)


@router.get(
    "/projects/{project_id}/batch-production/preview",
    response_model=BatchProductionPreviewRead,
)
async def preview_batch_production(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    stage: PlanStage,
    scene_id: UUID | None = None,
) -> BatchProductionPreviewRead:
    return await preview_batch_production_service(
        project_id=project_id,
        user=user,
        session=session,
        stage=stage,
        scene_id=scene_id,
    )


@router.get(
    "/projects/{project_id}/production-todos",
    response_model=ProductionTodoQueueRead,
)
async def read_production_todos(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProductionTodoQueueRead:
    return await read_production_todos_service(
        project_id=project_id,
        user=user,
        session=session,
    )


@router.post(
    "/projects/{project_id}/batch-production",
    response_model=BatchProductionDispatchRead,
)
async def dispatch_batch_production(
    project_id: UUID,
    body: BatchDispatchBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> BatchProductionDispatchRead | AssetBatchDispatchRead:
    if isinstance(body, AssetBatchDispatchBody):
        project = await ProjectService(session).get_project_for_owner(
            project_id=project_id, actor=user
        )
        return await dispatch_asset_batch(
            session, project=project, actor=user, body=body
        )
    return await dispatch_batch_production_service(
        project_id=project_id,
        body=body,
        user=user,
        session=session,
    )


def _public_film_step(step: CompleteFilmStepPreview) -> tuple[CompleteFilmStepPreview, bool]:
    if step.receipt is None:
        return step, False
    receipt = public_source_metadata(
        step.receipt, paths=(("technical_selection",), ("episodes", "*"), ("story",)),
    )
    return step.model_copy(update={"receipt": receipt.values}), receipt.source_evidence_redacted


def _public_film_preview(
    preview: CompleteFilmPreview | None,
) -> tuple[CompleteFilmPreview | None, bool]:
    if preview is None:
        return None, False
    story_step, redacted = _public_film_step(preview.story_step)
    episodes = []
    for episode in preview.episodes:
        redacted |= any(fact.source_revisions for fact in episode.source_facts)
        source_facts = [
            fact.model_copy(update={"source_revisions": {}}) for fact in episode.source_facts
        ]
        steps = []
        for step in episode.steps:
            copied, changed = _public_film_step(step)
            steps.append(copied)
            redacted |= changed
        changes = {}
        for field, prior in (
            ("prior_story", episode.changes.prior_story),
            ("prior_edit", episode.changes.prior_edit),
        ):
            if prior is not None:
                projected = public_source_metadata(prior)
                changes[field] = projected.values
                redacted |= projected.source_evidence_redacted
        episodes.append(episode.model_copy(update={
            "source_facts": source_facts, "steps": steps,
            "changes": episode.changes.model_copy(update=changes),
        }))
    return preview.model_copy(update={"episodes": episodes, "story_step": story_step}), redacted


async def _plan_read(
    plan: DirectorMasterRunPlan, session: SessionDep, service: MasterRunService,
) -> PlanRead:
    item = await session.get(DirectorProposalItem, plan.decision_ref)
    assert item is not None
    data = public_film_plan_data(plan.plan_data)
    batch = None
    if plan.schema_version == SHOT_BATCH_SCHEMA:
        frozen = FrozenShotBatch.model_validate(plan.plan_data["shot_batch"])
        batch = ShotBatchPreview.from_frozen(frozen)
        data.values.pop("shot_batch", None)
    preview, preview_redacted = _public_film_preview(await service.complete_film_preview(plan))
    original = delivered_film_input(plan.plan_data)
    return PlanRead.model_validate(
        {
            **{
                key: getattr(plan, key)
                for key in PlanRead.model_fields
                if key not in {
                    "proposal_id", "decision_status", "complete_film", "film_revision",
                    "plan_data", "source_evidence_redacted", "delivered_film_base", "shot_batch",
                }
            },
            "proposal_id": item.proposal_id,
            "decision_status": item.status,
            "plan_data": data.values,
            "complete_film": preview,
            "shot_batch": batch,
            "film_revision": plan.plan_data.get("film_revision"),
            "delivered_film_base": original.base if original is not None else None,
            "source_evidence_redacted": data.source_evidence_redacted or preview_redacted,
        }
    )


async def _master_run_service(
    project_id: UUID, user: CurrentUser, session: SessionDep
) -> MasterRunService:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return MasterRunService(
        session,
        actor=user,
        project=project,
        run_production=ProductionRunFacts(session),
        film_production=FilmProduction(session),
    )


MasterRunDep = Annotated[MasterRunService, Depends(_master_run_service)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


async def _run_read(service: MasterRunService, run: DirectorMasterRun) -> RunRead:
    plan = await service.current_plan(run)
    film = await service.complete_film_preview(plan) if plan else None
    actions = {
        "planning": ["pause", "cancel"],
        "waiting": ["pause", "cancel"],
        "running": ["pause", "cancel"],
        "paused": ["resume", "cancel"],
    }.get(run.status, [])
    if is_retired_film_plan(plan) and "resume" in actions:
        actions.remove("resume")
    if run.status in {"waiting", "running", "paused"} and film is not None:
        actions.append("replan")
    retryable_steps = []
    if film and run.desired_state == "run" and run.status in {"waiting", "running"}:
        steps = [film.story_step, *(item for episode in film.episodes for item in episode.steps)]
        retryable_steps = [
            CompleteFilmRetryTarget(instance_id=step.instance_id, step_key=step.key)
            for step in steps
            if step.retryable and step.instance_id is not None
        ]
        if retryable_steps:
            actions.append("retry")
    return RunRead.model_validate(
        {
            **{
                key: getattr(run, key)
                for key in (
                    "id",
                    "project_id",
                    "source_thread_id",
                    "origin_turn_id",
                    "goal",
                    "desired_state",
                    "revision",
                    "control_epoch",
                    "current_plan_id",
                    "deadline_at",
                    "finished_at",
                    "archived_at",
                )
            },
            **await service.summary(run, plan=plan, film_preview=film),
            "current_plan_revision": plan.revision if plan else None,
            "available_actions": actions,
            "last_verification": await service.last_verification(run),
            "retryable_steps": retryable_steps,
        }
    )


@router.get("/projects/{project_id}/director/master-runs", response_model=RunPage)
async def list_goals(
    service: MasterRunDep,
    status: str | None = None,
    include_archived: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
) -> RunPage:
    rows = await service.list_runs(
        status=status, include_archived=include_archived, limit=limit, offset=offset
    )
    more = len(rows) == limit and bool(
        await service.list_runs(
            status=status,
            include_archived=include_archived,
            limit=1,
            offset=offset + limit,
        )
    )
    return RunPage(
        items=[await _run_read(service, row) for row in rows],
        next_offset=offset + limit if more else None,
    )


@router.get("/projects/{project_id}/director/master-runs/{run_id}", response_model=RunRead)
async def read_goal(run_id: UUID, service: MasterRunDep) -> RunRead:
    return await _run_read(service, await service.get(run_id))


@router.get(
    "/projects/{project_id}/director/master-runs/{run_id}/plans", response_model=list[PlanRead]
)
async def list_plans(
    run_id: UUID, service: MasterRunDep, session: SessionDep, limit: Limit = 50, offset: Offset = 0
) -> list[PlanRead]:
    return [
        await _plan_read(p, session, service)
        for p in await service.list_plans(
            run_id,
            limit=limit,
            offset=offset,
        )
    ]


@router.get(
    "/projects/{project_id}/director/master-runs/{run_id}/plans/{plan_id}", response_model=PlanRead
)
async def read_plan(
    run_id: UUID, plan_id: UUID, service: MasterRunDep, session: SessionDep
) -> PlanRead:
    return await _plan_read(await service.get_plan(run_id, plan_id), session, service)


@router.post(
    "/projects/{project_id}/director/master-runs/{run_id}/plans/complete-film",
    response_model=PlanRead,
    status_code=201,
)
async def propose_complete_film_plan(
    run_id: UUID,
    body: CompleteFilmPlanRequest | CompleteFilmModelChoiceRequest,
    service: MasterRunDep,
    session: SessionDep,
    _: CsrfDep,
) -> PlanRead:
    if isinstance(body, CompleteFilmModelChoiceRequest):
        plan = await service.propose_model_choice(
            run_id=run_id, expected_run_revision=body.expected_run_revision,
            base=body.base, model_choice=body.model_choice,
        )
    else:
        plan = await service.propose_complete_film_for_run(
            run_id=run_id,
            expected_run_revision=body.expected_run_revision,
            film=body.film,
            base=body.base,
        )
    result = await _plan_read(plan, session, service)
    await session.commit()
    return result


@router.post(
    "/projects/{project_id}/director/master-runs/{run_id}/retry-step", response_model=RunRead
)
async def retry_complete_film_step(
    run_id: UUID,
    body: CompleteFilmRetryRequest,
    service: MasterRunDep,
    session: SessionDep,
    _: CsrfDep,
) -> RunRead:
    run = await service.retry_complete_film_step(
        run_id=run_id,
        expected_revision=body.expected_revision,
        instance_id=body.instance_id,
        step_key=body.step_key,
    )
    result = await _run_read(service, run)
    await session.commit()
    return result


async def _control(
    operation: Literal["pause", "resume", "cancel"],
    run_id: UUID,
    body: ControlRequest,
    service: MasterRunService,
    session: SessionDep,
) -> ControlReceipt:
    result = await service.control(
        run_id=run_id,
        operation=operation,
        expected_revision=body.expected_revision,
        reason=body.reason,
    )
    receipt = ControlReceipt.model_validate(result)
    await session.commit()
    return receipt


@router.post("/projects/{project_id}/director/master-runs/{run_id}/pause")
async def pause(
    run_id: UUID, body: ControlRequest, service: MasterRunDep, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("pause", run_id, body, service, session)


@router.post("/projects/{project_id}/director/master-runs/{run_id}/resume")
async def resume(
    run_id: UUID, body: ControlRequest, service: MasterRunDep, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("resume", run_id, body, service, session)


@router.post("/projects/{project_id}/director/master-runs/{run_id}/cancel")
async def cancel(
    run_id: UUID, body: ControlRequest, service: MasterRunDep, session: SessionDep, _: CsrfDep
) -> ControlReceipt:
    return await _control("cancel", run_id, body, service, session)


@router.patch("/projects/{project_id}/director/master-runs/{run_id}")
async def archive(
    run_id: UUID, body: ArchiveRequest, service: MasterRunDep, session: SessionDep, _: CsrfDep
) -> RunRead:
    run = await service.archive(
        run_id=run_id, expected_revision=body.expected_revision, archived=body.archived
    )
    result = await _run_read(service, run)
    await session.commit()
    return result


async def _page[T](
    session: AsyncSession, query: Select[tuple[T]], limit: int, offset: int
) -> tuple[list[T], int, int | None]:
    total = int(
        await session.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    )
    rows = list(await session.scalars(query.offset(offset).limit(limit)))
    return rows, total, offset + len(rows) if rows and offset + len(rows) < total else None


_RESULT_TYPES = {
    "proposal": (DirectorProposal.id, DirectorProposal.project_id, "导演提案"),
    "story_proposal": (DirectorProposal.id, DirectorProposal.project_id, "剧本提案"),
    "artifact": (Artifact.id, Artifact.project_id, "产物"),
    "asset_version": (AssetVersion.id, AssetVersion.project_id, "素材版本"),
    "public_asset_link": (
        ProjectPublicAssetLink.id, ProjectPublicAssetLink.project_id, "公共素材引用",
    ),
    "node_run": (NodeRun.id, NodeRun.project_id, "执行任务"),
    "execution_receipt": (NodeRun.id, NodeRun.project_id, "执行回执"),
    "research_revision": (ResearchResultRevision.id, ResearchResultRevision.project_id, "研究修订"),
    "research_analysis": (ResearchAnalysis.id, ResearchAnalysis.project_id, "研究分析"),
    "source_extraction": (SourceExtraction.id, SourceExtraction.project_id, "资料解析"),
    "export": (Export.id, Export.project_id, "导出"),
}


def _ref(raw: object) -> PublicResultRef | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str):
        return None
    kind = raw["kind"]
    if kind not in _RESULT_TYPES:
        return None
    try:
        identity = UUID(str(raw.get("id")))
    except ValueError:
        return None
    return PublicResultRef(
        kind=kind, id=identity, display_name=f"{_RESULT_TYPES[kind][2]} · {str(identity)[:8]}"
    )


async def _visible(
    session: AsyncSession, project_id: UUID, rows: Iterable[list[object]]
) -> set[tuple[str, UUID]]:
    ids: dict[str, set[UUID]] = defaultdict(set)
    for values in rows:
        for value in values:
            if ref := _ref(value):
                ids[ref.kind].add(ref.id)
    allowed: set[tuple[str, UUID]] = set()
    for kind, (identity, owner, _) in _RESULT_TYPES.items():
        if ids.get(kind):
            found = await session.scalars(
                select(identity).where(owner == project_id, identity.in_(ids[kind]))
            )
            allowed.update((kind, i) for i in found)
    return allowed


def _refs(values: list[object], allowed: set[tuple[str, UUID]]) -> list[PublicResultRef]:
    return [r for value in values if (r := _ref(value)) and (r.kind, r.id) in allowed]


async def _business_flow_service(
    project_id: UUID, user: User, session: SessionDep,
) -> BusinessFlowService:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    return BusinessFlowService(session, actor=user, project=project)


def _flow(instance: DirectorBusinessFlowInstance) -> BusinessFlowRead:
    return BusinessFlowRead(
        id=instance.id,
        master_run_id=instance.supervisor_run_id,
        plan_id=instance.plan_id,
        plan_revision=instance.plan_revision,
        definition_key=instance.definition_key,
        definition_version=instance.definition_version,
        revision=instance.revision,
        status=instance.status,
        scope=FlowScopeRead(type=instance.scope_type, entity_id=instance.scope_entity_id),
        wait_reason=instance.wait_reason,
        terminal_reason=instance.terminal_reason,
        created_at=instance.created_at,
        finished_at=instance.finished_at,
    )


def _step(step: DirectorBusinessFlowStep, allowed: set[tuple[str, UUID]]) -> BusinessStepRead:
    raw = dict(step.completion_spec or {})
    dependencies = [str(value) for value in (step.dependencies or [])]
    rule = raw.get("rule_id")
    return BusinessStepRead(
        id=step.id,
        instance_id=step.instance_id,
        step_key=step.step_key,
        revision=step.revision,
        status=step.status,
        required=step.required,
        dependencies=dependencies,
        wait_reason=step.wait_reason,
        completion=FlowCompletionRead(
            rule_id=rule if isinstance(rule, str) else None,
            satisfied=step.status == "succeeded",
            evidence_refs=_refs(step.result_refs or [], allowed),
        ),
        result_refs=_refs(step.result_refs or [], allowed),
    )


def _attempt(
    attempt: DirectorBusinessFlowStepAttempt,
    allowed: set[tuple[str, UUID]],
    runs: dict[UUID, tuple[UUID, UUID]],
) -> StepAttemptRead:
    receipt = None
    if attempt.node_run_id in runs and isinstance(attempt.receipt_ref, dict):
        try:
            parsed = ExecutionReceipt.model_validate(
                {k: attempt.receipt_ref[k] for k in ExecutionReceipt.model_fields}
            )
            if (
                parsed.node_run_id == attempt.node_run_id
                and (parsed.graph_id, parsed.graph_version_id) == runs[parsed.node_run_id]
                and re.fullmatch(r"[0-9a-f]{64}", parsed.plan_fingerprint)
                and parsed.status
                in {
                    "queued",
                    "running",
                    "completed",
                    "cached",
                    "failed",
                    "cancelled",
                    "cancel_requested",
                    "completed_after_cancel",
                }
            ):
                receipt = parsed
        except (KeyError, ValidationError):
            pass
    return StepAttemptRead(
        id=attempt.id,
        step_id=attempt.step_id,
        attempt_no=attempt.attempt_no,
        revision=attempt.revision,
        status=attempt.status,
        action_kind=attempt.action_kind,
        node_run_id=attempt.node_run_id if attempt.node_run_id in runs else None,
        receipt=receipt,
        result_refs=_refs(attempt.result_refs or [], allowed),
        unresolved_external=attempt.unresolved_external,
        error_code=(
            attempt.error_code
            if not attempt.error_code
            or re.fullmatch(r"(?:Tool[A-Za-z]{2,60}|[A-Z][A-Z0-9_]{1,79})", attempt.error_code)
            else "ACTION_FAILED"
        ),
    )


@router.get(
    "/projects/{project_id}/director/master-runs/{run_id}/business-flows",
    response_model=BusinessFlowPage,
)
async def list_business_flows(
    project_id: UUID,
    run_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: Limit = 50,
    offset: Offset = 0,
) -> BusinessFlowPage:
    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await MasterRunService(session, actor=user, project=project).get(run_id)
    f = DirectorBusinessFlowInstance
    rows, total, nxt = await _page(
        session,
        select(f)
        .where(f.project_id == project_id, f.supervisor_run_id == run_id)
        .order_by(f.created_at, f.id),
        limit,
        offset,
    )
    return BusinessFlowPage(items=[_flow(row) for row in rows], total=total, next_offset=nxt)


@router.get(
    "/projects/{project_id}/director/business-flows/{flow_id}",
    response_model=BusinessFlowRead,
)
async def read_business_flow(
    project_id: UUID,
    flow_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> BusinessFlowRead:
    service = await _business_flow_service(project_id, user, session)
    return _flow(await service.get(flow_id))


@router.get(
    "/projects/{project_id}/director/business-flows/{flow_id}/steps",
    response_model=BusinessStepPage,
)
async def list_business_flow_steps(
    project_id: UUID,
    flow_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: Limit = 50,
    offset: Offset = 0,
) -> BusinessStepPage:
    service = await _business_flow_service(project_id, user, session)
    await service.get(flow_id)
    step = DirectorBusinessFlowStep
    rows, total, nxt = await _page(
        session,
        select(step)
        .where(step.project_id == project_id, step.instance_id == flow_id)
        .order_by(step.step_key, step.id),
        limit,
        offset,
    )
    allowed = await _visible(session, project_id, (row.result_refs for row in rows))
    return BusinessStepPage(
        items=[_step(row, allowed) for row in rows], total=total, next_offset=nxt
    )


@router.get(
    "/projects/{project_id}/director/business-flows/{flow_id}/steps/{step_id}/attempts",
    response_model=StepAttemptPage,
)
async def list_business_flow_attempts(
    project_id: UUID,
    flow_id: UUID,
    step_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    limit: Limit = 50,
    offset: Offset = 0,
) -> StepAttemptPage:
    service = await _business_flow_service(project_id, user, session)
    await service.get(flow_id)
    if (
        await session.scalar(
            select(DirectorBusinessFlowStep.id).where(
                DirectorBusinessFlowStep.id == step_id,
                DirectorBusinessFlowStep.instance_id == flow_id,
                DirectorBusinessFlowStep.project_id == project_id,
            )
        )
        is None
    ):
        raise NotFoundError("business flow step not found")
    attempt = DirectorBusinessFlowStepAttempt
    rows, total, nxt = await _page(
        session,
        select(attempt)
        .where(
            attempt.project_id == project_id,
            attempt.instance_id == flow_id,
            attempt.step_id == step_id,
        )
        .order_by(attempt.attempt_no, attempt.id),
        limit,
        offset,
    )
    allowed = await _visible(session, project_id, (row.result_refs for row in rows))
    runs = {
        r[0]: (r[1], r[2])
        for r in await session.execute(
            select(NodeRun.id, GraphVersion.graph_id, GraphVersion.id)
            .join(GraphVersion, GraphVersion.id == NodeRun.graph_version_id)
            .join(ProductionGraph, ProductionGraph.id == GraphVersion.graph_id)
            .where(
                NodeRun.project_id == project_id,
                ProductionGraph.project_id == project_id,
                NodeRun.id.in_([row.node_run_id for row in rows if row.node_run_id]),
            )
        )
    }
    return StepAttemptPage(
        items=[_attempt(row, allowed, runs) for row in rows], total=total, next_offset=nxt
    )


async def _shot_with_episode(
    session: SessionDep, *, project_id: UUID, shot_id: UUID, actor_user: CurrentUser
) -> tuple[Shot, UUID]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=actor_user)
    row = (
        await session.execute(
            select(Shot, Episode)
            .join(Scene, Scene.id == Shot.scene_id)
            .join(Episode, Episode.id == Scene.episode_id)
            .where(Shot.id == shot_id, Shot.project_id == project_id)
        )
    ).first()
    if row is None:
        raise NotFoundError("shot not found")
    shot, episode = row
    return shot, episode.id


@router.get(
    "/projects/{project_id}/shots/{shot_id}/production-workflow",
    response_model=ShotProductionWorkflowStateResponse,
)
async def get_shot_production_workflow(
    project_id: UUID,
    shot_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ShotProductionWorkflowStateResponse:
    """Wire-visible workflow state for one shot (read-only aggregation).

    Resolves the workspace keyframe manifest so ``capability_assessment`` is a
    deterministic read (mirrors the domain planning freeze), letting the UI
    surface EXACT / APPROXIMATE / UNSUPPORTED honestly without a provider call.
    """
    from app.production.model_contract import resolve_project_keyframe_manifest
    from app.providers.manifest import ModelManifest

    shot, episode_id = await _shot_with_episode(
        session, project_id=project_id, shot_id=shot_id, actor_user=user
    )
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("project not found")
    assessment_manifest: ModelManifest | None = None
    try:
        manifest = await resolve_project_keyframe_manifest(
            session,
            project=project,
        )
        if isinstance(manifest, ModelManifest):
            assessment_manifest = manifest
    except (ValidationError, ValidationAppError):
        assessment_manifest = None
    state = build_shot_production_workflow(
        shot=shot,
        episode_id=episode_id,
        assessment_manifest=assessment_manifest,
    )
    return ShotProductionWorkflowStateResponse(production_workflow_state=state)


@router.get(
    "/projects/{project_id}/production-workflow/overview",
    response_model=ProductionWorkflowOverviewResponse,
)
async def get_project_production_overview(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> ProductionWorkflowOverviewResponse:
    """Episode → Scene → Shot workflow state + scene production statuses."""
    from app.production.model_contract import resolve_project_keyframe_manifest
    from app.providers.manifest import ModelManifest

    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    rows = (
        (
            await session.execute(
                select(Episode, Scene)
                .join(Scene, Scene.episode_id == Episode.id)
                .where(Episode.project_id == project_id)
                .order_by(Episode.episode_number, Scene.scene_number)
            )
        )
        .tuples()
        .all()
    )
    shots = (
        (
            await session.execute(
                select(Shot).where(Shot.project_id == project_id).order_by(Shot.shot_number)
            )
        )
        .scalars()
        .all()
    )
    shots_by_scene: dict[UUID, list[Shot]] = {}
    for shot in shots:
        shots_by_scene.setdefault(shot.scene_id, []).append(shot)
    # Resolve the workspace keyframe manifest once so each scene's shots carry an
    # honest EXACT / APPROXIMATE / UNSUPPORTED capability assessment (read-only).
    manifests_by_scene: dict[UUID, ModelManifest] = {}
    try:
        project = await session.get(Project, project_id)
        if project is not None:
            manifest = await resolve_project_keyframe_manifest(
                session,
                project=project,
            )
            if isinstance(manifest, ModelManifest):
                scene_ids = {scene.id for _, scene in rows}
                manifests_by_scene = {sid: manifest for sid in scene_ids}
    except (ValidationError, ValidationAppError):
        manifests_by_scene = {}
    overview = build_project_production_overview(
        project_id=project_id,
        scenes=list(rows),
        shots_by_scene=shots_by_scene,
        manifests_by_scene=manifests_by_scene,
    )
    return ProductionWorkflowOverviewResponse(overview=overview)


@router.get(
    "/projects/{project_id}/creative-capabilities/catalog",
    response_model=CapabilityCatalogBody,
)
async def creative_capability_catalog(
    project_id: UUID,
    _user: CurrentUser,
    session: SessionDep,
) -> CapabilityCatalogBody:
    """Resolvable genre/style/shot-language/quality/skill catalog (read-only)."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=_user)
    return _creative_catalog()


@router.get("/creative-capabilities/catalog", response_model=CapabilityCatalogBody)
async def creation_capability_catalog(_user: CurrentUser) -> CapabilityCatalogBody:
    """The same read-only choices before a project exists; requires a workspace/session."""
    return _creative_catalog()


def _creative_catalog() -> CapabilityCatalogBody:
    return CapabilityCatalogBody(
        genres=[
            CapabilityCatalogItem(
                key=item.genre_key,
                display_name=item.display_name,
                description=item.description,
                metadata={"version": item.genre_version},
            )
            for item in GENRE_PROFILES
        ],
        styles=[
            CapabilityCatalogItem(
                key=item.style_key,
                display_name=item.display_name,
                description=item.description,
                metadata={"version": item.style_version, "medium": item.medium},
            )
            for item in STYLE_PACKS
        ],
        shot_languages=[
            CapabilityCatalogItem(
                key=item.pack_key,
                display_name=item.display_name,
                description=item.description,
                metadata={"version": item.pack_version},
            )
            for item in SHOT_LANGUAGE_PACKS
        ],
        quality_policies=[
            CapabilityCatalogItem(
                key=item.policy_key,
                display_name=item.display_name,
                description=item.description,
                metadata={"version": item.version},
            )
            for item in QUALITY_POLICIES
        ],
        skills=[
            CapabilityCatalogItem(
                key=item.skill_key,
                display_name=item.display_name,
                description=item.description,
                metadata={
                    "version": item.skill_version,
                    "category": item.category.value,
                    "applicable_stages": [stage.value for stage in item.applicable_stages],
                },
            )
            for item in _skill_catalog()
        ],
        available_staged_strategies=[
            "two-pass-i2i-stabilize-v1",
            "lock-a-primary-then-i2i-b",
        ],
    )


def _frozen(state: dict[str, object] | None) -> dict[str, object]:
    """Extract the frozen ``creative_capabilities`` provenance if present."""
    value = (state or {}).get("creative_capabilities")
    return dict(value) if isinstance(value, dict) else {}


async def _scene_in_project(session: SessionDep, *, scene_id: UUID, project_id: UUID) -> Scene:
    scene = await session.get(Scene, scene_id)
    if scene is None:
        raise NotFoundError("scene not found", details={"code": "SCENE_NOT_FOUND"})
    episode = await session.get(Episode, scene.episode_id)
    if episode is None or episode.project_id != project_id:
        raise NotFoundError("scene not found", details={"code": "SCENE_NOT_FOUND"})
    return scene


@router.get("/projects/{project_id}/creative-capabilities/provenance")
async def creative_capability_provenance(
    project_id: UUID,
    _user: CurrentUser,
    session: SessionDep,
    scene_id: UUID | None = None,
    shot_id: UUID | None = None,
) -> CreativeStateResponse:
    """Read the frozen creative provenance from Scene/Shot state (read-only)."""
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=_user)
    if shot_id is not None:
        shot = await session.get(Shot, shot_id)
        if shot is None or shot.project_id != project_id:
            raise NotFoundError("shot not found", details={"code": "SHOT_NOT_FOUND"})
        if _frozen(shot.director_state):
            return CreativeStateResponse(
                creative_capabilities=_frozen(shot.director_state), target="shot"
            )
        scene_id = shot.scene_id
    if scene_id is not None:
        scene = await _scene_in_project(session, scene_id=scene_id, project_id=project_id)
        if _frozen(scene.design_state):
            return CreativeStateResponse(
                creative_capabilities=_frozen(scene.design_state), target="scene"
            )
        profile = await session.scalar(
            select(ProjectCreativeProfile).where(ProjectCreativeProfile.project_id == project_id)
        )
        return CreativeStateResponse(
            creative_capabilities=_frozen(profile.strategy_snapshot if profile else None),
            target="project",
        )
    # Fall back to the first scene of the project as the default target.
    default_scene = await session.scalar(
        select(Scene)
        .join(Episode, Episode.id == Scene.episode_id)
        .where(Episode.project_id == project_id)
        .order_by(Scene.scene_number)
        .limit(1)
    )
    if default_scene is None:
        return CreativeStateResponse(creative_capabilities={}, target="none")
    return CreativeStateResponse(
        creative_capabilities=_frozen(default_scene.design_state), target="scene"
    )


@router.post(
    "/projects/{project_id}/creative-capabilities/freeze",
    response_model=CreativeStateResponse,
)
async def freeze_creative_capabilities(
    project_id: UUID,
    body: FreezeCreativeBody,
    _user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> CreativeStateResponse:
    """Freeze a user-explicit capability selection (never auto-applied)."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=_user
    )

    genre = next((g for g in GENRE_PROFILES if g.genre_key == body.genre_key), None)
    style = next((s for s in STYLE_PACKS if s.style_key == body.style_key), None)
    shot_language = next(
        (p for p in SHOT_LANGUAGE_PACKS if p.pack_key == body.shot_language_key), None
    )
    quality = next((q for q in QUALITY_POLICIES if q.policy_key == body.quality_policy_key), None)
    for requested, resolved, kind in (
        (body.genre_key, genre, "genre"),
        (body.style_key, style, "style"),
        (body.shot_language_key, shot_language, "shot_language"),
        (body.quality_policy_key, quality, "quality_policy"),
    ):
        if requested is not None and resolved is None:
            raise ValidationAppError(
                f"unknown creative {kind}: {requested}",
                details={"code": "CREATIVE_CAPABILITY_UNAVAILABLE", "kind": kind},
            )
    skill_catalog = {spec.skill_key: spec for spec in _skill_catalog()}
    if len(body.skill_keys) != len(set(body.skill_keys)):
        raise ValidationAppError(
            "skill_keys must be unique",
            details={"code": "CREATIVE_SKILL_SELECTION_INVALID"},
        )
    missing_skills = [key for key in body.skill_keys if key not in skill_catalog]
    if missing_skills:
        raise ValidationAppError(
            f"unknown creative skill: {missing_skills[0]}",
            details={
                "code": "CREATIVE_CAPABILITY_UNAVAILABLE",
                "kind": "skill",
                "skill_key": missing_skills[0],
            },
        )
    composition = CreativeSkillComposer().compose(
        skills=[skill_catalog[key] for key in body.skill_keys]
    )
    if composition.status is ResolutionStatus.CONFLICT:
        raise ValidationAppError(
            "selected creative skills conflict",
            details={
                "code": "CREATIVE_SKILL_CONFLICT",
                "conflicts": composition.conflicts,
            },
        )

    saved_user_intent: dict[str, object] = {}
    if body.scene_id is not None:
        scene = await _scene_in_project(
            session,
            scene_id=body.scene_id,
            project_id=project_id,
        )
        saved_user_intent = dict(scene.design_state or {})
    elif body.shot_id is not None:
        shot = await session.get(Shot, body.shot_id)
        if shot is None or shot.project_id != project_id:
            raise NotFoundError("shot not found", details={"code": "SHOT_NOT_FOUND"})
        saved_user_intent = editable_shot_director_state(shot.director_state or {})
        saved_user_intent.update(
            {
                "image_prompt": shot.image_prompt,
                "video_prompt": shot.video_prompt,
            }
        )
    saved_user_intent.pop("creative_capabilities", None)
    confirmed_user_intent = {**saved_user_intent, **body.user_intent}

    compiler = CreativeCapabilityCompiler()
    intent = compiler.compile(
        user_intent=confirmed_user_intent,
        accepted_proposal=body.accepted_proposal,
        project_context=dict(project.style_bible or {}),
        genre=genre,
        style=style,
        skill_stack=composition.stack,
        shot_language=shot_language,
        quality_policy=quality,
    )

    if body.scene_id is not None:
        await freeze_scene_capabilities(
            session,
            project_id=project_id,
            scene_id=body.scene_id,
            intent=intent,
            actor_id=_user.id,
        )
        await session.commit()
        return CreativeStateResponse(
            creative_capabilities=serialize_compiled_creative_intent(intent),
            target="scene",
        )
    if body.shot_id is not None:
        await freeze_shot_capabilities(
            session,
            project_id=project_id,
            shot_id=body.shot_id,
            intent=intent,
            actor_id=_user.id,
        )
        await session.commit()
        return CreativeStateResponse(
            creative_capabilities=serialize_compiled_creative_intent(intent),
            target="shot",
        )
    raise ValidationAppError("freeze requires a scene_id or shot_id target")


def _skill_catalog() -> list[CreativeSkillSpec]:
    from app.director.creative_capabilities.skill_library import BASELINE_SKILLS

    return list(BASELINE_SKILLS)
