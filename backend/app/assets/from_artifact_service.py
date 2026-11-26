"""Atomic "generated Artifact becomes an Asset card" creation chain.

The HTTP layer only authenticates and forwards. Ownership, artifact validity,
type/role compatibility and transport-retry identity are decided here so the
same rules apply to every caller.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.domain_events import emit
from app.assets.models import Asset, AssetVersion, AssetVersionReference, ProjectFileRevision, Shot
from app.assets.public_asset_models import PublicAssetPublication
from app.assets.render_lineage import production_origins_available
from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
from app.execution.models import Artifact, GraphEdge, GraphNode, NodeRun, ProviderOperation
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError
from app.shared.execution_branch import experiment_id, is_experiment_run
from app.shared.production_source_evidence import (
    MAX_PRODUCTION_INPUTS,
    PRODUCTION_SOURCE_GRANTS,
    ContextSourceEdge,
    MediaContextSourceGrant,
    ProductionSourceGrant,
    context_source_edges,
    load_production_source_grants,
    media_completion_grants,
    media_context_completion_evidence,
    production_references_match,
    source_free_native_authorization,
)

if TYPE_CHECKING:
    from app.assets.public_assets import PublicDisplay

# Reference roles per asset kind, using the repository's canonical vocabulary
# (`assets/asset_card_service.py`, migration 20260826_0044). "Other" means the
# kind is outside that table: the role set is then unconstrained, while the
# artifact-type compatibility check below still decides.
_GENERIC_ROLES: frozenset[str] = frozenset({"primary"})
_CANONICAL_KIND_ROLES: dict[str, frozenset[str]] = {
    "character": frozenset(
        {
            "front_face",
            "three_quarter",
            "profile",
            "half_body",
            "full_body",
            "expression",
            "outfit",
        }
    ),
    "scene": frozenset(
        {"layout_reference", "lighting_reference", "style_reference", "scene_reference"}
    ),
}
_OTHER = "other"

# Asset kind -> artifact type that may back it. `other` artifacts are accepted
# anywhere because a delivered non-standard type is still explicit user input.
ARTIFACT_KIND_MATCH: dict[str, frozenset[str]] = {
    "character": frozenset({"image"}),
    "scene": frozenset({"image"}),
    "prop": frozenset({"image"}),
    "image": frozenset({"image"}),
    "video": frozenset({"video"}),
    "audio": frozenset({"audio"}),
    "subtitle": frozenset({"subtitle"}),
}

# Artifact kinds that may be referenced while still `quarantined` (not yet
# promoted to storage) are intentionally empty: unreviewed bytes must not become
# an asset card.
_USABLE_STORAGE_STATES = frozenset({"available", "stored"})


@dataclass(frozen=True)
class MediaSource:
    id: UUID
    project_id: UUID
    content_hash: str
    artifact_type: str
    storage_state: str
    object_key: str
    byte_size: int
    mime_type: str
    duration_seconds: float | None = None


def _media_source(row: Artifact) -> MediaSource:
    return MediaSource(
        row.id, row.project_id, row.content_hash, row.artifact_type, row.storage_state,
        row.object_key, int(row.byte_size), row.mime_type,
        float(row.duration_seconds) if row.duration_seconds is not None else None,
    )


async def read_media_shot_id(
    session: AsyncSession, *, project_id: UUID, artifact_id: UUID
) -> UUID | None:
    """Resolve the shot recorded by this project's original media producer."""
    raw = await session.scalar(
        select(NodeRun.input_snapshot["shot_id"].as_string())
        .join(Artifact, Artifact.produced_by_run_id == NodeRun.id)
        .where(
            Artifact.id == artifact_id,
            Artifact.project_id == project_id,
            NodeRun.project_id == project_id,
            Artifact.deleted_at.is_(None),
        )
    )
    return UUID(raw) if raw else None


async def read_formal_clip_defaults(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    video_id: UUID,
    composite_id: UUID | None,
) -> tuple[str | None, str | None]:
    """Recover the voice and subtitle observed by the original formal composite."""
    video = await read_media_source(session, artifact_id=video_id)
    if video is None or video.project_id != project_id or video.artifact_type != "video":
        raise ValidationAppError("旧剪辑的视频来源无法核对")
    q = (
        _formal_composites(project_id)
        .where(NodeRun.input_snapshot["shot_id"].as_string() == str(shot_id))
        .order_by(NodeRun.attempt_no.desc(), NodeRun.created_at.desc(), NodeRun.id.desc())
    )
    if composite_id:
        q = q.where(Artifact.id == composite_id)
    for run in await session.scalars(q):
        facts = run.input_snapshot
        media = _matching_video(facts, video_id, video.content_hash)
        if media is None:
            continue
        spoken = facts.get("dialogue")
        caption = spoken if isinstance(spoken, str) else None
        voice = media.get("voice")
        if not isinstance(voice, dict) or not voice.get("artifact_id"):
            return None, caption
        voice_id = _media_uuid(voice.get("artifact_id"))
        audio = await read_media_source(session, artifact_id=voice_id) if voice_id else None
        if (
            audio is None
            or audio.project_id != project_id
            or audio.artifact_type != "audio"
            or audio.storage_state != "available"
            or audio.content_hash != voice.get("content_hash")
        ):
            raise ValidationAppError("旧剪辑引用的配音已不可用")
        return str(audio.id), caption
    return None, None


def _formal_composites(project_id: UUID) -> Select[tuple[NodeRun]]:
    return (
        select(NodeRun)
        .join(Artifact, Artifact.id == NodeRun.result_artifact_id)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(
            NodeRun.project_id == project_id,
            GraphNode.node_key == "composite",
            GraphNode.graph_version_id == NodeRun.graph_version_id,
            NodeRun.status.in_(("completed", "cached", "completed_after_cancel")),
            NodeRun.input_snapshot["execution_branch"].as_string() == "formal",
            Artifact.project_id == project_id,
            Artifact.produced_by_run_id == NodeRun.id,
            Artifact.deleted_at.is_(None),
            Artifact.storage_state == "available",
        )
    )


def _media_uuid(raw: object) -> UUID | None:
    try:
        return UUID(str(raw)) if raw else None
    except ValueError:
        return None


def _matching_video(
    snapshot: dict[str, object], video_id: UUID, content_hash: str
) -> dict[str, object] | None:
    media = snapshot.get("media_inputs")
    if snapshot.get("experiment_id") or not isinstance(media, dict):
        return None
    frame = media.get("video")
    if not isinstance(frame, dict) or frame.get("artifact_id") != str(video_id):
        return None
    return media if frame.get("content_hash") == content_hash else None


