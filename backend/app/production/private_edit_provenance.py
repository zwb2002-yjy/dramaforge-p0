"""Freeze and carry same-project edit-source permissions through local export."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.from_artifact_service import MediaSource
from app.assets.source_use_models import ArtifactSourceUse
from app.contracts.production_film import FORMAL_FILM_REUSE, FilmFormalSelection
from app.editing.timeline_schema import (
    PrivateRenderInput,
    formal_render_input,
    resolve_private_render_input,
)
from app.execution.models import Artifact, NodeRun
from app.production.film_formal_reuse import observe_formal_film_source
from app.shared.errors import ValidationAppError


class PrivateRenderGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection: PrivateRenderInput
    source_revisions: dict[UUID, UUID]
    formal_shot: FilmFormalSelection | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @property
    def input_role(self) -> str:
        return f"edit_{self.selection.media_kind}:{self.selection.clip_index}"

def _denied() -> ValidationAppError:
    return ValidationAppError(
        "剪辑素材的冻结来源用途已变化", details={"code": "RENDER_INPUT_SOURCE_CHANGED"},
    )


async def freeze_private_render_grants(
    session: AsyncSession, project_id: UUID, inputs: list[PrivateRenderInput],
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for item in inputs:
        media = await resolve_private_render_input(session, project_id, item)
        result.append(PrivateRenderGrant(
            selection=item, source_revisions=media.revisions,
        ).model_dump(mode="json"))
    return result


def private_grants(value: object) -> list[PrivateRenderGrant]:
    if not isinstance(value, list):
        raise _denied()
    try:
        grants = [PrivateRenderGrant.model_validate(item) for item in value]
    except ValidationError as exc:
        raise _denied() from exc
    if len({item.input_role for item in grants}) != len(grants):
        raise _denied()
    return grants


def approved_formal_reuse_grants(
    timeline: dict[str, object],
) -> tuple[PrivateRenderGrant, ...]:
    """Extract only the official clip observations recorded in the approved plan."""
    clips = timeline.get("clips")
    if not isinstance(clips, list):
        raise _denied()
    grants = []
    for index, clip in enumerate(clips):
        if not isinstance(clip, dict) or not isinstance(
            saved := clip.get("selection_snapshot"), dict,
        ):
            continue
        if FORMAL_FILM_REUSE not in saved:
            continue
        try:
            grant = PrivateRenderGrant.model_validate({
                "selection": formal_render_input(clip, index),
                "formal_shot": saved[FORMAL_FILM_REUSE],
                "source_revisions": saved["source_revisions"],
            })
        except (KeyError, ValidationError) as exc:
            raise _denied() from exc
        if grant.formal_shot is None:
            raise _denied()
        grants.append(grant)
    return tuple(grants)


def require_saved_formal_reuse(
    document: dict[str, object], episode_id: UUID | None,
    grants: list[PrivateRenderGrant],
) -> None:
    """Match frozen grants against the actual Save, not client-supplied metadata."""
    clips = document.get("clips")
    if not isinstance(clips, list):
        raise _denied()
    for grant in grants:
        proof = grant.formal_shot
        index = grant.selection.clip_index
        if (
            proof is None or proof.episode_id != episode_id or index >= len(clips)
            or not isinstance(clip := clips[index], dict)
            or formal_render_input(clip, index) != grant.selection
        ):
            raise _denied()


async def check_private_render_grants(
    session: AsyncSession, project_id: UUID, grants: list[PrivateRenderGrant],
) -> dict[UUID, MediaSource]:
    media: dict[UUID, MediaSource] = {}
    # Source-use and human-review mutations take the same project's write lock.
    # Protect the recheck and delivery commit; do not hold it while rendering.
    if any(grant.formal_shot is not None for grant in grants) and await session.scalar(
        select(Project.id).where(Project.id == project_id).with_for_update(read=True),
    ) is None:
        raise _denied()
    for grant in grants:
        item = grant.selection
        if proof := grant.formal_shot:
            current, artifact = await observe_formal_film_source(
                session, project_id=project_id, episode_id=proof.episode_id,
                source=item.source, lock=True,
            )
            if (
                current.selection != proof or current.artifact_hash != item.artifact_hash
                or artifact.id != item.artifact_id or artifact.artifact_type != item.media_kind
                or current.source_revisions != grant.source_revisions
            ):
                raise _denied()
        else:
            checked = await resolve_private_render_input(session, project_id, item)
            if checked.revisions != grant.source_revisions:
                raise _denied()
            artifact = checked.artifact
        media[artifact.id] = artifact
    return media


def _expected_edges(grants: list[PrivateRenderGrant]) -> dict[tuple[str, UUID], UUID]:
    return {
        (grant.input_role, subject): revision
        for grant in grants for subject, revision in grant.source_revisions.items()
    }


async def complete_private_render_grants(
    session: AsyncSession, run: NodeRun, artifact: Artifact,
) -> None:
    """Copy authorized source edges on MP4 success without rewriting an older producer."""
    grants = private_grants((run.input_snapshot or {}).get("private_source_grants", []))
    if not grants:
        return
    if artifact.project_id != run.project_id:
        raise _denied()
    await check_private_render_grants(session, run.project_id, grants)
    edges = _expected_edges(grants)
    if artifact.produced_by_run_id != run.id:
        producer = await session.scalar(select(NodeRun).where(
            NodeRun.id == artifact.produced_by_run_id, NodeRun.project_id == run.project_id,
        ))
        if producer is None:
            raise _denied()
        original = private_grants((producer.input_snapshot or {}).get("private_source_grants", []))
        if [item.selection for item in original] != [item.selection for item in grants]:
            raise _denied()
        stored = list(await session.scalars(select(ArtifactSourceUse).where(
            ArtifactSourceUse.project_id == run.project_id,
            ArtifactSourceUse.artifact_id == artifact.id,
            ArtifactSourceUse.source_access_kind == "private",
            ArtifactSourceUse.input_role.not_like("context:%"),
        )))
        actual = {
            (edge.input_role, edge.source_subject_id): edge.source_revision_id
            for edge in stored if edge.consumer_node_run_id == producer.id and not edge.access_basis
        }
        if actual != _expected_edges(original) or len(actual) != len(stored):
            raise _denied()
        return
    for (role, subject), revision in edges.items():
        session.add(ArtifactSourceUse(
            project_id=run.project_id, artifact_id=artifact.id,
            source_subject_id=subject, source_project_id=run.project_id,
            source_revision_id=revision, input_role=role, consumer_node_run_id=run.id,
            source_access_kind="private",
        ))
    await session.flush()
