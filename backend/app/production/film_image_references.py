"""Freeze or re-check only exact, adopted project images for film generation."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.from_artifact_service import read_adopted_media_member
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.contracts.production_film import (
    CompleteFilmImageReference,
    CompleteFilmPinnedImageReference,
)
from app.contracts.shot_reference import ShotReferenceIntent
from app.shared.errors import ConflictError, ValidationAppError


def _reference_unavailable() -> ValidationAppError:
    return ValidationAppError(
        "参考图必须是本项目仍允许用于制作的已采用角色或场景版本。",
        details={"code": "COMPLETE_FILM_REFERENCE_UNAVAILABLE"},
    )


def film_image_reference_intents(
    pinned: tuple[CompleteFilmPinnedImageReference, ...],
) -> list[ShotReferenceIntent]:
    return [
        ShotReferenceIntent(
            purpose=ref.source.purpose,
            asset_version_id=ref.source.asset_version_id,
            artifact_id=ref.artifact_id,
            resolution_mode="pinned_version",
            fingerprint=ref.fingerprint,
            mime_type=ref.mime_type,
        )
        for ref in pinned
    ]


async def freeze_film_image_references(
    session: AsyncSession,
    *,
    project: Project,
    actor_id: UUID,
    inputs: tuple[CompleteFilmImageReference, ...],
) -> tuple[CompleteFilmPinnedImageReference, ...]:
    if not inputs:
        return ()
    from app.production.workbench_execution import WorkbenchExecutionService

    member_ids = {image.asset_version_reference_id for image in inputs}
    members = {
        member.id: (asset, version_number, member)
        for asset, version_number, member in (await session.execute(
            select(Asset, AssetVersion.version_number, AssetVersionReference)
            .join(AssetVersion, AssetVersion.id == Asset.current_version_id)
            .join(AssetVersionReference, AssetVersionReference.asset_version_id == AssetVersion.id)
            .where(
                AssetVersionReference.project_id == project.id,
                AssetVersionReference.id.in_(member_ids),
                AssetVersion.project_id == project.id,
                AssetVersion.asset_id == Asset.id,
                AssetVersion.status == "formal",
                Asset.project_id == project.id,
                Asset.id.in_({image.asset_id for image in inputs}),
                Asset.status != "recycled",
                Asset.allow_ai.is_(True),
            )
            .order_by(Asset.id)
            .with_for_update(read=True, of=Asset)
            .execution_options(populate_existing=True)
        )).all()
    }
    identity_roles: dict[tuple[UUID, UUID], set[str]] = {}
    for ref in inputs:
        found = members.get(ref.asset_version_reference_id)
        if ref.purpose == "identity" and found is not None:
            identity_roles.setdefault((ref.asset_id, ref.asset_version_id), set()).add(
                found[2].reference_role
            )
    pinned = []
    seen: set[UUID] = set()
    outfit_targets: set[tuple[UUID, UUID]] = set()
    for image in inputs:
        found = members.get(image.asset_version_reference_id)
        if found is None:
            raise _reference_unavailable()
        asset, version_number, member = found
        if (
            asset.id != image.asset_id or asset.current_version_id != image.asset_version_id
            or asset.kind != ("scene" if image.purpose == "generic_reference" else "character")
        ):
            raise _reference_unavailable()
        if image.purpose == "clothing":
            target = (image.asset_id, image.asset_version_id)
            if (
                member.reference_role != "outfit" or target not in identity_roles
                or "outfit" in identity_roles[target] or target in outfit_targets
            ):
                raise ValidationAppError(
                    "每个角色仅选一张本版本的服装图，并同时选择同版本的角色参考图。",
                    details={"code": "COMPLETE_FILM_CLOTHING_REFERENCE_INVALID"},
                )
            outfit_targets.add(target)
        try:
            media = await read_adopted_media_member(
                session, project_id=project.id, reference_id=image.asset_version_reference_id,
                media_kinds=("image",), asset_id=asset.id, version_id=image.asset_version_id,
                saved_artifact_id=None, saved_hash=None,
            )
        except ValidationAppError as exc:
            raise _reference_unavailable() from exc
        if media.id in seen:
            raise ValidationAppError(
                "不能向同一生成重复发送同一份参考图。",
                details={"code": "COMPLETE_FILM_REFERENCE_DUPLICATE"},
            )
        seen.add(media.id)
        pinned.append(CompleteFilmPinnedImageReference(
            source=image, artifact_id=media.id, fingerprint=media.content_hash,
            mime_type=media.mime_type, display_name=asset.name,
            member_label=member.label, asset_version_number=version_number,
            asset_ai_permission_revision=asset.ai_permission_revision,
        ))

    ordered = await WorkbenchExecutionService(
        session, user_id=actor_id,
    ).hydrate_planned_private_references(
        project=project, references=film_image_reference_intents(tuple(pinned)),
    )
    by_artifact = {item.artifact_id: item for item in pinned}
    ordered_pins = []
    for intent in ordered:
        item = by_artifact.get(intent.artifact_id) if intent.artifact_id is not None else None
        if item is None or (
            intent.asset_version_id != item.source.asset_version_id
            or intent.fingerprint != item.fingerprint or intent.mime_type != item.mime_type
        ):
            raise _reference_unavailable()
        ordered_pins.append(item)
    if len(ordered_pins) != len(inputs):
        raise _reference_unavailable()
    return tuple(ordered_pins)


async def require_frozen_film_image_references(
    session: AsyncSession, *, project: Project, actor_id: UUID,
    expected: tuple[CompleteFilmPinnedImageReference, ...],
) -> None:
    current = await freeze_film_image_references(
        session, project=project, actor_id=actor_id,
        inputs=tuple(ref.source for ref in expected),
    )
    if current != expected:
        raise ConflictError(
            "参考图的版本、用途或发送顺序已改变，请重新确认。",
            details={"code": "COMPLETE_FILM_PLAN_STALE"},
        )


def matches_film_image_references(
    workbench: object, expected: tuple[CompleteFilmPinnedImageReference, ...],
) -> bool:
    if not isinstance(workbench, dict) or workbench.get("ui_mode_id") != "omni_reference":
        return False
    planned = workbench.get("planned_references")
    if not isinstance(planned, list) or len(planned) != len(expected):
        return False
    return all(
        isinstance(actual, dict)
        and actual.get("purpose") == ref.source.purpose
        and actual.get("asset_version_id") == str(ref.source.asset_version_id)
        and actual.get("artifact_id") == str(ref.artifact_id)
        and actual.get("fingerprint") == ref.fingerprint
        and actual.get("mime_type") == ref.mime_type
        and actual.get("role") == "reference_image"
        and actual.get("delivery") == "exact"
        and actual.get("resolution_mode") == "pinned_version"
        and actual.get("binding_id") is None
        for actual, ref in zip(planned, expected, strict=True)
    )