async def scene_dialogue_tracks(
    session: AsyncSession, project_id: UUID, shots: list[Shot]
) -> dict[str, dict[str, object]]:
    """Project the spoken input of each current formal composite, without fallback."""
    tracks: dict[str, dict[str, object]] = {}
    pinned = {}
    for shot in shots:
        status = "no_dialogue" if not shot.dialogue.strip() else "not_pinned"
        if (
            shot.dialogue.strip()
            and shot.formal_video_artifact_id
            and shot.formal_composite_artifact_id
        ):
            pinned[shot.id] = shot
            status = "unavailable"
        tracks[str(shot.id)] = {"status": status}
    if not pinned:
        return tracks
    videos = dict(
        (
            await session.execute(
                select(Artifact.id, Artifact.content_hash).where(
                    Artifact.id.in_([s.formal_video_artifact_id for s in pinned.values()]),
                    Artifact.project_id == project_id,
                    Artifact.artifact_type == "video",
                    Artifact.storage_state == "available",
                    Artifact.deleted_at.is_(None),
                )
            )
        )
        .tuples()
        .all()
    )
    pending = {}
    for composite in await session.scalars(
        _formal_composites(project_id).where(
            Artifact.id.in_([s.formal_composite_artifact_id for s in pinned.values()]),
            Artifact.artifact_type == "video",
        )
    ):
        facts = composite.input_snapshot
        owner = _media_uuid(facts.get("shot_id"))
        if owner is None or owner not in pinned:
            continue
        shot = pinned[owner]
        video_id = shot.formal_video_artifact_id
        if composite.result_artifact_id != shot.formal_composite_artifact_id:
            continue
        if not video_id or video_id not in videos:
            continue
        media = _matching_video(facts, video_id, videos[video_id])
        voice = media.get("voice") if media else None
        if not isinstance(voice, dict):
            continue
        run_id = _media_uuid(voice.get("source_node_run_id"))
        audio_id = _media_uuid(voice.get("artifact_id"))
        if run_id and audio_id:
            pending[(run_id, shot.id)] = (shot, audio_id, voice.get("content_hash"))
    if not pending:
        return tracks
    rows = await session.execute(
        select(NodeRun, Artifact)
        .join(Artifact, Artifact.id == NodeRun.result_artifact_id)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(
            NodeRun.id.in_([key[0] for key in pending]),
            NodeRun.project_id == project_id,
            NodeRun.status.in_(("completed", "cached", "completed_after_cancel")),
            GraphNode.node_key == "voice",
            GraphNode.graph_version_id == NodeRun.graph_version_id,
            Artifact.project_id == project_id,
            Artifact.deleted_at.is_(None),
            Artifact.storage_state == "available",
            Artifact.artifact_type == "audio",
            Artifact.mime_type.like("audio/%"),
        )
    )
    for run, audio in rows:
        if not isinstance(run.input_snapshot, dict):
            continue
        shot_id = _media_uuid(run.input_snapshot.get("shot_id"))
        item = pending.get((run.id, shot_id)) if shot_id else None
        if item is None:
            continue
        shot, audio_id, content_hash = item
        spec = run.input_snapshot.get("voice_execution")
        if (
            audio.id != audio_id
            or audio.content_hash != content_hash
            or not isinstance(spec, dict)
            or run.input_snapshot.get("experiment_id")
        ):
            continue
        if spec.get("engine") == "pcm-silence":
            tracks[str(shot.id)] = {"status": "no_dialogue"}
        elif (
            spec.get("engine") in ("voice_model", "edge-tts", "espeak-ng")
            and str(run.input_snapshot.get("dialogue") or "").strip() == shot.dialogue.strip()
        ):
            tracks[str(shot.id)] = {
                "status": "available",
                "artifact_id": audio.id,
                "content_hash": audio.content_hash,
                "video_artifact_id": shot.formal_video_artifact_id,
                "composite_artifact_id": shot.formal_composite_artifact_id,
                "voice_run_id": run.id,
            }
    return tracks


async def read_media_source(
    session: AsyncSession,
    *,
    artifact_id: UUID,
    lock: bool = False,
) -> MediaSource | None:
    """Read one existing artifact by its exact identity."""
    query = select(Artifact).where(Artifact.id == artifact_id, Artifact.deleted_at.is_(None))
    if lock:
        query = query.with_for_update(read=True)
    row = await session.scalar(query.execution_options(populate_existing=True))
    return _media_source(row) if row is not None else None


@dataclass(frozen=True)
class AdoptedMediaMember:
    asset_id: UUID
    asset_name: str
    version_id: UUID
    version_number: int
    reference_id: UUID
    label: str
    media: MediaSource


def _adopted_media_members(
    project_id: UUID, *, historical: bool = False,
) -> Select[tuple[Asset, AssetVersion, AssetVersionReference, Artifact]]:
    query = (
        select(Asset, AssetVersion, AssetVersionReference, Artifact)
        .join(AssetVersion, AssetVersion.asset_id == Asset.id)
        .join(AssetVersionReference, AssetVersionReference.asset_version_id == AssetVersion.id)
        .join(Artifact, Artifact.id == AssetVersionReference.artifact_id)
        .where(
            Asset.project_id == project_id, Asset.status != "recycled",
            AssetVersion.project_id == project_id,
            AssetVersionReference.project_id == project_id,
            Artifact.project_id == project_id,
            Artifact.storage_state == "available", Artifact.deleted_at.is_(None),
            Artifact.artifact_type.in_(("image", "video", "audio")),
        )
        .execution_options(populate_existing=True)
    )
    if historical:
        return query.where(AssetVersion.status.in_(("formal", "historical")))
    return query.where(Asset.current_version_id == AssetVersion.id, AssetVersion.status == "formal")


async def list_adopted_media_members(
    session: AsyncSession,
    project_id: UUID,
    *,
    slot: Literal["visual", "audio"] | None,
    limit: int,
    cursor: UUID | None,
) -> list[AdoptedMediaMember]:
    query = _adopted_media_members(project_id)
    if cursor is not None:
        query = query.where(AssetVersionReference.id > cursor)
    if slot == "visual":
        query = query.where(Artifact.artifact_type.in_(("image", "video")))
    if slot == "audio":
        query = query.where(Artifact.artifact_type == "audio")
    rows = (await session.execute(query.order_by(AssetVersionReference.id).limit(limit))).all()
    return [
        AdoptedMediaMember(
            asset.id, asset.name, version.id, version.version_number, reference.id,
            reference.label, _media_source(artifact),
        )
        for asset, version, reference, artifact in rows
    ]


