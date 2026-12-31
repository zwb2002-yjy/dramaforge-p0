"""Dispatch and execute an edit-session render (I9-02).

Dispatch freezes one immutable session version into a NodeRun snapshot; execution
turns that snapshot into MP4 + SRT and binds the rendered artifact back to the
export receipt. The Worker path is deliberately narrow: it reads only the frozen
snapshot, never re-reads the live timeline, so a later edit cannot change what a
queued render will produce.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.access.work_scopes import select_node_run_scope
from app.assets.from_artifact_service import MediaSource
from app.config import get_settings
from app.contracts.production_film import PlannedMediaSourceProof
from app.contracts.render_context import ManualRenderContextResolver
from app.delivery.models import Export
from app.editing.models import EditSession
from app.editing.timeline_schema import (
    PublicRenderInput,
    private_render_inputs,
    public_render_inputs,
    public_visual_media_kinds,
    resolve_public_render_inputs,
    timeline_hash,
)
from app.execution.artifact_lineage import get_or_create_artifact
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.execution.run_state import ExecuteNodeResult
from app.production.application.events import append_delivery_facts_changed
from app.production.delivery_graph import EDIT_RENDER_NODE, delivery_graph
from app.production.edit_render_plan import build_render_plan
from app.production.final_film_uploads import lock_active_render, sync_failed_export
from app.production.private_edit_provenance import (
    check_private_render_grants,
    complete_private_render_grants,
    freeze_private_render_grants,
    private_grants,
)
from app.production.public_render_provenance import (
    complete_public_render_grants,
    freeze_public_render_grants,
)
from app.production.render_context_provenance import (
    complete_render_context_grants,
    read_render_context,
)
from app.production.render_inputs import (
    DEFAULT_MUSIC_VOLUME,
    enforce_render_input_limits,
    include_render_music,
    resolve_render_music_artifact,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.production_source_evidence import RENDER_CONTEXT_SOURCE_EVIDENCE
from app.storage.minio_store import ObjectStore
from app.storage.scratch import OwnedMediaDirectory

EDIT_RENDER_NODE_KEY = EDIT_RENDER_NODE


def _snapshot_hash(snapshot: dict[str, Any]) -> str:
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _frozen_music(snapshot: dict[str, Any]) -> tuple[UUID | None, float]:
    raw = snapshot.get("music")
    if raw is None:
        return None, DEFAULT_MUSIC_VOLUME
    if not isinstance(raw, dict):
        raise ValidationAppError(
            "render music settings are invalid", details={"code": "RENDER_SNAPSHOT_INVALID"}
        )
    raw_id = raw.get("artifact_id")
    artifact_id: UUID | None = None
    if raw_id is not None and raw_id != "":
        try:
            artifact_id = UUID(str(raw_id))
        except ValueError as exc:
            raise ValidationAppError(
                "render music identity is invalid", details={"code": "RENDER_SNAPSHOT_INVALID"}
            ) from exc
    try:
        volume = float(raw.get("volume", DEFAULT_MUSIC_VOLUME))
    except (TypeError, ValueError) as exc:
        raise ValidationAppError(
            "render music volume is invalid", details={"code": "RENDER_SNAPSHOT_INVALID"}
        ) from exc
    if not math.isfinite(volume) or not 0 <= volume <= 1:
        raise ValidationAppError(
            "render music volume is invalid", details={"code": "RENDER_SNAPSHOT_INVALID"}
        )
    return artifact_id, volume


async def create_edit_session_render(
    session: AsyncSession,
    *,
    project_id: UUID,
    session_id: UUID,
    export_id: UUID,
    actor_id: UUID,
    resolve_context: ManualRenderContextResolver,
) -> NodeRun:
    """Queue one render run for the export's frozen timeline version."""
    # The render graph and attempt sequence are shared by the project's exports.
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    export = await session.scalar(
        select(Export)
        .where(Export.id == export_id, Export.project_id == project_id)
        .execution_options(populate_existing=True)
    )
    if export is None:
        raise NotFoundError("export not found")
    if export.edit_session_id != session_id:
        raise ValidationAppError(
            "export does not belong to this edit session",
            details={"code": "RENDER_EXPORT_MISMATCH"},
        )
    prior = None
    if export.render_node_run_id is not None:
        prior = await session.get(NodeRun, export.render_node_run_id)
        if prior is None or prior.project_id != project_id:
            raise ConflictError("bound render run is unavailable")
        await sync_failed_export(session, prior)
        if prior.status != "failed":
            return prior
    edit_session = await session.scalar(
        select(EditSession).where(
            EditSession.id == session_id, EditSession.project_id == project_id
        )
    )
    if edit_session is None:
        raise NotFoundError("edit session not found")
    if export.timeline_version != edit_session.version:
        if prior is not None:
            return prior
        # Never render a version the receipt did not freeze.
        raise ConflictError(
            "export froze a different timeline version",
            details={
                "code": "RENDER_VERSION_STALE",
                "export_timeline_version": export.timeline_version,
                "session_version": edit_session.version,
            },
        )
    document: dict[str, Any] = dict(edit_session.timeline or {})
    if export.timeline_hash and export.timeline_hash != timeline_hash(document):
        raise ConflictError(
            "frozen timeline hash no longer matches the session",
            details={"code": "RENDER_HASH_MISMATCH"},
        )
    digest = export.timeline_hash or timeline_hash(document)
    context = await resolve_context(
        session, project_id=project_id, actor_id=actor_id, edit_session_id=session_id,
        timeline_version=edit_session.version, timeline_hash=digest,
    )
    if context is not None and (
        context.project_id != project_id or context.actor_id != actor_id
        or context.execution is not None or context.edit_session_id != session_id
        or context.timeline_version != edit_session.version or context.timeline_hash != digest
    ):
        raise ValidationAppError(
            "本地渲染的来源未绑定当前剪辑。",
            details={"code": "RENDER_CONTEXT_SOURCE_CHANGED"},
        )
    public_inputs = await public_render_inputs(session, project_id, document)
    plan = build_render_plan(
        edit_session_id=edit_session.id,
        timeline_version=edit_session.version,
        timeline_hash=digest,
        episode_id=edit_session.episode_id,
        document=document,
        public_visual_kinds=public_visual_media_kinds(public_inputs),
    )
    if export.format == "srt" and not plan.srt_bytes:
        raise ValidationAppError(
            "the requested subtitle export contains no captions",
            details={"code": "EXPORT_SUBTITLES_EMPTY"},
        )
    instructions = plan.frozen_instructions()
    public_media = await resolve_public_render_inputs(session, project_id, public_inputs)
    private_sources = await freeze_private_render_grants(
        session, project_id, private_render_inputs(document),
    )
    sources = await resolve_render_sources(session, project_id, instructions, public_media)
    for clip in document["clips"] if document.get("schema_version") == 2 else []:
        for field in ("selection_snapshot", "audio_selection_snapshot"):
            saved = clip.get(field)
            if not saved or (field == "audio_selection_snapshot" and clip.get("muted")):
                continue
            artifact = sources.get(UUID(saved["artifact_id"]))
            if artifact is None or artifact.content_hash != saved.get("artifact_hash"):
                raise ConflictError(
                    "saved media has changed", details={"code": "RENDER_INPUT_HASH_MISMATCH"}
                )
    music = await include_render_music(session, project_id, document, sources)
    enforce_render_input_limits(sources)
    snapshot: dict[str, Any] = {
        "source_commit": get_settings().source_commit,
        "node_key": EDIT_RENDER_NODE_KEY,
        "edit_session_id": str(edit_session.id),
        "export_id": str(export.id),
        "timeline_version": plan.timeline_version,
        "timeline_hash": plan.timeline_hash,
        "instructions": instructions,
        "music": {
            "artifact_id": str(music.artifact_id) if music.artifact_id is not None else None,
            "volume": music.volume,
        },
        "public_inputs": [item.model_dump(mode="json") for item in public_inputs],
        "subtitle_input_kind": "saved_text_and_timing",
        "public_source_grants": await freeze_public_render_grants(
            session, project_id, public_inputs
        ),
        "private_source_grants": private_sources,
        "source_hashes": {str(key): row.content_hash for key, row in sources.items()},
    }
    if context is not None:
        snapshot[RENDER_CONTEXT_SOURCE_EVIDENCE] = context.model_dump(mode="json")
    input_hash = _snapshot_hash(snapshot)
    _, materialized = await delivery_graph(session, project_id=project_id, actor_id=actor_id)
    node = materialized.nodes[EDIT_RENDER_NODE_KEY]

    existing = await session.scalar(
        select(NodeRun)
        .where(
            NodeRun.project_id == project_id,
            NodeRun.graph_node_id == node.id,
            NodeRun.input_hash == input_hash,
        )
        .order_by(NodeRun.attempt_no.desc())
        .limit(1)
    )
    if existing is not None and existing.status != "failed":
        # One render per frozen snapshot; a retry observes the same identity.
        return existing
    attempt = (
        int(
            await session.scalar(
                select(NodeRun.attempt_no)
                .where(NodeRun.graph_node_id == node.id)
                .order_by(NodeRun.attempt_no.desc())
                .limit(1)
            )
            or 0
        )
        + 1
    )
    run = NodeRun(
        project_id=project_id,
        graph_version_id=materialized.version.id,
        graph_node_id=node.id,
        attempt_no=attempt,
        parent_run_id=prior.id if prior is not None else None,
        idempotency_key=f"edit-render:{export.id}:{plan.timeline_hash[:16]}:{attempt}",
        input_hash=input_hash,
        status="queued",
        input_snapshot=snapshot,
        created_by=actor_id,
    )
    session.add(run)
    await session.flush()
    export.render_node_run_id = run.id
    export.status = "queued"
    await session.flush()
    return run


