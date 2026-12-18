"""Read the saved tail used by an approved formal first + last frame plan."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.contracts.egress_preview import EgressPreview
from app.contracts.production_film import (
    CompleteFilmSavedLastFrame,
    CompleteFilmSavedLastFrameProof,
)
from app.contracts.shot_reference import ShotReferenceIntent
from app.execution.models import Artifact
from app.production.execution_plan import read_planned_private_tail
from app.production.media_egress import media_egress_preview
from app.production.shot_reference_bindings import ShotReferenceService
from app.shared.errors import ConflictError, ValidationAppError


def _last_frame_unavailable() -> ValidationAppError:
    return ValidationAppError(
        "首尾帧视频需要同一镜头的一张已保存尾帧。请先采用故事、为该镜头保存一张"
        "可用于视频制作的项目尾帧，再重新确认方案。",
        details={"code": "COMPLETE_FILM_LAST_FRAME_NOT_READY"},
    )


async def freeze_film_last_frame(
    session: AsyncSession, *, project: Project, actor_id: UUID, shot_id: UUID | None,
    selection: CompleteFilmSavedLastFrame,
) -> CompleteFilmSavedLastFrameProof:
    actor = await session.get(User, actor_id)
    if actor is None or shot_id is None:
        raise _last_frame_unavailable()
    result = await ShotReferenceService(session).saved_video_last_frame(
        project_id=project.id, shot_id=shot_id, actor=actor, lock=True,
    )
    if result is None:
        raise _last_frame_unavailable()
    binding, resolved = result
    mode = binding.resolution_mode
    if (
        binding.id != selection.binding_id or binding.version != selection.binding_version
        or mode not in {"direct_artifact", "current_formal", "pinned_version"}
        or resolved.source != mode
    ):
        raise _last_frame_unavailable()
    artifact = await session.scalar(select(Artifact).where(
        Artifact.id == resolved.artifact_id, Artifact.project_id == project.id,
        Artifact.artifact_type == "image", Artifact.content_hash == resolved.fingerprint,
        Artifact.mime_type == resolved.mime_type, Artifact.storage_state == "available",
        Artifact.deleted_at.is_(None),
    ).with_for_update(read=True).execution_options(populate_existing=True))
    if artifact is None:
        raise _last_frame_unavailable()
    identity = {}
    if mode == "direct_artifact":
        # A direct artifact has no formal asset membership to attest.
        if binding.asset_id is not None or resolved.asset_version_id is not None:
            raise _last_frame_unavailable()
    else:
        row = (await session.execute(
            select(Asset, AssetVersion, AssetVersionReference)
            .join(AssetVersion, AssetVersion.asset_id == Asset.id)
            .join(AssetVersionReference, AssetVersionReference.asset_version_id == AssetVersion.id)
            .where(
                Asset.project_id == project.id, Asset.status != "recycled",
                Asset.allow_ai.is_(True),
                AssetVersion.project_id == project.id, AssetVersion.id == resolved.asset_version_id,
                AssetVersion.status == "formal", AssetVersionReference.project_id == project.id,
                AssetVersionReference.artifact_id == artifact.id,
            )
            .with_for_update(read=True, of=(Asset, AssetVersion, AssetVersionReference))
            .execution_options(populate_existing=True)
        )).one_or_none()
        if row is None:
            raise _last_frame_unavailable()
        asset, version, member = row
        if (
            binding.asset_id is not None and binding.asset_id != asset.id
            or mode == "current_formal" and asset.current_version_id != version.id
            or mode == "pinned_version" and binding.asset_version_id != version.id
        ):
            raise _last_frame_unavailable()
        identity = {
            "asset_id": asset.id,
            "asset_version_id": version.id,
            "asset_version_number": version.version_number,
            "asset_version_reference_id": member.id,
            "asset_ai_permission_revision": asset.ai_permission_revision,
        }
    return CompleteFilmSavedLastFrameProof.model_validate({
        "selection": selection, "shot_id": shot_id, "binding_owner_id": binding.created_by,
        "stage": binding.stage, "resolution_mode": mode, "artifact_id": artifact.id,
        "fingerprint": artifact.content_hash, "mime_type": artifact.mime_type,
        "label": resolved.label or "已保存尾帧", **identity,
    })


def film_last_frame_intent(proof: CompleteFilmSavedLastFrameProof) -> ShotReferenceIntent:
    return ShotReferenceIntent(
        binding_id=proof.selection.binding_id, purpose="last_frame", artifact_id=proof.artifact_id,
        asset_version_id=proof.asset_version_id, resolution_mode=proof.resolution_mode,
        mime_type=proof.mime_type, fingerprint=proof.fingerprint,
    )


async def film_pair_egress_preview(
    session: AsyncSession, *, project: Project, binding_id: UUID,
    tail: CompleteFilmSavedLastFrameProof,
) -> EgressPreview:
    preview = await media_egress_preview(
        session, project=project, binding_id=binding_id, purpose="video_generation",
        artifact_ids=[tail.artifact_id], lock=True,
    )
    # The first frame has its own adoption gate. Only the already known tail
    # contributes to the preview's source grant fingerprint, not a placeholder.
    return preview.model_copy(update={
        "payload_summary": preview.payload_summary.model_copy(update={"reference_count": 2}),
    })


async def require_frozen_film_last_frame(
    session: AsyncSession, *, project: Project, actor_id: UUID, shot_id: UUID,
    model_binding_id: UUID, expected: CompleteFilmSavedLastFrameProof, egress: EgressPreview,
) -> None:
    if shot_id != expected.shot_id or await freeze_film_last_frame(
        session, project=project, actor_id=actor_id, shot_id=shot_id, selection=expected.selection,
    ) != expected or await film_pair_egress_preview(
        session, project=project, binding_id=model_binding_id, tail=expected,
    ) != egress:
        raise ConflictError(
            "尾帧的保存版本、制作许可或模型接收方已变化，请重新确认。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )


def matches_film_last_frame(workbench: object, expected: CompleteFilmSavedLastFrameProof) -> bool:
    ref = read_planned_private_tail(workbench)
    return (
        ref is not None
        and ref.binding_id == expected.selection.binding_id
        and ref.resolution_mode == expected.resolution_mode
        and ref.asset_version_id == expected.asset_version_id
        and ref.artifact_id == expected.artifact_id
        and ref.fingerprint == expected.fingerprint
        and ref.mime_type == expected.mime_type
    )
