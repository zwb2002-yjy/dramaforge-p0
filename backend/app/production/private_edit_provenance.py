"""Freeze and carry same-project edit-source permissions through local export."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.from_artifact_service import MediaSource
from app.assets.source_use_models import ArtifactSourceUse
from app.editing.timeline_schema import PrivateRenderInput, resolve_private_render_input
from app.execution.models import Artifact, NodeRun
from app.shared.errors import ValidationAppError


class PrivateRenderGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection: PrivateRenderInput
    source_revisions: dict[UUID, UUID]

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


async def check_private_render_grants(
    session: AsyncSession, project_id: UUID, grants: list[PrivateRenderGrant],
) -> dict[UUID, MediaSource]:
    media: dict[UUID, MediaSource] = {}
    for grant in grants:
        checked = await resolve_private_render_input(session, project_id, grant.selection)
        if checked.revisions != grant.source_revisions:
            raise _denied()
        media[checked.artifact.id] = checked.artifact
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