async def read_adopted_media_member(
    session: AsyncSession,
    *,
    project_id: UUID,
    reference_id: UUID | None,
    media_kinds: tuple[str, ...],
    asset_id: UUID | None,
    version_id: UUID | None,
    saved_artifact_id: UUID | None,
    saved_hash: str | None,
) -> MediaSource:
    """Resolve a current scoped member or a server-observed historical artifact."""
    saved = saved_artifact_id is not None and saved_hash is not None
    query = _adopted_media_members(project_id, historical=saved)
    if version_id is not None:
        version = select(AssetVersion.id).join(Asset, Asset.id == AssetVersion.asset_id).where(
            AssetVersion.id == version_id, Asset.id == asset_id,
            AssetVersion.project_id == project_id, Asset.project_id == project_id,
            Asset.status != "recycled",
        )
        if saved:
            version = version.where(AssetVersion.status.in_(("formal", "historical")))
        else:
            version = version.where(
                AssetVersion.status == "formal", Asset.current_version_id == AssetVersion.id,
            )
        if await session.scalar(version) is None:
            raise ValidationAppError(
                "所选素材版本未在当前项目采用", details={"code": "EDIT_SOURCE_NOT_ADOPTED"},
            )
        query = query.where(AssetVersion.id == version_id, Asset.id == asset_id)
    if reference_id is not None:
        query = query.where(AssetVersionReference.id == reference_id)
    elif not saved:
        raise ValidationAppError(
            "请选择素材版本中的具体成员", details={"code": "EDIT_TIMELINE_INVALID"},
        )
    if saved:
        query = query.where(Artifact.id == saved_artifact_id, Artifact.content_hash == saved_hash)
    matching = query.where(Artifact.artifact_type.in_(media_kinds))
    result = (await session.execute(matching.limit(1))).first()
    if result is None:
        raise ValidationAppError(
            "所选素材成员不属于该版本或不可用", details={"code": "EDIT_SOURCE_NO_MEDIA"},
        )
    return _media_source(result[3])


async def read_media_origin_snapshots(
    session: AsyncSession, project_id: UUID, artifact_ids: set[UUID],
) -> dict[UUID, tuple[UUID | None, dict[str, Any] | None]]:
    """Read the original same-project run and its immutable input facts for media."""
    rows = (await session.execute(
        select(Artifact.id, Artifact.produced_by_run_id, NodeRun.input_snapshot)
        .outerjoin(NodeRun, (
            (NodeRun.id == Artifact.produced_by_run_id)
            & (NodeRun.project_id == project_id)
        ))
        .where(Artifact.project_id == project_id, Artifact.id.in_(artifact_ids))
    )).all()
    return {artifact_id: (run_id, snapshot) for artifact_id, run_id, snapshot in rows}


_ORIGINAL_PRODUCTION_STATES = ("completed", "completed_after_cancel")
_GENERATION_OPERATIONS = {"keyframe": "keyframe.generate", "video": "video.generate"}


def _matching_segments(run: NodeRun, grants: list[ProductionSourceGrant]) -> bool:
    runs = run.input_snapshot.get("segment_run_ids")
    outputs = run.output_summary.get("segments")
    if (
        not isinstance(runs, list)
        or not isinstance(outputs, list)
        or not 2 <= len(grants) == len(runs) == len(outputs) <= MAX_PRODUCTION_INPUTS
        or len(set(str(item) for item in runs)) != len(runs)
        or run.input_snapshot.get("segment_count") != len(grants)
        or run.output_summary.get("segment_count") != len(grants)
    ):
        return False
    return all(
        grant.segment_run_id is not None
        and grant.input_role == f"segment:{index}"
        and grant.role == "voice_segment"
        and runs[index] == str(grant.segment_run_id)
        and outputs[index]
        == {
            "node_run_id": str(grant.segment_run_id),
            "artifact_id": str(grant.artifact_id),
            "content_hash": grant.content_hash,
        }
        for index, grant in enumerate(grants)
    )


async def _verify_segments(
    session: AsyncSession,
    run: NodeRun,
    grants: list[ProductionSourceGrant],
) -> bool:
    # Check the actual required edges, selected attempts and original cached producers.
    ids = [grant.segment_run_id for grant in grants]
    rows = (
        await session.execute(
            select(NodeRun, Artifact)
            .join(
                Artifact,
                Artifact.id == NodeRun.result_artifact_id,
            )
            .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
            .join(
                GraphEdge,
                GraphEdge.upstream_node_id == GraphNode.id,
            )
            .where(
                NodeRun.id.in_(ids),
                NodeRun.project_id == run.project_id,
                NodeRun.graph_version_id == run.graph_version_id,
                GraphNode.node_type == "voice",
                GraphEdge.graph_version_id == run.graph_version_id,
                GraphEdge.downstream_node_id == run.graph_node_id,
                GraphEdge.required.is_(True),
                Artifact.project_id == run.project_id,
                Artifact.artifact_type == "audio",
                Artifact.storage_state == "available",
                Artifact.deleted_at.is_(None),
            )
        )
    ).all()
    segments = {segment.id: (segment, artifact) for segment, artifact in rows}
    if set(segments) != set(ids):
        return False
    original_ids = {artifact.produced_by_run_id for _, artifact in rows}
    originals = {
        original.id: original
        for original in await session.scalars(
            select(NodeRun).where(
                NodeRun.project_id == run.project_id,
                NodeRun.id.in_(original_ids),
                NodeRun.status.in_(_ORIGINAL_PRODUCTION_STATES),
            )
        )
    }
    for index, grant in enumerate(grants):
        assert grant.segment_run_id is not None
        segment, artifact = segments[grant.segment_run_id]
        origin = originals.get(artifact.produced_by_run_id) if artifact.produced_by_run_id else None
        if (
            origin is None
            or origin.result_artifact_id != artifact.id
            or origin.output_summary.get("artifact_id") != str(artifact.id)
            or origin.output_summary.get("content_hash") != artifact.content_hash
            or artifact.id != grant.artifact_id
            or artifact.content_hash != grant.content_hash
            or segment.input_snapshot.get("segment_index") != index
            or segment.input_snapshot.get("target") != run.input_snapshot.get("target")
            or segment.input_snapshot.get("plan_fingerprint")
            != run.input_snapshot.get("plan_fingerprint")
            or not (
                segment.status in _ORIGINAL_PRODUCTION_STATES
                and artifact.produced_by_run_id == segment.id
                or segment.status == "cached"
                and segment.reused_from_run_id is not None
                and artifact.produced_by_run_id == segment.reused_from_run_id
            )
        ):
            return False
    return True


