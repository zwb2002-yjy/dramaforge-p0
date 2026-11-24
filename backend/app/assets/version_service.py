"""P2-01 AssetVersion lifecycle: candidate / formal / historical / rejected."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.from_artifact_service import (
    AssetAdoptionReceipt,
    emit_adoption,
    read_adoption_receipt,
)
from app.assets.models import Asset, AssetVersion
from app.assets.public_asset_models import (
    ProjectPublicAssetLink,
    PublicAssetPublication,
)
from app.assets.public_assets import (
    PublicAssetService,
    PublicDisplay,
    require_adoption_display,
    validate_display,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

ASSET_VERSION_STATUSES = ("candidate", "formal", "historical", "rejected")


@dataclass(frozen=True)
class CandidateReceipt:
    asset_id: UUID
    asset_version_id: UUID
    version_number: int
    created_asset_revision: int
    created: bool


class AssetVersionService:
    """Owns the immutable asset-version lifecycle.

    ``Asset.version`` is a monotonic version-number counter; the *current
    formal* is always ``Asset.current_version_id``. Promote is atomic: old
    formal -> historical, candidate -> formal, pointer update.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _lock_adoption_project(self, project_id: UUID, actor: User) -> None:
        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor,
        )
        await self._session.scalar(select(Project.id).where(
            Project.id == project_id,
        ).with_for_update())

    async def _get_asset(
        self, *, project_id: UUID, asset_id: UUID, actor: User, for_update: bool = False
    ) -> Asset:
        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor
        )
        query = select(Asset).where(
            Asset.id == asset_id, Asset.project_id == project_id
        )
        if for_update:
            query = query.with_for_update()
        asset = (
            await self._session.execute(query)
        ).scalar_one_or_none()
        if asset is None:
            raise NotFoundError("asset not found")
        return asset

    async def _get_version(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        version_id: UUID,
        actor: User,
        for_update: bool = False,
    ) -> AssetVersion:
        query = select(AssetVersion).where(
            AssetVersion.id == version_id,
            AssetVersion.project_id == project_id,
            AssetVersion.asset_id == asset_id,
        )
        if for_update:
            query = query.with_for_update()
        version = (
            await self._session.execute(query)
        ).scalar_one_or_none()
        if version is None:
            raise NotFoundError("asset version not found")
        return version

    async def create_candidate(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        actor: User,
        name: str | None = None,
        description: str | None = None,
        metadata_json: dict[str, object] | None = None,
    ) -> AssetVersion:
        asset = await self._get_asset(
            project_id=project_id, asset_id=asset_id, actor=actor, for_update=True
        )
        publication, link = await self.version_base(asset, actor)
        next_version = asset.version + 1
        asset.version = next_version
        version = AssetVersion(
            project_id=project_id,
            asset_id=asset_id,
            version_number=next_version,
            kind=asset.kind,
            name=name if name is not None else asset.name,
            description=description if description is not None else asset.description,
            metadata_json=(
                dict(metadata_json) if metadata_json is not None else dict(asset.metadata_json)
            ),
            status="candidate",
            base_publication_id=publication,
            base_public_asset_link_id=link,
            created_by=actor.id,
        )
        self._session.add(version)
        await self._session.flush()
        return version

    async def promote(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        version_id: UUID,
        actor: User,
    ) -> AssetVersion:
        """Atomically make the candidate the single current formal version."""
        await self._lock_adoption_project(project_id, actor)
        asset = await self._get_asset(
            project_id=project_id, asset_id=asset_id, actor=actor, for_update=True
        )
        candidate = await self._get_version(
            project_id=project_id,
            asset_id=asset_id,
            version_id=version_id,
            actor=actor,
            for_update=True,
        )
        eligibility = await PublicAssetService(self._session, actor=actor).adoption_eligibility(
            project_id, asset_version_id=version_id,
        )
        require_adoption_display(eligibility, None)
        await self.set_formal_version(asset, candidate, actor=actor)
        await self._session.flush()
        return candidate

    async def set_formal_version(
        self, asset: Asset, candidate: AssetVersion, *, actor: User,
    ) -> None:
        """Switch the formal pointer after the adoption caller has validated its decision."""
        if candidate.status != "candidate":
            raise ValidationAppError(
                "only candidate versions can be promoted",
                details={"status": candidate.status},
            )
        if candidate.base_public_asset_link_id:
            await self.public_base(
                project_id=asset.project_id,
                asset_kind=candidate.kind,
                actor=actor,
                link_id=candidate.base_public_asset_link_id,
            )
        # Demote any existing formal first so only one formal exists at a time.
        current_formal = (
            (
                await self._session.execute(
                    select(AssetVersion)
                    .where(
                        AssetVersion.asset_id == asset.id,
                        AssetVersion.project_id == asset.project_id,
                        AssetVersion.status == "formal",
                        AssetVersion.id != candidate.id,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for old in current_formal:
            old.status = "historical"
        candidate.status = "formal"
        asset.current_version_id = candidate.id

    async def version_base(
        self, asset: Asset, actor: User, link_id: UUID | None = None, *, kind: str | None = None
    ) -> tuple[UUID | None, UUID | None]:
        """Edits inherit the fixed source of the adopted version or first unadopted variant."""
        if link_id is None:
            prior = select(AssetVersion.base_public_asset_link_id).where(
                AssetVersion.asset_id == asset.id,
                AssetVersion.project_id == asset.project_id,
            )
            if asset.current_version_id:
                prior = prior.where(AssetVersion.id == asset.current_version_id)
            else:
                prior = prior.order_by(AssetVersion.version_number.asc()).limit(1)
            link_id = await self._session.scalar(prior)
        publication = await self.public_base(
            project_id=asset.project_id, asset_kind=kind or asset.kind, actor=actor, link_id=link_id
        )
        return publication, link_id

    async def public_base(
        self, *, project_id: UUID, asset_kind: str, actor: User, link_id: UUID | None
    ) -> UUID | None:
        if link_id is None:
            return None
        link = await self._session.scalar(
            select(ProjectPublicAssetLink)
            .where(
                ProjectPublicAssetLink.id == link_id,
                ProjectPublicAssetLink.project_id == project_id,
                ProjectPublicAssetLink.owner_user_id == actor.id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if link is None:
            raise ValidationAppError(
                "公共引用不属于当前项目", details={"code": "REFERENCE_PROJECT_MISMATCH"}
            )
        if link.detached_at is not None:
            raise ConflictError(
                "项目已解除此公共引用", details={"code": "REFERENCE_PUBLIC_LINK_DETACHED"}
            )
        publication = await self._session.scalar(
            select(PublicAssetPublication)
            .where(
                PublicAssetPublication.id == link.publication_id,
                PublicAssetPublication.owner_user_id == actor.id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if (
            publication is None
            or not (
                await PublicAssetService(self._session, actor=actor).read(publication.id)
            ).usable
        ):
            raise ConflictError(
                "此公共素材当前不可用于项目变体", details={"code": "PUBLIC_ASSET_NOT_AVAILABLE"}
            )
        if publication.kind != asset_kind:
            raise ValidationAppError(
                "项目变体类别必须与公共素材一致", details={"code": "ASSET_BASE_KIND_MISMATCH"}
            )
        return publication.id

    async def create_candidate_with_receipt(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        actor: User,
        expected_asset_version: int,
        request_key: str,
        request_hash: str,
        name: str | None = None,
        description: str | None = None,
        metadata_json: dict[str, object] | None = None,
        base_public_asset_link_id: UUID | None = None,
    ) -> CandidateReceipt:
        """Create one keyed candidate at the expected Asset revision."""
        if not 1 <= len(request_key) <= 160:
            raise ValidationAppError("Invalid candidate request key")
        asset = await self._get_asset(
            project_id=project_id, asset_id=asset_id, actor=actor, for_update=True
        )
        replay = await self._session.scalar(
            select(AssetVersion).where(
                AssetVersion.project_id == project_id,
                AssetVersion.asset_id == asset_id,
                AssetVersion.creation_request_key == request_key,
            )
        )
        if replay is not None:
            if (
                replay.creation_request_hash != request_hash
                or (name is not None and replay.name != name)
                or (description is not None and replay.description != description)
                or (metadata_json is not None and replay.metadata_json != metadata_json)
                or (
                    base_public_asset_link_id is not None
                    and replay.base_public_asset_link_id != base_public_asset_link_id
                )
            ):
                raise ConflictError(
                    "This candidate request key was already used with a different input",
                    details={
                        "code": "ASSET_CREATION_REQUEST_REUSED",
                        "asset_id": str(asset.id),
                        "asset_version_id": str(replay.id),
                    },
                )
            return CandidateReceipt(
                asset_id=asset.id,
                asset_version_id=replay.id,
                version_number=replay.version_number,
                created_asset_revision=replay.version_number,
                created=False,
            )
        if asset.version != expected_asset_version:
            raise ConflictError(
                "Asset version changed; reload before deciding",
                details={"code": "ASSET_STALE_VERSION", "version": asset.version},
            )
        base_publication_id, base_public_asset_link_id = await self.version_base(
            asset, actor, base_public_asset_link_id
        )
        next_version = asset.version + 1
        asset.version = next_version
        version = AssetVersion(
            project_id=project_id,
            asset_id=asset_id,
            version_number=next_version,
            kind=asset.kind,
            name=name if name is not None else asset.name,
            description=description if description is not None else asset.description,
            metadata_json=(
                dict(metadata_json) if metadata_json is not None else dict(asset.metadata_json)
            ),
            status="candidate",
            base_publication_id=base_publication_id,
            base_public_asset_link_id=base_public_asset_link_id,
            creation_request_key=request_key,
            creation_request_hash=request_hash,
            created_by=actor.id,
        )
        self._session.add(version)
        await self._session.flush()
        return CandidateReceipt(
            asset_id=asset.id,
            asset_version_id=version.id,
            version_number=version.version_number,
            created_asset_revision=asset.version,
            created=True,
        )

    async def promote_with_receipt(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        version_id: UUID,
        actor: User,
        expected_asset_version: int,
        request_key: str,
        public_display: PublicDisplay | None = None,
        eligibility_fingerprint: str | None = None,
    ) -> AssetAdoptionReceipt:
        """Promote one candidate as an explicit adoption decision with a replay receipt."""
        request_key = request_key.strip()
        if not 1 <= len(request_key) <= 160:
            raise ValidationAppError("Invalid adoption request key")
        await self._lock_adoption_project(project_id, actor)
        canonical = validate_display(public_display) if public_display is not None else None
        request_hash = hashlib.sha256(json.dumps(
            {
                "asset_id": str(asset_id),
                "asset_version_id": str(version_id),
                "expected_asset_version": expected_asset_version,
                "public_display": canonical,
                "eligibility_fingerprint": eligibility_fingerprint,
            },
            sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode()).hexdigest()
        asset = await self._get_asset(
            project_id=project_id, asset_id=asset_id, actor=actor, for_update=True
        )
        candidate = await self._get_version(
            project_id=project_id,
            asset_id=asset_id,
            version_id=version_id,
            actor=actor,
            for_update=True,
        )
        if candidate.adoption_request_key == request_key:
            if candidate.adoption_request_hash != request_hash:
                old_display_name = public_display.name if public_display is not None else ""
                previous_hash = hashlib.sha256(
                    f"promote:{asset_id}:{version_id}:{expected_asset_version}:{old_display_name}"
                    .encode()
                ).hexdigest()
                if candidate.adoption_request_hash == previous_hash:
                    prior_receipt = await read_adoption_receipt(self._session, candidate)
                    if (
                        canonical is None and eligibility_fingerprint is None
                        and prior_receipt.publication_id is None
                    ):
                        return prior_receipt
                    # The previous digest covered only the name, so it cannot
                    # prove the body of an old display decision.
                    raise ConflictError(
                        "该历史采用缺少完整的公共展示决定",
                        details={"code": "ASSET_ADOPTION_RECEIPT_UNAVAILABLE"},
                    )
                raise ConflictError(
                    "This adoption request key was already used with a different decision",
                    details={
                        "code": "ASSET_ADOPTION_REQUEST_REUSED",
                        "asset_id": str(asset.id),
                        "asset_version_id": str(candidate.id),
                    },
                )
            return await read_adoption_receipt(self._session, candidate)
        key_used = await self._session.scalar(select(AssetVersion.id).where(
            AssetVersion.project_id == project_id, AssetVersion.adoption_request_key == request_key,
        ))
        if key_used is not None:
            raise ConflictError(
                "该采用请求键已用于其他版本",
                details={"code": "ASSET_ADOPTION_REQUEST_REUSED"},
            )
        if candidate.adopted_asset_revision is not None:
            prior_receipt = await read_adoption_receipt(self._session, candidate)
            raise ConflictError(
                "This asset version was already adopted",
                details={
                    "code": "ASSET_VERSION_ALREADY_ADOPTED",
                    "asset_id": str(asset.id),
                    "asset_version_id": str(candidate.id),
                    "accepted_asset_revision": prior_receipt.accepted_asset_revision,
                    "publication_id": (
                        str(prior_receipt.publication_id) if prior_receipt.publication_id else None
                    ),
                },
            )
        if asset.version != expected_asset_version:
            raise ConflictError(
                "Asset version changed; reload before deciding",
                details={"code": "ASSET_STALE_VERSION", "version": asset.version},
            )
        public_assets = PublicAssetService(self._session, actor=actor)
        eligibility = await public_assets.adoption_eligibility(
            project_id, asset_version_id=version_id,
        )
        require_adoption_display(
            eligibility, public_display, eligibility_fingerprint=eligibility_fingerprint,
        )
        await self.set_formal_version(asset, candidate, actor=actor)
        asset.version += 1
        if candidate.base_public_asset_link_id is not None and asset.status == "draft":
            asset.status = "active"
        candidate.adoption_request_key = request_key
        candidate.adoption_request_hash = request_hash
        candidate.adopted_asset_revision = asset.version
        await self._session.flush()
        publication_id: UUID | None = None
        if public_display is not None:
            published = await public_assets.publish(candidate.id, display=public_display)
            publication_id = published.id
        receipt = AssetAdoptionReceipt(
            asset_id=asset.id,
            asset_version_id=candidate.id,
            accepted_asset_revision=asset.version,
            publication_id=publication_id,
            created=True,
        )
        await emit_adoption(self._session, project_id=project_id, actor=actor, receipt=receipt)
        return receipt

    async def reject(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        version_id: UUID,
        actor: User,
    ) -> AssetVersion:
        await self._get_asset(project_id=project_id, asset_id=asset_id, actor=actor)
        candidate = await self._get_version(
            project_id=project_id,
            asset_id=asset_id,
            version_id=version_id,
            actor=actor,
        )
        if candidate.status != "candidate":
            raise ValidationAppError(
                "only candidate versions can be rejected",
                details={"status": candidate.status},
            )
        candidate.status = "rejected"
        await self._session.flush()
        return candidate

    async def list_history(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        actor: User,
    ) -> list[AssetVersion]:
        await self._get_asset(project_id=project_id, asset_id=asset_id, actor=actor)
        rows = (
            await self._session.execute(
                select(AssetVersion)
                .where(
                    AssetVersion.project_id == project_id,
                    AssetVersion.asset_id == asset_id,
                )
                .order_by(AssetVersion.version_number.desc())
            )
        ).scalars().all()
        return list(rows)

    async def resolve_current(
        self,
        *,
        project_id: UUID,
        asset_id: UUID,
        actor: User,
    ) -> AssetVersion | None:
        asset = await self._get_asset(project_id=project_id, asset_id=asset_id, actor=actor)
        if asset.current_version_id is not None:
            return await self._get_version(
                project_id=project_id,
                asset_id=asset_id,
                version_id=asset.current_version_id,
                actor=actor,
            )
        return (
            await self._session.execute(
                select(AssetVersion)
                .where(
                    AssetVersion.project_id == project_id,
                    AssetVersion.asset_id == asset_id,
                    AssetVersion.status == "formal",
                )
                .order_by(AssetVersion.version_number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
