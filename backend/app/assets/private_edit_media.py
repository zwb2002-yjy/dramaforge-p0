"""Project-local adopted media and the current private source-use basis."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlencode
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import (
    MediaSource,
    list_adopted_media_members,
    read_adopted_media_member,
    read_media_origin_snapshots,
    read_verified_production_sources,
    verified_native_edit_media,
)
from app.assets.render_lineage import context_origins_available, render_origins_available
from app.assets.source_use_models import ArtifactSourceUse, SourceUseRevision, SourceUseSubject
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import has_external_context

EditMediaKind = Literal["image", "video", "audio"]
EditUsePurpose = Literal["creation", "export"]
_MAX_SOURCE_DEPTH = 32


class EditAssetSourceRead(BaseModel):
    asset_id: UUID
    asset_name: str
    asset_version_id: UUID
    version_number: int
    asset_version_reference_id: UUID
    label: str
    media_kind: EditMediaKind
    duration_seconds: float | None
    artifact_id: UUID
    preview_url: str


class EditAssetSourcePage(BaseModel):
    items: list[EditAssetSourceRead]
    next_cursor: UUID | None


@dataclass(frozen=True)
class PrivateEditMedia:
    artifact: MediaSource
    revisions: dict[UUID, UUID]


def edit_media_url(
    project_id: UUID,
    artifact_id: UUID,
    content_hash: str,
    *,
    reference_id: UUID | None = None,
    edit_session_id: UUID | None = None,
    clip_id: str | None = None,
    audio: bool = False,
) -> str:
    query = {"edit_content_hash": content_hash}
    if reference_id is not None:
        query["edit_asset_version_reference_id"] = str(reference_id)
    if edit_session_id is not None and clip_id is not None:
        query.update(edit_session_id=str(edit_session_id), edit_clip_id=clip_id)
        if audio:
            query["edit_audio"] = "true"
    return f"/api/v1/projects/{project_id}/artifacts/{artifact_id}/content?{urlencode(query)}"


async def list_private_edit_media(
    session: AsyncSession,
    project_id: UUID,
    *,
    slot: Literal["visual", "audio"] | None,
    limit: int,
    cursor: UUID | None,
) -> EditAssetSourcePage:
    rows = await list_adopted_media_members(
        session, project_id, slot=slot, limit=limit + 1, cursor=cursor,
    )
    page = rows[:limit]
    next_cursor = page[-1].reference_id if len(rows) > limit else None
    result: list[EditAssetSourceRead] = []
    for member in page:
        artifact = member.media
        try:
            await private_source_revisions(session, project_id, artifact.id, purpose="creation")
        except ValidationAppError:
            continue
        result.append(EditAssetSourceRead(
            asset_id=member.asset_id,
            asset_name=member.asset_name,
            asset_version_id=member.version_id,
            version_number=member.version_number,
            asset_version_reference_id=member.reference_id,
            label=member.label,
            media_kind=cast(EditMediaKind, artifact.artifact_type),
            duration_seconds=artifact.duration_seconds,
            artifact_id=artifact.id,
            preview_url=edit_media_url(
                project_id, artifact.id, artifact.content_hash, reference_id=member.reference_id,
            ),
        ))
    return EditAssetSourcePage(items=result, next_cursor=next_cursor)


async def read_private_edit_media(
    session: AsyncSession,
    *,
    project_id: UUID,
    reference_id: UUID | None,
    media_kinds: tuple[str, ...],
    purpose: EditUsePurpose,
    asset_id: UUID | None = None,
    version_id: UUID | None = None,
    saved_artifact_id: UUID | None = None,
    saved_hash: str | None = None,
) -> PrivateEditMedia:
    """Read one exact local member; historical versions require server-owned evidence."""
    artifact = await read_adopted_media_member(
        session, project_id=project_id, reference_id=reference_id, media_kinds=media_kinds,
        asset_id=asset_id, version_id=version_id,
        saved_artifact_id=saved_artifact_id, saved_hash=saved_hash,
    )
    revisions = await private_source_revisions(session, project_id, artifact.id, purpose=purpose)
    return PrivateEditMedia(artifact, revisions)


async def private_source_revisions(
    session: AsyncSession, project_id: UUID, artifact_id: UUID, *, purpose: EditUsePurpose,
    require_creation: bool = False, require_native_source_basis: bool = False,
) -> dict[UUID, UUID]:
    """Recheck the local origin and return only consumer-project declarations."""
    def denied() -> ValidationAppError:
        return ValidationAppError(
            "素材的当前来源用途或引用范围不允许本次剪辑",
            details={"code": "SOURCE_USE_BLOCKED"},
        )

    required_uses = {purpose, "creation"} if require_creation else {purpose}
    revisions: dict[UUID, UUID] = {}
    visited: set[UUID] = set()
    graph: dict[UUID, set[UUID]] = {}
    frontier = {artifact_id}
    for _ in range(_MAX_SOURCE_DEPTH + 1):
        if not frontier:
            break
        visited.update(frontier)
        if len(visited) > 1024:
            raise denied()
        uses = list(await session.scalars(select(ArtifactSourceUse).where(
            ArtifactSourceUse.project_id == project_id, ArtifactSourceUse.artifact_id.in_(frontier),
        ).limit(1025)))
        if len(uses) > 1024:
            raise denied()
        protected = [use for use in uses if use.source_access_kind != "private"]
        uses = [use for use in uses if use.source_access_kind == "private"]
        if any(use.source_project_id != project_id for use in uses) or any(
            use.source_access_kind not in {"public_asset", "published_knowledge"}
            or not use.input_role.startswith("context:") for use in protected
        ):
            raise denied()
        required = {use.source_subject_id for use in uses}
        rows = (await session.execute(
            select(SourceUseSubject, SourceUseRevision)
            .outerjoin(SourceUseRevision, (
                (SourceUseSubject.current_revision_id == SourceUseRevision.id)
                & (SourceUseSubject.id == SourceUseRevision.subject_id)
                & (SourceUseRevision.project_id == project_id)
            ))
            .where(
                SourceUseSubject.project_id == project_id,
                (SourceUseSubject.artifact_id.in_(frontier)) | SourceUseSubject.id.in_(required),
            )
            .execution_options(populate_existing=True)
            .limit(1025)
        )).all()
        if len(rows) > 1024 or required.difference(subject.id for subject, _ in rows):
            raise denied()
        subjects = {subject.id: subject for subject, _ in rows}
        for subject, revision in rows:
            if (
                revision is None or revision.state != "declared"
                or not required_uses.issubset(revision.allowed_uses)
            ):
                raise denied()
            revisions[subject.id] = revision.id
        originals = await read_media_origin_snapshots(session, project_id, frontier)
        if set(originals) != frontier:
            raise denied()
        derived = {use.artifact_id for use in protected}
        derived.update(
            artifact_id for artifact_id, (_, snapshot) in originals.items()
            if snapshot is not None and has_external_context(snapshot)
        )
        for derived_artifact in sorted(derived):
            if not await context_origins_available(
                session, project_id, derived_artifact,
                purposes=["creation", "export"] if purpose == "export" else ["creation"],
                lock=purpose == "export",
            ):
                raise denied()
        production_sources = await read_verified_production_sources(session, project_id, frontier)
        if set(production_sources) != frontier:
            raise denied()
        declared = {
            subject.artifact_id for subject in subjects.values() if subject.artifact_id in frontier
        }
        unproven = {key: value for key, value in originals.items() if key not in declared}
        if unproven and set(unproven) != await verified_native_edit_media(
            session, project_id, unproven, require_source_basis=require_native_source_basis,
        ):
            raise denied()
        dependencies = {
            media_id: set(production_sources[media_id]) for media_id in frontier
        }
        for edge in uses:
            parent = subjects[edge.source_subject_id].artifact_id
            if parent is not None:
                dependencies[edge.artifact_id].add(parent)
        for source_id, (run_id, snapshot) in originals.items():
            if run_id is None:
                continue
            if snapshot is None:
                raise denied()
            origin_edges = [
                edge for edge in uses
                if edge.artifact_id == source_id and edge.consumer_node_run_id == run_id
            ]
            try:
                frozen_edges, local_sources = _render_inputs(snapshot)
            except (TypeError, ValueError, KeyError) as exc:
                raise denied() from exc
            if not frozen_edges.issubset({
                (edge.input_role, edge.source_subject_id, edge.source_revision_id)
                for edge in origin_edges
            }):
                raise denied()
            dependencies[source_id].update(local_sources)
        graph.update(dependencies)
        frontier = {parent for parents in dependencies.values() for parent in parents} - visited
    if (
        frontier or len(revisions) > 1024 or not _bounded_private_graph(graph)
        or not await render_origins_available(session, project_id, artifact_id)
    ):
        raise denied()
    return revisions


def _bounded_private_graph(graph: dict[UUID, set[UUID]]) -> bool:
    """Check that all recorded parents exist and every origin path is finite and bounded."""
    incoming = dict.fromkeys(graph, 0)
    depth = dict.fromkeys(graph, 0)
    for parents in graph.values():
        for parent in parents:
            if parent not in incoming:
                return False
            incoming[parent] += 1
    ready = [media_id for media_id, count in incoming.items() if count == 0]
    checked = 0
    while ready:
        media_id = ready.pop()
        checked += 1
        for parent in graph[media_id]:
            depth[parent] = max(depth[parent], depth[media_id] + 1)
            if depth[parent] > _MAX_SOURCE_DEPTH:
                return False
            incoming[parent] -= 1
            if incoming[parent] == 0:
                ready.append(parent)
    return checked == len(graph)


def _render_inputs(
    snapshot: dict[str, Any],
) -> tuple[set[tuple[str, UUID, UUID]], set[UUID]]:
    """Require recorded edges from the existing private render authorization."""
    frozen = snapshot.get("private_source_grants", [])
    if not isinstance(frozen, list) or len(frozen) > 1024:
        raise ValueError("invalid original render sources")
    frozen_edges: set[tuple[str, UUID, UUID]] = set()
    local_sources: set[UUID] = set()
    for grant in frozen:
        item = grant["selection"]
        local_sources.add(UUID(item["artifact_id"]))
        role = f"edit_{item['media_kind']}:{item['clip_index']}"
        revisions = grant["source_revisions"]
        if not isinstance(revisions, dict):
            raise ValueError("invalid original source revisions")
        for subject, revision in revisions.items():
            frozen_edges.add((role, UUID(subject), UUID(revision)))
    return frozen_edges, local_sources