async def read_verified_production_sources(
    session: AsyncSession,
    project_id: UUID,
    artifact_ids: Collection[UUID],
) -> dict[UUID, tuple[UUID, ...]]:
    """Return matched production inputs. An omitted output has incomplete origin evidence."""
    if not artifact_ids:
        return {}
    rows = (
        await session.execute(
            select(Artifact, NodeRun, GraphNode.node_type, ProviderOperation)
            .outerjoin(
                NodeRun,
                (NodeRun.id == Artifact.produced_by_run_id) & (NodeRun.project_id == project_id),
            )
            .outerjoin(
                GraphNode,
                (GraphNode.id == NodeRun.graph_node_id)
                & (GraphNode.graph_version_id == NodeRun.graph_version_id),
            )
            .outerjoin(
                ProviderOperation,
                (ProviderOperation.node_run_id == NodeRun.id)
                & (ProviderOperation.attempt_no == NodeRun.attempt_no)
                & (ProviderOperation.purpose == "primary"),
            )
            .where(Artifact.project_id == project_id, Artifact.id.in_(artifact_ids))
            .execution_options(populate_existing=True)
        )
    ).all()
    result: dict[UUID, tuple[UUID, ...]] = {}
    expected: dict[
        UUID, tuple[UUID, list[ProductionSourceGrant | MediaContextSourceGrant]]
    ] = {}
    for artifact, run, node_type, operation in rows:
        if artifact.produced_by_run_id is None:
            result[artifact.id] = ()
            continue
        if run is None or node_type is None:
            continue
        identity = run.input_snapshot.get("execution_identity")
        is_media_generation = node_type in _GENERATION_OPERATIONS and (
            "execution_identity" in run.input_snapshot or operation is not None
        )
        if not is_media_generation and node_type != "voice_concat":
            result[artifact.id] = ()
            continue
        if (
            run.status not in _ORIGINAL_PRODUCTION_STATES
            or run.result_artifact_id != artifact.id
            or run.output_summary.get("artifact_id") != str(artifact.id)
            or run.output_summary.get("content_hash") != artifact.content_hash
        ):
            continue
        try:
            context_grants: tuple[MediaContextSourceGrant, ...] = ()
            if node_type == "voice_concat":
                grants = load_production_source_grants(
                    run.input_snapshot.get(PRODUCTION_SOURCE_GRANTS),
                )
                if not _matching_segments(run, grants) or not await _verify_segments(
                    session, run, grants
                ):
                    continue
            else:
                if (
                    not isinstance(identity, dict)
                    or operation is None
                    or operation.operation_kind != _GENERATION_OPERATIONS[node_type]
                    or operation.status != "succeeded"
                    or operation.completed_at is None
                    or not _freezes_generated_model(artifact, run, operation)
                ):
                    continue
                refs = identity.get("resolved_references")
                grants = media_completion_grants(run.input_snapshot, operation.request_summary)
                if not production_references_match(refs, grants):
                    continue
                context = media_context_completion_evidence(
                    run.input_snapshot, operation.request_summary, node_run_id=run.id,
                )
                if context is not None:
                    context_grants = context.sources
        except ValidationAppError:
            continue
        expected[artifact.id] = (run.id, [*grants, *context_grants])
    if not expected:
        return result

    input_ids = {
        grant.artifact_id for _, grants in expected.values() for grant in grants
        if grant.artifact_id is not None
        and (isinstance(grant, ProductionSourceGrant) or grant.access is None)
    }
    input_hashes: dict[UUID, str] = (
        dict(
            (
                await session.execute(
                    select(Artifact.id, Artifact.content_hash).where(
                        Artifact.project_id == project_id,
                        Artifact.id.in_(input_ids),
                        Artifact.storage_state == "available",
                        Artifact.deleted_at.is_(None),
                    )
                )
            )
            .tuples()
            .all()
        )
        if input_ids
        else {}
    )
    native_ids = {
        grant.artifact_id for _, grants in expected.values() for grant in grants
        if isinstance(grant, MediaContextSourceGrant) and grant.native_producer_run_id is not None
        and grant.artifact_id is not None
    }
    native = await _direct_generated_artifacts(
        session, project_id=project_id, artifact_ids=tuple(native_ids), require_source_basis=True,
    )
    file_ids = {
        grant.file_revision_id for _, grants in expected.values() for grant in grants
        if isinstance(grant, MediaContextSourceGrant) and grant.file_revision_id is not None
        and grant.access is None
    }
    file_hashes: dict[UUID, str | None] = {}
    file_subjects: dict[UUID, UUID | None] = {}
    if file_ids:
        file_hashes = dict((await session.execute(select(
            ProjectFileRevision.id, ProjectFileRevision.content_hash,
        ).where(
            ProjectFileRevision.project_id == project_id, ProjectFileRevision.id.in_(file_ids),
        ))).tuples().all())
        file_subjects = dict((await session.execute(select(
            SourceUseSubject.id, SourceUseSubject.file_revision_id,
        ).where(
            SourceUseSubject.project_id == project_id,
            SourceUseSubject.file_revision_id.in_(file_ids),
        ))).tuples().all())

    # The recorded edge set must be exactly the one committed with this original result.
    edges = (
        await session.execute(
            select(
                ArtifactSourceUse.artifact_id,
                ArtifactSourceUse.consumer_node_run_id,
                ArtifactSourceUse.input_role,
                ArtifactSourceUse.source_subject_id,
                ArtifactSourceUse.source_revision_id,
                ArtifactSourceUse.source_project_id,
                ArtifactSourceUse.source_access_kind,
                ArtifactSourceUse.access_basis,
            )
            .where(
                ArtifactSourceUse.project_id == project_id,
                ArtifactSourceUse.artifact_id.in_(expected),
            )
            .limit(1025)
        )
    ).all()
    if len(edges) > 1024:
        return result
    actual: dict[UUID, dict[tuple[str, UUID], tuple[UUID, UUID, UUID, str, object]]] = {}
    for artifact_id, consumer, role, subject, revision, source_project, kind, basis in edges:
        actual.setdefault(artifact_id, {})[(role, subject)] = (
            consumer, revision, source_project, kind, basis,
        )
    for artifact_id, (producer_id, expected_grants) in expected.items():
        committed_context_grants = [
            grant for grant in expected_grants if isinstance(grant, MediaContextSourceGrant)
        ]
        wanted = context_source_edges(committed_context_grants, project_id=project_id)
        wanted.update({
            (grant.input_role, subject_id): ContextSourceEdge(
                revision_id, project_id, "private", {},
            ) for grant in expected_grants if isinstance(grant, ProductionSourceGrant)
            for subject_id, revision_id in grant.source_revisions.items()
        })
        expected_edges = {key: (producer_id, *edge) for key, edge in wanted.items()}
        if actual.get(artifact_id, {}) != expected_edges:
            continue
        if (
            any(grant.access is not None for grant in committed_context_grants)
            and not await production_origins_available(
                session, project_id, artifact_id, purpose=None,
            )
        ):
            continue
        parents = []
        for grant in expected_grants:
            if isinstance(grant, MediaContextSourceGrant) and grant.access is not None:
                # The scoped closure above verifies the cross-project inputs without
                # returning their identities to RLS-local callers.
                continue
            parent = grant.artifact_id
            if parent is not None:
                if parent == artifact_id or input_hashes.get(parent) != grant.content_hash:
                    break
                if isinstance(grant, MediaContextSourceGrant) and grant.native_producer_run_id:
                    source = native.get(parent)
                    if source is None or source.produced_by_run_id != grant.native_producer_run_id:
                        break
                parents.append(parent)
            elif (
                not isinstance(grant, MediaContextSourceGrant)
                or grant.file_revision_id is None
                or file_hashes.get(grant.file_revision_id) != grant.content_hash
                or any(
                    file_subjects.get(subject) != grant.file_revision_id
                    for subject in grant.source_revisions
                )
            ):
                break
        else:
            result[artifact_id] = tuple(dict.fromkeys(parents))
    return result


