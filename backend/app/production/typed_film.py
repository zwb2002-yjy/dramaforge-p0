"""Inputs for a source-typed edit in the ordinary local Final Film worker."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.work_scopes import select_node_run_scope
from app.assets.from_artifact_service import MediaSource
from app.editing.models import EditSession
from app.editing.timeline_schema import (
    PublicRenderInput,
    private_render_inputs,
    public_render_inputs,
    public_visual_media_kinds,
    resolve_public_render_inputs,
    timeline_hash,
)
from app.execution.models import Artifact
from app.production.edit_render_plan import build_render_plan
from app.production.edit_session_render import resolve_render_sources, stage_verified_source
from app.production.private_edit_provenance import (
    PrivateRenderGrant,
    check_private_render_grants,
    freeze_private_render_grants,
    private_grants,
    require_saved_formal_reuse,
)
from app.production.timeline_renderer import (
    TimelineRenderClip,
    TimelineRenderResult,
    TimelineSourceAudioUnavailable,
    render_timeline,
)
from app.shared.errors import ValidationAppError
from app.storage.minio_store import ObjectStore


async def _inputs(
    session: AsyncSession,
    project_id: UUID,
    document: dict[str, Any],
    instructions: list[dict[str, Any]],
    public: list[PublicRenderInput],
) -> dict[UUID, Artifact | MediaSource]:
    checked = await resolve_public_render_inputs(session, project_id, public)
    rows = await resolve_render_sources(session, project_id, instructions, checked)
    for clip in document["clips"]:
        for field in ("selection_snapshot", "audio_selection_snapshot"):
            observed = clip.get(field)
            if not observed or field == "audio_selection_snapshot" and clip.get("muted"):
                continue
            media = rows.get(UUID(observed["artifact_id"]))
            if media is None or media.content_hash != observed.get("artifact_hash"):
                raise ValidationAppError("剪辑选用的媒体已变化，请重新核对")
    music_id = (document.get("metadata") or {}).get("music_artifact_id")
    if music_id:
        music = await session.scalar(
            select(Artifact).where(
                Artifact.id == UUID(str(music_id)),
                Artifact.project_id == project_id,
                Artifact.artifact_type == "audio",
                Artifact.storage_state == "available",
                Artifact.deleted_at.is_(None),
            )
        )
        if music is None:
            raise ValidationAppError("当前项目的背景音乐不可用")
        rows[music.id] = music
    return rows


async def freeze_typed_film(session: AsyncSession, edit: EditSession) -> dict[str, str]:
    hashes, _grants = await freeze_typed_film_inputs(session, edit)
    return hashes


async def freeze_typed_film_inputs(
    session: AsyncSession, edit: EditSession,
    *, public: list[PublicRenderInput] | None = None,
    formal_reuse: tuple[PrivateRenderGrant, ...] = (),
) -> tuple[dict[str, str], list[dict[str, object]]]:
    document = dict(edit.timeline)
    if public is None:
        public = await public_render_inputs(session, edit.project_id, document)
    plan = build_render_plan(
        edit_session_id=edit.id,
        timeline_version=edit.version,
        timeline_hash=timeline_hash(document),
        episode_id=edit.episode_id,
        document=document,
        public_visual_kinds=public_visual_media_kinds(public),
    )
    rows = await _inputs(
        session, edit.project_id, document, plan.frozen_instructions(), public,
    )
    grants = await freeze_private_render_grants(
        session, edit.project_id, private_render_inputs(document),
    )
    if formal_reuse:
        require_saved_formal_reuse(document, edit.episode_id, list(formal_reuse))
        await check_private_render_grants(session, edit.project_id, list(formal_reuse))
        grants.extend(grant.model_dump(mode="json") for grant in formal_reuse)
    return {str(media.id): media.content_hash for media in rows.values()}, grants


async def render_typed_film(
    session: AsyncSession,
    project_id: UUID,
    snapshot: dict[str, Any],
    store: ObjectStore,
    directory: Path,
    *,
    max_input_bytes: int,
    max_single_bytes: int,
    node_run_id: UUID,
) -> tuple[TimelineRenderResult, list[dict[str, Any]], list[TimelineRenderClip]]:
    document = snapshot["timeline"]
    if timeline_hash(document) != snapshot.get("timeline_hash"):
        raise ValidationAppError("冻结的剪辑版本不一致")
    public = await public_render_inputs(session, project_id, document)
    if [item.model_dump(mode="json") for item in public] != snapshot.get("public_inputs", []):
        raise ValidationAppError("冻结的公共素材选择不一致")
    plan = build_render_plan(
        edit_session_id=UUID(snapshot["edit_session_id"]),
        timeline_version=snapshot["timeline_version"],
        timeline_hash=snapshot["timeline_hash"],
        episode_id=UUID(snapshot["episode_id"]) if snapshot.get("episode_id") else None,
        document=document,
        public_visual_kinds=public_visual_media_kinds(public),
    )
    instructions = plan.frozen_instructions()
    rows = await _inputs(session, project_id, document, instructions, public)
    private_inputs = private_render_inputs(document)
    if "private_source_grants" in snapshot:
        private = private_grants(snapshot["private_source_grants"])
        if [item.selection for item in private if item.formal_shot is None] != private_inputs:
            raise ValidationAppError("冻结的项目素材选择不一致")
        formal = [item for item in private if item.formal_shot is not None]
        if formal:
            if snapshot.get("planned_execution") is None:
                raise ValidationAppError("正式画面复用缺少已确认的制作方案")
            episode_id = UUID(snapshot["episode_id"]) if snapshot.get("episode_id") else None
            require_saved_formal_reuse(document, episode_id, formal)
        await check_private_render_grants(session, project_id, private)
    else:
        if any(item.source.asset_version_reference_id is not None for item in private_inputs):
            raise ValidationAppError("缺少冻结的项目素材来源")
        private = private_grants(
            await freeze_private_render_grants(session, project_id, private_inputs)
        )
    if {str(k): v.content_hash for k, v in rows.items()} != snapshot.get("source_hashes"):
        raise ValidationAppError("成片输入已变化")
    if sum(row.byte_size for row in rows.values()) > max_input_bytes or any(
        row.byte_size <= 0 or row.byte_size > max_single_bytes for row in rows.values()
    ):
        raise ValidationAppError("成片输入超出本机处理范围")
    paths: dict[str, Path] = {}
    await session.commit()
    for artifact_id, media in rows.items():
        grants = [g for g in public if g.artifact_id == artifact_id]
        if grants:
            await select_node_run_scope(session, node_run_id=node_run_id)
            media = (await resolve_public_render_inputs(session, project_id, grants))[artifact_id]
            await session.commit()
        selected = [item for item in private if item.selection.artifact_id == artifact_id]
        if selected:
            await select_node_run_scope(session, node_run_id=node_run_id)
            media = (await check_private_render_grants(session, project_id, selected))[artifact_id]
            await session.commit()
        path = directory / (str(artifact_id) + ".media")
        await stage_verified_source(store, media, path, snapshot["source_hashes"][str(artifact_id)])
        paths[str(artifact_id)] = path
    ordered = sorted(document["clips"], key=lambda c: c["order"])
    clips = [
        TimelineRenderClip(
            **item,
            video_path=paths[item["video_artifact_id"]],
            audio_path=paths.get(item["audio_artifact_id"]),
        )
        for item in instructions
    ]
    lineage = [
        {
            "clip_id": item["id"],
            "source_kind": item["source"]["kind"],
            "source": item["source"],
            "selection_snapshot": item["selection_snapshot"],
            "audio_source": item.get("audio_source"),
            "audio_selection_snapshot": item.get("audio_selection_snapshot"),
            "video_artifact_id": clip.video_artifact_id,
            "audio_artifact_id": clip.audio_artifact_id,
            **({"retain_source_audio": True} if clip.retain_source_audio else {}),
        }
        for item, clip in zip(ordered, clips, strict=True)
    ]
    metadata = document.get("metadata", {})
    try:
        rendered = await render_timeline(
            clips,
            lineage=snapshot["timeline_hash"],
            output_path=directory / "final.mp4",
            music_path=paths.get(str(metadata.get("music_artifact_id"))),
            music_volume=float(metadata.get("music_volume", 0.12)),
            normalize_visual=any(
                item.media_kind != "audio" and item.source.asset_version_reference_id is not None
                for item in private_inputs
            ),
            local_inputs=bool(private_inputs),
        )
    except TimelineSourceAudioUnavailable as exc:
        raise ValidationAppError(
            str(exc), details={"code": "EDIT_SOURCE_AUDIO_UNAVAILABLE"},
        ) from exc
    return rendered, lineage, clips