async def resolve_render_sources(
    session: AsyncSession,
    project_id: UUID,
    instructions: list[dict[str, Any]],
    public_media: dict[UUID, MediaSource],
) -> dict[UUID, Artifact | MediaSource]:
    expected = [
        (UUID(str(item[field])), kind)
        for item in instructions
        for field, kind in (
            ("video_artifact_id", item.get("visual_media_kind", "video")),
            ("audio_artifact_id", "audio"),
        )
        if item.get(field)
    ]
    ids = {key for key, _ in expected}
    sources: dict[UUID, Artifact | MediaSource] = {
        row.id: row
        for row in await session.scalars(
            select(Artifact).where(
                Artifact.id.in_(ids - public_media.keys()),
                Artifact.project_id == project_id,
                Artifact.deleted_at.is_(None),
                Artifact.storage_state == "available",
            )
        )
    }
    sources.update(public_media)
    for key, kind in expected:
        if key not in sources or sources[key].artifact_type != kind:
            raise ValidationAppError(
                "render source is unavailable",
                details={"code": "RENDER_INPUT_UNAVAILABLE", "artifact_id": str(key)},
            )
    return sources


async def stage_verified_source(
    store: ObjectStore, artifact: Artifact | MediaSource, path: Path, expected_hash: str
) -> None:
    digest = hashlib.sha256()
    size = 0
    with path.open("xb") as output:
        async for chunk in store.iter_bytes(object_key=artifact.object_key):
            size += len(chunk)
            if size > artifact.byte_size:
                break
            digest.update(chunk)
            output.write(chunk)
    if size != artifact.byte_size or digest.hexdigest() != expected_hash:
        raise ValidationAppError(
            "render source differs from the frozen bytes",
            details={"code": "RENDER_INPUT_HASH_MISMATCH", "artifact_id": str(artifact.id)},
        )