async def lock_artifact_source_subject_target(
    session: AsyncSession, project_id: UUID, artifact_id: UUID,
) -> None:
    """Serialize even the first declaration against a fixed public source read."""
    row = await session.scalar(select(Artifact.id).where(
        Artifact.id == artifact_id,
        Artifact.project_id == project_id,
    ).with_for_update(of=Artifact, key_share=True))
    if row is None:
        raise NotFoundError("artifact not found")


async def verified_native_edit_media(
    session: AsyncSession, project_id: UUID,
    originals: dict[UUID, tuple[UUID | None, dict[str, Any] | None]],
    *, require_source_basis: bool = False,
) -> set[UUID]:
    """Recognize complete provider input facts without inferring permission from absence."""
    candidates = {
        artifact_id
        for artifact_id, (_, snapshot) in originals.items()
        if snapshot is not None and _has_complete_native_inputs(snapshot)
    }
    generated = await _direct_generated_artifacts(
        session, project_id=project_id, artifact_ids=tuple(candidates),
        require_source_basis=require_source_basis,
    )
    return set(generated)


def _has_complete_native_inputs(snapshot: dict[str, Any]) -> bool:
    identity = snapshot.get("execution_identity")
    if isinstance(identity, dict):
        # The submitted identity records every reference the compiler actually sent.
        return isinstance(identity.get("resolved_references"), list)
    voice = snapshot.get("voice_execution")
    return bool(
        isinstance(voice, dict) and voice.get("engine") == "voice_model"
        and isinstance(snapshot.get("prompt"), str) and snapshot["prompt"].strip()
    )


@dataclass(frozen=True)
class AssetFromArtifactRequest:
    kind: str
    name: str
    artifact_id: UUID
    description: str = ""
    metadata: dict[str, object] | None = None
    reference_role: str = "primary"
    target_asset_id: UUID | None = None
    expected_asset_version: int | None = None


@dataclass(frozen=True)
class GeneratedAssetArtifact:
    artifact: Artifact
    library_lineage_complete: bool = True


async def historical_promotion_runs(
    session: AsyncSession, *, project_id: UUID, producers: Sequence[NodeRun],
) -> dict[UUID, list[NodeRun]]:
    archived_ids = [run.id for run in producers if experiment_id(run.input_snapshot)]
    if not archived_ids:
        return {}
    rows = await session.scalars(select(NodeRun).where(
        NodeRun.project_id == project_id, NodeRun.reused_from_run_id.in_(archived_ids),
    ).order_by(NodeRun.attempt_no.desc(), NodeRun.created_at.desc(), NodeRun.id.desc()))
    promoted: dict[UUID, list[NodeRun]] = {}
    for run in rows:
        if run.reused_from_run_id is not None:
            promoted.setdefault(run.reused_from_run_id, []).append(run)
    return promoted


def matches_historical_promotion(
    artifact: Artifact, producer: NodeRun, promotion: NodeRun,
) -> bool:
    branch_id = experiment_id(producer.input_snapshot)
    snap = promotion.input_snapshot
    return (
        branch_id is not None and producer.result_artifact_id == artifact.id
        and not is_experiment_run(snap) and snap.get("execution_branch") == "formal"
        and promotion.project_id == producer.project_id == artifact.project_id
        and promotion.reused_from_run_id == producer.id
        and promotion.result_artifact_id == artifact.id
        and promotion.graph_version_id == producer.graph_version_id
        and promotion.graph_node_id == producer.graph_node_id
        and promotion.status in ("completed", "cached", "completed_after_cancel", "succeeded")
        and snap.get("adopted_candidate_run_id") == str(producer.id)
        and snap.get("adopted_from_experiment_id") == branch_id
    )


def _freezes_generated_model(
    artifact: Artifact, run: NodeRun, operation: ProviderOperation,
) -> bool:
    snapshot = run.input_snapshot
    if artifact.artifact_type == "audio" and operation.operation_kind == "voice.generate":
        spec = snapshot.get("voice_execution")
        return (
            isinstance(spec, dict)
            and spec.get("engine") == "voice_model"
            and isinstance(spec.get("binding_id"), str)
            and isinstance(spec.get("manifest_hash"), str)
            and bool(spec["manifest_hash"])
            and operation.provider_connection_revision_id is not None
            and spec.get("connection_revision_id") == str(operation.provider_connection_revision_id)
            and spec.get("provider_type") == operation.actual_provider
            and spec.get("model_id") == operation.actual_model
            and operation.request_summary.get("voice_execution") == spec
            and operation.response_summary.get("voice_execution") == spec
            and operation.response_summary.get("local") is False
        )
    if operation.operation_kind != {
        "image": "keyframe.generate", "video": "video.generate",
    }.get(artifact.artifact_type):
        return False
    identity = snapshot.get("execution_identity")
    if not isinstance(identity, dict):
        return False
    contract = identity.get("execution_contract")
    return (
        identity == (operation.selection_plan or {}).get("execution_identity")
        and identity == operation.request_summary.get("execution_identity")
        and operation.model_binding_id is not None
        and identity.get("provider_model_binding_id") == str(operation.model_binding_id)
        and operation.connection_id is not None
        and identity.get("connection_id") == str(operation.connection_id)
        and operation.provider_connection_revision_id is not None
        and identity.get("connection_revision_id") == str(operation.provider_connection_revision_id)
        and identity.get("credential_revision_id") == (
            str(operation.credential_revision_id) if operation.credential_revision_id else None
        )
        and operation.catalog_entry_id is not None
        and identity.get("catalog_entry_id") == str(operation.catalog_entry_id)
        and bool(operation.capability_manifest_hash)
        and identity.get("manifest_hash") == operation.capability_manifest_hash
        and identity.get("invoke_model_value") == operation.actual_model
        and identity.get("request_fingerprint") == operation.request_fingerprint
        and bool(operation.protocol_profile)
        and (
            contract is None or (
                isinstance(contract, dict)
                and contract.get("provider_type") == operation.actual_provider
                and contract.get("protocol_profile") == operation.protocol_profile
            )
        )
    )


