"""Production snapshots, Artifact evidence delivery, and qualified run cancellation."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select

from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.batch_plan import ProductionBatchPlanRead, ProductionBatchPlanService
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


def _public_provider_request_summary(operation: ProviderOperation) -> dict[str, object]:
    summary = dict(operation.request_summary or {})
    return {
        key: summary[key]
        for key in (
            "kind",
            "execution_path",
            "compiled_request",
            "effective_request_redacted",
            "translation_report",
            "reference_artifact_ids",
            "reference_fingerprints",
            "frozen_model_binding_id",
            "capability_manifest_hash",
        )
        if key in summary
    }


def _public_provider_response_summary(operation: ProviderOperation) -> dict[str, object]:
    summary = dict(operation.response_summary or {})
    return {
        key: summary[key]
        for key in (
            "create_status",
            "final_status",
            "poll_count",
            "query_kind",
            "provider_reported_cost",
            "cost_status",
        )
        if key in summary
    }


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
            NodeRunRead(
                id=r.id,
                attempt_no=r.attempt_no,
                status=r.status,
                node_key=nodes[r.graph_node_id].node_key,
                input_hash=r.input_hash,
                result_artifact_id=r.result_artifact_id,
                provider_cost=str(r.provider_cost),
                output_summary=dict(r.output_summary or {}),
                input_snapshot=dict(r.input_snapshot or {}),
                idempotency_key=str(r.idempotency_key or ""),
                started_at=r.started_at.isoformat() if r.started_at else None,
                finished_at=r.finished_at.isoformat() if r.finished_at else None,
                error_code=r.error_code,
                error_summary=(r.error_summary or "")[:500] or None,
                upstream_dependencies=dependency_by_run[r.id],
            )
            for r in runs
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
        provider_operations=[
            ProviderOperationRead(
                id=operation.id,
                node_run_id=operation.node_run_id,
                operation_kind=operation.operation_kind,
                actual_provider=operation.actual_provider,
                actual_model=operation.actual_model,
                provider_request_id=operation.provider_operation_id,
                protocol_profile=operation.protocol_profile,
                status=operation.status,
                request_fingerprint=operation.request_fingerprint,
                request_summary=_public_provider_request_summary(operation),
                response_summary=_public_provider_response_summary(operation),
                model_binding_id=operation.model_binding_id,
                catalog_entry_id=operation.catalog_entry_id,
                capability_manifest_hash=operation.capability_manifest_hash,
                connection_id=operation.connection_id,
                provider_connection_revision_id=operation.provider_connection_revision_id,
                credential_revision_id=operation.credential_revision_id,
                execution_path_version=operation.execution_path_version,
                provider_cost=(
                    str(operation.provider_cost) if operation.provider_cost is not None else None
                ),
                currency=operation.currency,
                submitted_at=(
                    operation.submitted_at.isoformat() if operation.submitted_at else None
                ),
                completed_at=(
                    operation.completed_at.isoformat() if operation.completed_at else None
                ),
            )
            for operation in operations
        ],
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