async def execute_edit_session_render(
    session: AsyncSession,
    *,
    run: NodeRun,
    node: GraphNode,
    obj_store: Any,
    before_planned_dispatch: (
        Callable[[AsyncSession, NodeRun], Awaitable[PlannedMediaSourceProof | None]] | None
    ) = None,
) -> ExecuteNodeResult:
    """Render the frozen snapshot into MP4 + SRT and bind it to the export."""
    from app.production.timeline_renderer import (
        TimelineRenderClip,
        TimelineRenderError,
        TimelineSourceAudioUnavailable,
        render_timeline,
    )

    snapshot = dict(run.input_snapshot or {})
    if _snapshot_hash(snapshot) != run.input_hash:
        raise ValidationAppError(
            "render snapshot changed", details={"code": "RENDER_SNAPSHOT_INVALID"},
        )

    async def recheck_context() -> None:
        if before_planned_dispatch is not None:
            await before_planned_dispatch(session, run)
        elif read_render_context(run) is not None:
            raise ValidationAppError(
                "本地渲染缺少可用的来源检查。",
                details={"code": "RENDER_CONTEXT_SOURCE_UNAVAILABLE"},
            )
    raw_instructions = snapshot.get("instructions")
    if not isinstance(raw_instructions, list) or not raw_instructions:
        raise ValidationAppError(
            "render run has no frozen instructions",
            details={"code": "RENDER_SNAPSHOT_INVALID"},
        )
    export_id = snapshot.get("export_id")
    if not isinstance(export_id, str):
        raise ValidationAppError(
            "render run is not bound to an export",
            details={"code": "RENDER_SNAPSHOT_INVALID"},
        )
    export = await session.scalar(
        select(Export).where(Export.id == UUID(export_id), Export.project_id == run.project_id)
    )
    if export is None:
        raise NotFoundError("export not found")

    if "public_inputs" in snapshot:
        raw_public = snapshot["public_inputs"]
        if not isinstance(raw_public, list):
            raise ValidationAppError(
                "invalid frozen public inputs", details={"code": "RENDER_SNAPSHOT_INVALID"},
            )
        try:
            public_inputs = [PublicRenderInput.model_validate(raw) for raw in raw_public]
        except ValidationError as exc:
            raise ValidationAppError(
                "invalid frozen public inputs", details={"code": "RENDER_SNAPSHOT_INVALID"},
            ) from exc
    else:
        # Older runs lack link identities. Only the exact saved document can
        # establish which inputs were public when the user requested the render.
        frozen = await session.get(EditSession, export.edit_session_id)
        if frozen is None or frozen.project_id != run.project_id or (
            timeline_hash(dict(frozen.timeline or {})) != snapshot.get("timeline_hash")
        ):
            raise ValidationAppError(
                "render source provenance is unavailable",
                details={"code": "RENDER_SNAPSHOT_INVALID"},
            )
        public_inputs = await public_render_inputs(
            session, run.project_id, dict(frozen.timeline or {}),
        )
    public_media = await resolve_public_render_inputs(session, run.project_id, public_inputs)
    if public_inputs and (
        not snapshot.get("public_source_grants") or "public_inputs" not in snapshot
    ):
        raise ValidationAppError(
            "此旧渲染任务缺少冻结的来源许可，请重新确认剪辑导出",
            details={"code": "RENDER_PROVENANCE_UNAVAILABLE"},
        )
    artifacts = await resolve_render_sources(
        session, run.project_id, raw_instructions, public_media
    )
    music_id, music_volume = _frozen_music(snapshot)
    if music_id is not None:
        artifacts[music_id] = await resolve_render_music_artifact(
            session, run.project_id, music_id
        )
    enforce_render_input_limits(artifacts)
    private = private_grants(snapshot.get("private_source_grants", []))
    if (
        "private_source_grants" not in snapshot
        and (export.manifest or {}).get("schema_version") == 2
    ):
        saved = await session.get(EditSession, export.edit_session_id)
        if (
            saved is None or saved.project_id != run.project_id
            or timeline_hash(dict(saved.timeline or {})) != snapshot.get("timeline_hash")
        ):
            raise ValidationAppError(
                "此旧渲染任务缺少可核对的冻结素材选择",
                details={"code": "RENDER_PROVENANCE_UNAVAILABLE"},
            )
        private = private_grants(await freeze_private_render_grants(
            session, run.project_id, private_render_inputs(dict(saved.timeline or {})),
        ))
    await check_private_render_grants(session, run.project_id, private)
    # Grantee indices follow saved JSON order, while frozen instructions follow
    # playback order. The signed instruction already fixes the exact artifact.
    retained_video_ids = {
        str(item.selection.artifact_id)
        for item in private
        if item.selection.media_kind == "video"
        and item.selection.source.asset_version_reference_id is not None
    }
    if any(
        item.get("retain_source_audio") is True
        and item["video_artifact_id"] not in retained_video_ids
        for item in raw_instructions
    ):
        raise ValidationAppError(
            "保留原声需要该项目视频的冻结素材许可。",
            details={"code": "RENDER_PROVENANCE_UNAVAILABLE"},
        )
    grants_by_artifact: dict[UUID, list[PublicRenderInput]] = {}
    for item in public_inputs:
        grants_by_artifact.setdefault(item.artifact_id, []).append(item)
    hashes = snapshot.get("source_hashes")
    if hashes is not None and not isinstance(hashes, dict):
        raise ValidationAppError(
            "render input hashes are invalid", details={"code": "RENDER_SNAPSHOT_INVALID"}
        )
    if before_planned_dispatch is not None or read_render_context(run) is not None:
        await recheck_context()
        await session.commit()
        await select_node_run_scope(session, node_run_id=run.id)
    with OwnedMediaDirectory(operation_id=run.id) as directory:
        paths: dict[str, Path] = {}
        for artifact in artifacts.values():
            # Permissions can change while an earlier clip is streaming.
            if grants := grants_by_artifact.get(artifact.id):
                refreshed = await resolve_public_render_inputs(session, run.project_id, grants)
                artifact = refreshed[artifact.id]
            selected = [item for item in private if item.selection.artifact_id == artifact.id]
            if selected:
                checked = await check_private_render_grants(session, run.project_id, selected)
                artifact = checked[artifact.id]
            key = str(artifact.id)
            path = directory / key
            expected_hash = artifact.content_hash if hashes is None else hashes.get(key)
            if expected_hash != artifact.content_hash:
                raise ValidationAppError(
                    "render source metadata changed",
                    details={"code": "RENDER_INPUT_HASH_MISMATCH", "artifact_id": key},
                )
            await stage_verified_source(obj_store, artifact, path, expected_hash)
            paths[key] = path
        clips = [
            TimelineRenderClip(
                **item,
                video_path=paths[item["video_artifact_id"]],
                audio_path=paths.get(item.get("audio_artifact_id", "")),
            )
            for item in raw_instructions
        ]
        try:
            rendered = await render_timeline(
                clips,
                lineage=str(snapshot.get("timeline_hash") or run.input_hash),
                output_path=directory / "edit-session.mp4",
                music_path=paths.get(str(music_id)) if music_id is not None else None,
                music_volume=music_volume,
                normalize_visual=any(
                    item.selection.media_kind != "audio"
                    and item.selection.source.asset_version_reference_id is not None
                    for item in private
                ),
                local_inputs=bool(private),
            )
        except TimelineSourceAudioUnavailable as exc:
            raise ValidationAppError(
                str(exc), details={"code": "EDIT_SOURCE_AUDIO_UNAVAILABLE"},
            ) from exc
        except TimelineRenderError as exc:
            raise ValidationAppError(
                "the frozen timeline could not be rendered",
                details={"code": "RENDER_FAILED"},
            ) from exc
        await recheck_context()
        await lock_active_render(session, run)
        prefix = f"projects/{run.project_id}/edit-exports/{run.id}/{uuid4()}"
        mp4_key = f"{prefix}.mp4"
        operation = ProviderOperation(
            node_run_id=run.id,
            attempt_no=run.attempt_no,
            purpose="primary",
            operation_kind="edit_session.compose",
            actual_provider="local_ffmpeg",
            actual_model="ffmpeg-timeline-v2",
            request_fingerprint=run.input_hash,
            status="submission_started",
            submitted_at=datetime.now(UTC),
            execution_path_version="local-edit-render-v1",
            request_summary={
                "upload_objects": [mp4_key] + ([prefix + ".srt"] if rendered.subtitle_data else []),
                "uploads_finished": False,
                **(
                    {RENDER_CONTEXT_SOURCE_EVIDENCE: snapshot[RENDER_CONTEXT_SOURCE_EVIDENCE]}
                    if RENDER_CONTEXT_SOURCE_EVIDENCE in snapshot else {}
                ),
            },
            response_summary={},
        )
        session.add(operation)
        await session.commit()
        stored = await obj_store.put_file(
            object_key=mp4_key, path=rendered.output_path, mime_type="video/mp4"
        )
        subtitle_key: str | None = None
        subtitle_stored = None
        if rendered.subtitle_data:
            subtitle_key = f"{prefix}.srt"
            subtitle_stored = await obj_store.put_bytes(
                object_key=subtitle_key,
                data=rendered.subtitle_data,
                mime_type="application/x-subrip",
            )

    await select_node_run_scope(session, node_run_id=run.id)
    await recheck_context()
    await lock_active_render(session, run)
    await session.refresh(operation, with_for_update=True)
    await session.refresh(export, with_for_update=True)
    if operation.status != "submission_started" or export.render_node_run_id != run.id:
        raise ConflictError("本次渲染已结束或被替代", details={"code": "LOCAL_RENDER_NOT_ACTIVE"})
    operation.status = "succeeded"
    operation.completed_at = datetime.now(UTC)
    operation.request_summary = {**operation.request_summary, "uploads_finished": True}
    mp4 = await get_or_create_artifact(
        session,
        allow_cross_run_reuse=True,
        project_id=run.project_id,
        artifact_type="video",
        object_key=stored.object_key,
        content_hash=stored.content_hash,
        mime_type="video/mp4",
        byte_size=stored.byte_size,
        produced_by_run_id=run.id,
    )
    mp4.duration_seconds = rendered.summary.get("rendered_duration_seconds")
    await session.flush()
    await complete_public_render_grants(session, run, mp4)
    await complete_private_render_grants(session, run, mp4)
    deliverable = mp4
    subtitle: Artifact | None = None
    subtitle_artifact_id: str | None = None
    if subtitle_stored is not None:
        subtitle = await get_or_create_artifact(
            session,
            allow_cross_run_reuse=True,
            project_id=run.project_id,
            artifact_type="subtitle",
            object_key=subtitle_stored.object_key,
            content_hash=subtitle_stored.content_hash,
            mime_type="application/x-subrip",
            byte_size=subtitle_stored.byte_size,
            produced_by_run_id=run.id,
        )
        await session.flush()
        await complete_public_render_grants(session, run, subtitle)
        subtitle_artifact_id = str(subtitle.id)
        if export.format == "srt":
            deliverable = subtitle
    elif export.format == "srt":
        raise ValidationAppError(
            "the renderer produced no subtitles",
            details={"code": "EXPORT_SUBTITLES_EMPTY"},
        )

    export.result_artifact_id = deliverable.id
    export.render_node_run_id = run.id
    export.status = "completed"
    export.completed_at = datetime.now(UTC)
    export.manifest = {
        **(export.manifest or {}),
        **(
            {RENDER_CONTEXT_SOURCE_EVIDENCE: snapshot[RENDER_CONTEXT_SOURCE_EVIDENCE]}
            if RENDER_CONTEXT_SOURCE_EVIDENCE in snapshot else {}
        ),
        "render_node_run_id": str(run.id),
        "rendered_artifact_id": str(mp4.id),
        "subtitle_artifact_id": subtitle_artifact_id,
        "render_summary": rendered.summary,
    }
    run.result_artifact_id = mp4.id
    run.status = "completed"
    run.finished_at = datetime.now(UTC)
    await session.flush()
    await complete_render_context_grants(session, run=run, operation=operation, artifact=mp4)
    if subtitle is not None:
        await complete_render_context_grants(
            session, run=run, operation=operation, artifact=subtitle,
        )
    await append_delivery_facts_changed(
        session, project_id=run.project_id, actor_id=run.created_by,
    )
    return ExecuteNodeResult(
        node_run_id=run.id,
        artifact_id=mp4.id,
        object_key=mp4.object_key,
        content_hash=mp4.content_hash,
        byte_size=mp4.byte_size,
        identity_status=None,
        provider_operation_id=operation.id,
        node_type=node.node_type,
    )


__all__ = [
    "EDIT_RENDER_NODE_KEY",
    "create_edit_session_render",
    "execute_edit_session_render",
]