async def _direct_generated_artifacts(
    session: AsyncSession, *, project_id: UUID, artifact_ids: Sequence[UUID],
    require_source_basis: bool = False,
) -> dict[UUID, Artifact]:
    """Read original producer and result facts for expressly adopted media."""
    if not artifact_ids:
        return {}
    query = (
        select(Artifact, NodeRun, ProviderOperation)
        .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
        .join(ProviderOperation, ProviderOperation.node_run_id == NodeRun.id)
        .where(
            Artifact.id.in_(artifact_ids),
            Artifact.project_id == project_id,
            NodeRun.project_id == project_id,
            NodeRun.result_artifact_id == Artifact.id,
            NodeRun.status.in_(("completed", "completed_after_cancel")),
            ProviderOperation.attempt_no == NodeRun.attempt_no,
            ProviderOperation.purpose == "primary",
            ProviderOperation.status == "succeeded",
            ProviderOperation.completed_at.is_not(None),
        )
        .execution_options(populate_existing=True)
    )
    if require_source_basis:
        query = query.join(Project, Project.id == NodeRun.project_id).join(
            Workspace, Workspace.id == Project.workspace_id,
        ).where(Workspace.owner_user_id == NodeRun.created_by)
    evidence = (await session.execute(query)).all()
    promotions = await historical_promotion_runs(
        session, project_id=project_id, producers=[run for _, run, _ in evidence],
    )
    return {
        artifact.id: artifact
        for artifact, run, operation in evidence
        if run.output_summary.get("artifact_id") == str(artifact.id)
        and run.output_summary.get("content_hash") == artifact.content_hash
        and _freezes_generated_model(artifact, run, operation)
        and (not require_source_basis or source_free_native_authorization(
            run.input_snapshot, operation.request_summary, node_run_id=run.id,
        ))
        and (
            not is_experiment_run(run.input_snapshot)
            or any(
                matches_historical_promotion(artifact, run, promotion)
                for promotion in promotions.get(run.id, ())
            )
        )
    }


async def _generated_voice_concat(
    session: AsyncSession, *, artifact: Artifact, run: NodeRun,
) -> set[UUID] | None:
    snapshot = run.input_snapshot
    raw_ids = snapshot.get("segment_run_ids")
    outputs = run.output_summary.get("segments")
    target = snapshot.get("target")
    if (
        not isinstance(raw_ids, list) or not 2 <= len(raw_ids) <= 1000
        or not isinstance(outputs, list) or len(outputs) != len(raw_ids)
        or snapshot.get("segment_count") != len(raw_ids)
        or run.output_summary.get("segment_count") != len(raw_ids)
        or not isinstance(snapshot.get("plan_fingerprint"), str)
        or not isinstance(target, dict) or target.get("kind") != "asset"
    ):
        return None
    try:
        ids = [UUID(str(value)) for value in raw_ids]
    except ValueError:
        return None
    if len(set(ids)) != len(ids):
        return None
    rows = await session.execute(
        select(NodeRun, Artifact)
        .join(Artifact, Artifact.id == NodeRun.result_artifact_id)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .join(GraphEdge, GraphEdge.upstream_node_id == GraphNode.id)
        .where(
            NodeRun.id.in_(ids), NodeRun.project_id == run.project_id,
            NodeRun.graph_version_id == run.graph_version_id,
            NodeRun.status.in_(("completed", "cached", "completed_after_cancel")),
            Artifact.project_id == artifact.project_id, Artifact.artifact_type == "audio",
            GraphNode.node_type == "voice",
            GraphEdge.graph_version_id == run.graph_version_id,
            GraphEdge.downstream_node_id == run.graph_node_id,
            GraphEdge.required.is_(True),
        )
    )
    segments = {segment.id: (segment, media) for segment, media in rows}
    if set(segments) != set(ids):
        return None
    members = []
    for index, identity in enumerate(ids):
        segment, media = segments[identity]
        segment_snapshot = segment.input_snapshot
        spec = segment_snapshot.get("voice_execution")
        if (
            segment_snapshot.get("segment_index") != index
            or segment_snapshot.get("plan_fingerprint") != snapshot["plan_fingerprint"]
            or segment_snapshot.get("target") != target
            or not isinstance(spec, dict) or spec.get("engine") != "voice_model"
            or outputs[index] != {
                "node_run_id": str(segment.id), "artifact_id": str(media.id),
                "content_hash": media.content_hash,
            }
            or (
                media.produced_by_run_id != segment.id
                and (
                    segment.status != "cached"
                    or segment.reused_from_run_id != media.produced_by_run_id
                )
            )
        ):
            return None
        members.append(media.id)
    original = await _direct_generated_artifacts(
        session, project_id=artifact.project_id, artifact_ids=members,
    )
    return set(members) if set(original) == set(members) else None


async def generated_asset_artifacts(
    session: AsyncSession, *, project_id: UUID, artifact_ids: Sequence[UUID],
) -> dict[UUID, GeneratedAssetArtifact]:
    """Include deterministic audio joins only when all frozen original inputs are proven."""
    verified = await read_verified_production_sources(session, project_id, artifact_ids)
    direct = await _direct_generated_artifacts(
        session, project_id=project_id, artifact_ids=artifact_ids,
    )
    generated = {
        identity: GeneratedAssetArtifact(artifact, library_lineage_complete=identity in verified)
        for identity, artifact in direct.items()
    }
    candidates = set(artifact_ids) - generated.keys()
    if not candidates:
        return generated
    rows = await session.execute(
        select(Artifact, NodeRun)
        .join(NodeRun, NodeRun.id == Artifact.produced_by_run_id)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(
            Artifact.id.in_(candidates), Artifact.project_id == project_id,
            Artifact.artifact_type == "audio",
            NodeRun.project_id == project_id, NodeRun.status == "completed",
            NodeRun.result_artifact_id == Artifact.id,
            GraphNode.node_type == "voice_concat", GraphNode.node_key == "voice_concat",
        )
        .execution_options(populate_existing=True)
    )
    for artifact, run in rows:
        if (
            run.output_summary.get("artifact_id") != str(artifact.id)
            or run.output_summary.get("content_hash") != artifact.content_hash
            or is_experiment_run(run.input_snapshot)
        ):
            continue
        inputs = await _generated_voice_concat(session, artifact=artifact, run=run)
        if inputs is None:
            continue
        generated[artifact.id] = GeneratedAssetArtifact(
            artifact, library_lineage_complete=inputs == set(verified.get(artifact.id, ())),
        )
    return generated


def asset_creation_request_hash(
    *,
    artifact_id: UUID,
    kind: str,
    name: str,
    description: str,
    reference_role: str,
    metadata: dict[str, object] | None,
    public_display: dict[str, object] | None = None,
    eligibility_fingerprint: str | None = None,
    target_asset_id: UUID | None = None,
    expected_asset_version: int | None = None,
) -> str:
    """Canonical identity of one creation submission.

    Malformed metadata is still hashed deterministically so two retries of the
    same broken input cannot create two cards.
    """
    try:
        metadata_payload: object = json.dumps(
            metadata or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
    except (TypeError, ValueError):
        metadata_payload = repr(sorted((metadata or {}).items(), key=lambda item: item[0]))
    canonical = json.dumps(
        {
            "artifact_id": str(artifact_id),
            "kind": kind,
            "name": name,
            "description": description,
            "reference_role": reference_role,
            "metadata": metadata_payload,
            **({"public_display": public_display} if public_display is not None else {}),
            **(
                {"eligibility_fingerprint": eligibility_fingerprint}
                if eligibility_fingerprint is not None else {}
            ),
            **(
                {
                    "target_asset_id": str(target_asset_id),
                    "expected_asset_version": expected_asset_version,
                }
                if target_asset_id is not None else {}
            ),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AssetAdoptionReceipt:
    asset_id: UUID
    asset_version_id: UUID
    accepted_asset_revision: int
    publication_id: UUID | None
    created: bool


async def read_adoption_receipt(
    session: AsyncSession, version: AssetVersion,
) -> AssetAdoptionReceipt:
    if version.adopted_asset_revision is None:
        raise ConflictError(
            "该历史素材缺少首次采用回执",
            details={"code": "ASSET_ADOPTION_RECEIPT_UNAVAILABLE"},
        )
    publication_id = await session.scalar(
        select(PublicAssetPublication.id).where(
            PublicAssetPublication.source_project_id == version.project_id,
            PublicAssetPublication.source_asset_version_id == version.id,
        )
    )
    return AssetAdoptionReceipt(
        asset_id=version.asset_id, asset_version_id=version.id,
        accepted_asset_revision=version.adopted_asset_revision,
        publication_id=publication_id, created=False,
    )


async def emit_adoption(
    session: AsyncSession, *, project_id: UUID, actor: User, receipt: AssetAdoptionReceipt,
) -> None:
    await emit(
        session,
        project_id=project_id,
        aggregate_type="AssetVersion",
        aggregate_id=receipt.asset_version_id,
        event_type="project.asset.adopted",
        payload={
            "asset_id": str(receipt.asset_id),
            "asset_version_id": str(receipt.asset_version_id),
            "accepted_asset_revision": receipt.accepted_asset_revision,
            "publication_id": str(receipt.publication_id) if receipt.publication_id else None,
        },
        actor_id=actor.id,
    )


class AssetFromArtifactService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        project_id: UUID,
        actor: User,
        request: AssetFromArtifactRequest,
        request_key: str | None = None,
    ) -> Asset:
        """Use the same adoption rules for internal callers that need the card."""
        receipt = await self.create_with_receipt(
            project_id=project_id, actor=actor, request=request, request_key=request_key,
        )
        asset = await self._session.get(Asset, receipt.asset_id)
        assert asset is not None
        return asset

    async def create_with_receipt(
        self,
        *,
        project_id: UUID,
        actor: User,
        request: AssetFromArtifactRequest,
        request_key: str | None = None,
        public_display: PublicDisplay | None = None,
        eligibility_fingerprint: str | None = None,
    ) -> AssetAdoptionReceipt:
        """Create and adopt one original artifact, preserving its first receipt."""
        from app.assets.public_assets import (
            PublicAssetService,
            require_adoption_display,
            validate_display,
        )
        from app.assets.version_service import AssetVersionService

        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor
        )
        # Serialize same-key/name creation before the read-and-insert window.
        await self._session.scalar(
            select(Project.id).where(Project.id == project_id).with_for_update()
        )
        if (request.target_asset_id is None) != (request.expected_asset_version is None) or (
            request.expected_asset_version is not None and request.expected_asset_version < 1
        ):
            raise ValidationAppError(
                "目标素材与预期版本必须一起指定",
                details={"code": "ASSET_ADOPTION_TARGET_REQUIRED"},
            )
        canonical = validate_display(public_display) if public_display is not None else None
        request_hash = asset_creation_request_hash(
            artifact_id=request.artifact_id,
            kind=request.kind,
            name=request.name,
            description=request.description,
            reference_role=request.reference_role,
            metadata=request.metadata,
            public_display=canonical,
            eligibility_fingerprint=eligibility_fingerprint,
            target_asset_id=request.target_asset_id,
            expected_asset_version=request.expected_asset_version,
        )
        key = request_key.strip() if request_key is not None else None
        if key is not None and not 1 <= len(key) <= 160:
            raise ValidationAppError("Idempotency-Key must contain 1 to 160 characters")
        if request.target_asset_id is not None and key is None:
            raise ValidationAppError("采用到既有素材需要原请求键")
        adoption_key = (
            "adopt:" + hashlib.sha256(f"from-artifact:{project_id}:{key}".encode()).hexdigest()
            if key is not None else None
        )

        if key is not None and adoption_key is not None:
            replay = await self._replay_adoption(
                project_id=project_id, key=key, adoption_key=adoption_key,
                request=request, request_hash=request_hash,
            )
            if replay is not None:
                return replay

        artifact = await self._load_artifact(project_id=project_id, artifact_id=request.artifact_id)
        self._validate_kind_and_role(kind=request.kind, reference_role=request.reference_role)
        self._validate_artifact_kind(artifact=artifact, kind=request.kind)
        public_assets = PublicAssetService(self._session, actor=actor)
        eligibility = await public_assets.adoption_eligibility(project_id, artifact_id=artifact.id)
        require_adoption_display(
            eligibility, public_display, eligibility_fingerprint=eligibility_fingerprint,
        )
        if public_display is not None and adoption_key is None:
            raise ValidationAppError("确认生成素材需要原请求键")

        metadata_json = dict(request.metadata or {})
        versions = AssetVersionService(self._session)
        if request.target_asset_id is None:
            asset = await self._new_asset(
                project_id, request, key=key, request_hash=request_hash,
            )
            next_revision = 1
            publication_base, link_base = None, None
        else:
            asset = await self._lock_target_asset(project_id, request)
            publication_base, link_base = await versions.version_base(asset, actor)
            next_revision = asset.version + 1
            asset.version = next_revision
            asset.status = "active"
        version = AssetVersion(
            project_id=project_id,
            asset_id=asset.id,
            version_number=next_revision,
            kind=request.kind,
            name=request.name,
            description=request.description,
            metadata_json=metadata_json,
            status="candidate",
            created_by=actor.id,
            base_publication_id=publication_base,
            base_public_asset_link_id=link_base,
            adoption_request_key=adoption_key,
            adoption_request_hash=request_hash if adoption_key else None,
            adopted_asset_revision=next_revision if adoption_key else None,
        )
        self._session.add(version)
        await self._session.flush()
        self._session.add(
            AssetVersionReference(
                project_id=project_id,
                asset_version_id=version.id,
                artifact_id=artifact.id,
                reference_role=request.reference_role,
                label=request.name,
                sort_order=0,
                metadata_json={},
            )
        )
        await versions.set_formal_version(asset, version, actor=actor)
        await self._session.flush()
        publication_id: UUID | None = None
        if public_display is not None:
            published = await public_assets.publish(version.id, display=public_display)
            publication_id = published.id
        receipt = AssetAdoptionReceipt(
            asset_id=asset.id,
            asset_version_id=version.id,
            accepted_asset_revision=asset.version,
            publication_id=publication_id,
            created=True,
        )
        await emit_adoption(self._session, project_id=project_id, actor=actor, receipt=receipt)
        return receipt

    async def _replay_adoption(
        self, *, project_id: UUID, key: str, adoption_key: str,
        request: AssetFromArtifactRequest, request_hash: str,
    ) -> AssetAdoptionReceipt | None:
        version = await self._session.scalar(select(AssetVersion).where(
            AssetVersion.project_id == project_id,
            AssetVersion.adoption_request_key == adoption_key,
        ))
        if version is not None:
            if version.adoption_request_hash != request_hash:
                raise ConflictError(
                    "此采用请求键已绑定其他决定",
                    details={"code": "ASSET_CREATION_REQUEST_REUSED"},
                )
            return await read_adoption_receipt(self._session, version)

        existing = await self._by_request_key(project_id=project_id, request_key=key)
        if existing is None:
            return None
        original_format_hash = asset_creation_request_hash(
            artifact_id=request.artifact_id, kind=request.kind, name=request.name,
            description=request.description, reference_role=request.reference_role,
            metadata=request.metadata,
        )
        if request.target_asset_id is None and existing.creation_request_hash in (
            request_hash, original_format_hash,
        ):
            raise ConflictError(
                "该历史素材缺少首次采用回执",
                details={"code": "ASSET_ADOPTION_RECEIPT_UNAVAILABLE"},
            )
        raise ConflictError(
            "此采用请求键已绑定其他决定",
            details={"code": "ASSET_CREATION_REQUEST_REUSED", "asset_id": str(existing.id)},
        )

    async def _new_asset(
        self, project_id: UUID, request: AssetFromArtifactRequest, *,
        key: str | None, request_hash: str,
    ) -> Asset:
        duplicate_id = await self._session.scalar(select(Asset.id).where(
            Asset.project_id == project_id, Asset.kind == request.kind, Asset.name == request.name,
        ))
        if duplicate_id is not None:
            raise ConflictError(
                "an asset with this kind and name already exists",
                details={"code": "ASSET_NAME_TAKEN", "asset_id": str(duplicate_id)},
            )
        asset = Asset(
            project_id=project_id, kind=request.kind, name=request.name,
            description=request.description, metadata_json=dict(request.metadata or {}),
            status="active", version=1, creation_request_key=key,
            creation_request_hash=request_hash if key is not None else None,
        )
        self._session.add(asset)
        await self._session.flush()
        return asset

    async def _lock_target_asset(
        self, project_id: UUID, request: AssetFromArtifactRequest,
    ) -> Asset:
        asset = await self._session.scalar(select(Asset).where(
            Asset.project_id == project_id, Asset.id == request.target_asset_id,
        ).with_for_update().execution_options(populate_existing=True))
        if asset is None:
            raise NotFoundError("asset not found")
        if asset.version != request.expected_asset_version:
            raise ConflictError(
                "素材版本已变化，请刷新后重新确认",
                details={"code": "ASSET_STALE_VERSION", "version": asset.version},
            )
        if asset.kind != request.kind or asset.name != request.name or asset.status == "recycled":
            raise ValidationAppError(
                "采用请求须匹配当前素材类别和名称",
                details={"code": "ASSET_ADOPTION_TARGET_MISMATCH"},
            )
        return asset

    async def _by_request_key(self, *, project_id: UUID, request_key: str) -> Asset | None:
        return (
            await self._session.execute(
                select(Asset).where(
                    Asset.project_id == project_id,
                    Asset.creation_request_key == request_key,
                )
            )
        ).scalar_one_or_none()

    async def _load_artifact(self, *, project_id: UUID, artifact_id: UUID) -> Artifact:
        artifact = (
            await self._session.execute(
                select(Artifact).where(
                    Artifact.id == artifact_id, Artifact.project_id == project_id
                )
            )
        ).scalar_one_or_none()
        if artifact is None:
            raise NotFoundError("artifact not found")
        if artifact.deleted_at is not None:
            raise ValidationAppError(
                "artifact was deleted and cannot become an asset",
                details={"code": "ARTIFACT_DELETED"},
            )
        if artifact.storage_state not in _USABLE_STORAGE_STATES:
            raise ValidationAppError(
                f"artifact is not stored yet (storage_state={artifact.storage_state})",
                details={"code": "ARTIFACT_NOT_STORED"},
            )
        return artifact

    def _validate_kind_and_role(self, *, kind: str, reference_role: str) -> None:
        roles = _CANONICAL_KIND_ROLES.get(kind)
        if roles is None:
            # Kinds outside the canonical table (for example "prop") keep their
            # existing freedom; the artifact-type check below is the real guard.
            if reference_role not in _GENERIC_ROLES:
                raise ValidationAppError(
                    f"reference role {reference_role} needs an asset kind with a "
                    "canonical role table",
                    details={
                        "code": "ASSET_REFERENCE_ROLE_UNSUPPORTED",
                        "kind": kind,
                        "supported": sorted(_GENERIC_ROLES),
                    },
                )
            return
        if reference_role not in roles:
            raise ValidationAppError(
                f"reference role {reference_role} does not apply to a {kind} asset",
                details={
                    "code": "ASSET_REFERENCE_ROLE_UNSUPPORTED",
                    "kind": kind,
                    "supported": sorted(roles),
                },
            )

    def _validate_artifact_kind(self, *, artifact: Artifact, kind: str) -> None:
        expected = ARTIFACT_KIND_MATCH.get(kind)
        if expected is None:
            # Unknown asset kind: any stored artifact type is acceptable.
            return
        if artifact.artifact_type in expected or artifact.artifact_type == _OTHER:
            return
        raise ValidationAppError(
            f"artifact type {artifact.artifact_type} cannot become a {kind} asset",
            details={
                "code": "ARTIFACT_KIND_MISMATCH",
                "artifact_type": artifact.artifact_type,
                "expected": sorted(expected),
            },
        )
