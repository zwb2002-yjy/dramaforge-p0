"""Short-lived, one-artifact HTTPS delivery for outbound Provider references."""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.assets.models import AssetVersion
from app.assets.render_lineage import reference_source_available
from app.config import Settings, get_settings
from app.execution.branches import branch_priority
from app.execution.models import Artifact, GraphEdge, GraphNode, NodeRun, ProviderOperation
from app.providers.models import ArtifactReferenceToken, ProviderConnectionRevision
from app.providers.reference_authority import (
    ReferenceDeliveryAuthority,
    admit_reference_delivery,
    matches_admitted_reference_destination,
)
from app.shared.errors import NotFoundError, ValidationAppError
from app.storage.minio_store import ObjectStore, get_object_store

if TYPE_CHECKING:
    from app.providers.runtime import ResolvedReference


@dataclass(frozen=True, slots=True)
class ArtifactReferenceGrant:
    url: str
    artifact_id: UUID
    content_hash: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PublicArtifactReference:
    artifact_id: UUID
    project_id: UUID
    object_key: str
    mime_type: str
    content_hash: str
    expires_at: datetime
    publication_id: UUID | None = None
    publication_item_id: UUID | None = None
    public_asset_link_id: UUID | None = None


def require_reference_public_origin(settings: Settings | None = None) -> str:
    """Require a configured HTTPS origin without resolving DNS or issuing a token."""
    settings = settings or get_settings()
    origin = settings.reference_public_base_url.strip().rstrip("/")
    error = "REFERENCE_PUBLIC_BASE_URL must be a public HTTPS origin"
    try:
        parsed = urlsplit(origin)
        valid = (
            parsed.scheme == "https" and parsed.hostname is not None
            and not (parsed.path or parsed.query or parsed.fragment)
            and parsed.username is None and parsed.password is None
            and (parsed.port is None or parsed.port > 0)
        )
    except ValueError:
        raise ValidationAppError(
            error, details={"code": "REFERENCE_DELIVERY_NOT_CONFIGURED"},
        ) from None
    if not valid:
        raise ValidationAppError(error, details={"code": "REFERENCE_DELIVERY_NOT_CONFIGURED"})
    if parsed.hostname == "localhost":
        raise ValidationAppError(
            "REFERENCE_PUBLIC_BASE_URL must not use a local host",
            details={"code": "REFERENCE_DELIVERY_NOT_CONFIGURED"},
        )
    try:
        if ipaddress.ip_address(parsed.hostname).is_private:
            raise ValidationAppError(
                "REFERENCE_PUBLIC_BASE_URL must not use a private address",
                details={"code": "REFERENCE_DELIVERY_NOT_CONFIGURED"},
            )
    except ValueError:
        pass
    return origin


def _latest_for_shot(
    rows: list[NodeRun],
    *,
    shot_id: str,
    target_snapshot: dict[str, object] | None = None,
) -> NodeRun | None:
    matching = [
        run
        for run in rows
        if str((run.input_snapshot or {}).get("shot_id") or "") == shot_id
        and branch_priority(run.input_snapshot, target_snapshot) is not None
    ]
    return max(
        matching,
        key=lambda run: (
            branch_priority(run.input_snapshot, target_snapshot) or 0,
            run.attempt_no,
            run.created_at,
            str(run.id),
        ),
        default=None,
    )


async def approved_first_frame_for_video(
    session: AsyncSession,
    *,
    video_run: NodeRun,
) -> Artifact:
    """Resolve the current Shot's explicit keyframe through GraphEdge lineage."""
    shot_id = str((video_run.input_snapshot or {}).get("shot_id") or "").strip()
    if not shot_id:
        raise ValidationAppError(
            "video run has no shot lineage",
            details={"code": "UPSTREAM_RUN_MISSING"},
        )
    video_node = await session.get(GraphNode, video_run.graph_node_id)
    if video_node is None or video_node.node_key != "video":
        raise ValidationAppError("reference delivery requires a video NodeRun")
    keyframe_node = (
        await session.execute(
            select(GraphNode)
            .select_from(GraphEdge)
            .join(GraphNode, GraphNode.id == GraphEdge.upstream_node_id)
            .where(GraphEdge.graph_version_id == video_run.graph_version_id)
            .where(GraphEdge.downstream_node_id == video_node.id)
            .where(GraphEdge.required.is_(True))
            .where(GraphNode.node_key == "keyframe")
        )
    ).scalar_one_or_none()
    if keyframe_node is None:
        raise ValidationAppError(
            "video has no required keyframe edge",
            details={"code": "UPSTREAM_RUN_MISSING"},
        )
    keyframe_runs = list(
        (
            await session.execute(
                select(NodeRun).where(
                    NodeRun.project_id == video_run.project_id,
                    NodeRun.graph_version_id == video_run.graph_version_id,
                    NodeRun.graph_node_id == keyframe_node.id,
                )
            )
        )
        .scalars()
        .all()
    )
    keyframe_run = _latest_for_shot(
        keyframe_runs,
        shot_id=shot_id,
        target_snapshot=video_run.input_snapshot,
    )
    if keyframe_run is None or keyframe_run.result_artifact_id is None:
        raise ValidationAppError(
            "keyframe Artifact is missing",
            details={"code": "UPSTREAM_ARTIFACT_MISSING"},
        )
    artifact = await session.get(Artifact, keyframe_run.result_artifact_id)
    if (
        artifact is None
        or artifact.project_id != video_run.project_id
        or artifact.storage_state != "available"
        or artifact.deleted_at is not None
        or artifact.artifact_type != "image"
        or not artifact.mime_type.startswith("image/")
    ):
        raise ValidationAppError(
            "keyframe Artifact is unavailable",
            details={"code": "UPSTREAM_ARTIFACT_MISSING"},
        )
    return artifact


async def issue_artifact_reference(
    session: AsyncSession,
    *,
    artifact: Artifact,
    project: Project,
    run: NodeRun,
    authority: ReferenceDeliveryAuthority,
    settings: Settings | None = None,
    publication_id: UUID | None = None,
    publication_item_id: UUID | None = None,
    public_asset_link_id: UUID | None = None,
    owner_user_id: UUID | None = None,
) -> ArtifactReferenceGrant:
    if run.project_id != project.id or artifact.project_id != project.id:
        raise NotFoundError("reference Artifact not found")
    if (
        artifact.storage_state != "available"
        or artifact.deleted_at is not None
        or artifact.artifact_type != "image"
        or not artifact.mime_type.startswith("image/")
    ):
        raise ValidationAppError(
            "reference Artifact is unavailable",
            details={"code": "UPSTREAM_ARTIFACT_MISSING"},
        )
    # A public reference URL is an outbound path: the project policy is checked
    # before a token exists, so a refusal leaves no redeemable grant behind.
    admission = await admit_reference_delivery(session, project, authority)
    if public_asset_link_id is not None and owner_user_id is None:
        from app.assets.public_asset_models import ProjectPublicAssetLink

        link_owner = await session.scalar(
            select(ProjectPublicAssetLink.owner_user_id).where(
                ProjectPublicAssetLink.id == public_asset_link_id
            )
        )
        owner_user_id = link_owner
    public_identity = (publication_id, publication_item_id, public_asset_link_id, owner_user_id)
    if any(value is not None for value in public_identity) and not all(
        value is not None for value in public_identity
    ):
        raise ValidationAppError(
            "public reference tokens need the complete public identity",
            details={"code": "REFERENCE_PUBLIC_IDENTITY_INCOMPLETE"},
        )
    if public_asset_link_id is not None:
        from app.assets.public_asset_models import (
            ProjectPublicAssetLink,
            PublicAssetPublication,
            PublicAssetPublicationItem,
        )

        link = await session.get(ProjectPublicAssetLink, public_asset_link_id)
        publication = (
            await session.get(PublicAssetPublication, publication_id)
            if publication_id is not None
            else None
        )
        item = (
            await session.get(PublicAssetPublicationItem, publication_item_id)
            if publication_item_id is not None
            else None
        )
        if (
            link is None
            or publication is None
            or item is None
            or link.project_id != artifact.project_id
            or link.publication_id != publication.id
            or publication.source_project_id != artifact.project_id
            or item.publication_id != publication.id
            or item.artifact_id != artifact.id
            or link.detached_at is not None
            or publication.status != "available"
        ):
            raise ValidationAppError(
                "public reference identity is not eligible",
                details={"code": "REFERENCE_PUBLIC_NOT_AVAILABLE"},
            )
    if not await reference_source_available(
        session, project.id, artifact.id, public=publication_id is not None,
    ):
        raise ValidationAppError(
            "参考素材的当前来源用途不允许签发", details={"code": "SOURCE_USE_BLOCKED"},
        )
    cfg = settings or get_settings()
    origin = require_reference_public_origin(cfg)
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    expires_at = datetime.now(UTC) + timedelta(seconds=cfg.reference_token_ttl_seconds)
    session.add(
        ArtifactReferenceToken(
            workspace_id=project.workspace_id,
            project_id=project.id,
            artifact_id=artifact.id,
            token_hash=token_hash,
            expires_at=expires_at,
            created_by_run_id=run.id,
            egress_admission={
                **admission.evidence(),
                "schema_version": 2,
                "authority": authority.model_dump(mode="json"),
                "artifact_hash": artifact.content_hash,
                "attempt_no": run.attempt_no,
            },
            publication_id=publication_id,
            publication_item_id=publication_item_id,
            public_asset_link_id=public_asset_link_id,
            owner_user_id=owner_user_id,
        )
    )
    await session.flush()
    return ArtifactReferenceGrant(
        url=f"{origin}/api/v1/provider-references/{token}",
        artifact_id=artifact.id,
        content_hash=artifact.content_hash,
        expires_at=expires_at,
    )


def runtime_reference_transport(compiler: object, manifest: object) -> str | None:
    """The reference transport the selected compiler consumes for ``manifest``.

    Compilers declare their transport as a class attribute; revisions whose
    wire semantics differ per catalog contract (e.g. Agnes contract revisions
    take public HTTPS URLs while legacy revisions embed bytes) override with
    ``reference_transport_for(manifest)``. Returns ``None`` when undeclared.
    """

    method = getattr(compiler, "reference_transport_for", None)
    if callable(method):
        value = method(manifest)
        return value if isinstance(value, str) else None
    value = getattr(compiler, "reference_transport", None)
    return value if isinstance(value, str) else None


async def resolve_reference_for_runtime(
    session: AsyncSession,
    *,
    project: Project,
    run: NodeRun,
    role: str,
    artifact: Artifact | None,
    content_bytes: bytes | None,
    mime_type: str,
    fingerprint: str | None,
    provider_type: str,
    reference_transport: str | None = None,
    reference_authority: ReferenceDeliveryAuthority | None = None,
    publication_id: UUID | None = None,
    publication_item_id: UUID | None = None,
    public_asset_link_id: UUID | None = None,
    owner_user_id: UUID | None = None,
) -> ResolvedReference:
    """Build the runtime reference using the compiler's declared transport.

    Transport-specific URL versus bytes policy belongs in the provider
    delivery layer, not in the shared execution orchestration module. The
    selected compiler's declaration decides (``runtime_reference_transport``);
    callers that have not adopted it fail closed to the stored-bytes path.
    """
    from app.providers.runtime import ResolvedReference

    # Public-URL compilers (Ark, MiniMax, Agnes contract revisions) receive
    # short-lived signed grants; every bytes compiler gets the stored bytes.
    if reference_transport == "public_url":
        if artifact is None:
            raise ValidationAppError(
                "public-URL reference requires a bound image artifact",
                details={"code": "REFERENCE_ARTIFACT_REQUIRED"},
            )
        if reference_authority is None:
            raise ValidationAppError(
                "引用地址缺少冻结目的地", details={"code": "REFERENCE_DESTINATION_UNAVAILABLE"},
            )
        grant = await issue_artifact_reference(
            session,
            artifact=artifact,
            project=project,
            run=run,
            authority=reference_authority,
            publication_id=publication_id,
            publication_item_id=publication_item_id,
            public_asset_link_id=public_asset_link_id,
            owner_user_id=owner_user_id,
        )
        return ResolvedReference(
            role=role,
            artifact_id=artifact.id,
            content_url=grant.url,
            mime_type=artifact.mime_type or mime_type,
            fingerprint=artifact.content_hash,
            byte_size=artifact.byte_size,
            duration_seconds=(
                float(artifact.duration_seconds) if artifact.duration_seconds is not None else None
            ),
            width=artifact.width,
            height=artifact.height,
        )
    if content_bytes is None:
        raise ValidationAppError(
            "reference bytes are required",
            details={"code": "REFERENCE_ARTIFACT_REQUIRED"},
        )
    return ResolvedReference(
        role=role,
        artifact_id=artifact.id if artifact is not None else UUID(int=0),
        content_bytes=content_bytes,
        mime_type=mime_type,
        fingerprint=fingerprint,
        byte_size=artifact.byte_size if artifact is not None else len(content_bytes),
        duration_seconds=(
            float(artifact.duration_seconds)
            if artifact is not None and artifact.duration_seconds is not None
            else None
        ),
        width=artifact.width if artifact is not None else None,
        height=artifact.height if artifact is not None else None,
    )


_SQLITE_REFERENCE_USE_DENIED = """
WITH RECURSIVE media(id, depth) AS (
        SELECT :artifact, 0
        UNION
        SELECT s.artifact_id, m.depth + 1
        FROM media m
        JOIN artifact_source_uses u ON u.artifact_id = m.id
        JOIN source_use_subjects s ON s.id = u.source_subject_id
        WHERE s.artifact_id IS NOT NULL AND m.depth < 33
    ), bounded AS (SELECT id, depth FROM media LIMIT 1025),
    required(id) AS (
        SELECT s.id FROM bounded m JOIN source_use_subjects s ON s.artifact_id = m.id
        UNION
        SELECT u.source_subject_id FROM bounded m
          JOIN artifact_source_uses u ON u.artifact_id = m.id
          LIMIT 1025
    )
    SELECT 1 FROM required q
    LEFT JOIN source_use_subjects s ON s.id = q.id
    LEFT JOIN source_use_revisions r ON r.id = s.current_revision_id AND r.subject_id = s.id
    WHERE (r.state IS NULL OR r.state != 'declared')
       OR NOT EXISTS (SELECT 1 FROM json_each(r.allowed_uses) WHERE value = 'external_processing')
       OR (:is_public AND NOT EXISTS (SELECT 1 FROM json_each(r.allowed_uses)
                                    WHERE value = 'library_reference'))
    UNION ALL SELECT 1 WHERE :is_public AND NOT EXISTS (SELECT 1 FROM required)
    UNION ALL SELECT 1 FROM bounded WHERE depth > 32
    UNION ALL SELECT 1 WHERE (SELECT count(*) FROM bounded) > 1024
    UNION ALL SELECT 1 WHERE (SELECT count(*) FROM required) > 1024 LIMIT 1
"""


async def _verify_sqlite_reference_authority(
    session: AsyncSession, record: ArtifactReferenceToken, artifact: Artifact,
) -> None:
    """Match the Postgres narrow read before exposing even the object location."""
    evidence = record.egress_admission or {}
    if (
        not isinstance(evidence, dict) or evidence.get("schema_version") != 2
        or evidence.get("decision") != "allowed"
        or evidence.get("purpose") != "reference_delivery"
        or evidence.get("artifact_hash") != artifact.content_hash
        or artifact.project_id != record.project_id or artifact.artifact_type != "image"
        or not artifact.mime_type.startswith("image/") or record.created_by_run_id is None
    ):
        raise NotFoundError("reference not found")
    try:
        authority = ReferenceDeliveryAuthority.model_validate(evidence.get("authority"))
    except ValidationError as exc:
        raise NotFoundError("reference not found") from exc
    if (
        evidence.get("destination_revision_id") != str(authority.destination_revision_id)
        or evidence.get("processing_location") != authority.processing_location
        or evidence.get("required_purposes") != sorted(authority.purposes())
    ):
        raise NotFoundError("reference not found")
    project = await session.get(Project, record.project_id, populate_existing=True)
    run = await session.get(NodeRun, record.created_by_run_id, populate_existing=True)
    if (
        project is None or project.workspace_id != record.workspace_id
        or run is None or run.project_id != project.id
        or type(evidence.get("attempt_no")) is not int
        or run.attempt_no != evidence.get("attempt_no")
    ):
        raise NotFoundError("reference not found")
    operation = await session.scalar(select(ProviderOperation).where(
        ProviderOperation.node_run_id == run.id,
        ProviderOperation.attempt_no == run.attempt_no,
        ProviderOperation.purpose == "primary",
        ProviderOperation.status.in_((
            "submission_started", "submitted", "running", "succeeded", "unknown_submission",
        )),
        ProviderOperation.model_binding_id == authority.model_binding_id,
        ProviderOperation.provider_connection_revision_id == authority.connection_revision_id,
        ProviderOperation.catalog_entry_id == authority.catalog_entry_id,
        ProviderOperation.capability_manifest_hash == authority.manifest_hash,
        ProviderOperation.actual_model == authority.invoke_model_value,
        ProviderOperation.operation_kind == (
            "keyframe.generate" if authority.production_purpose == "image_generation"
            else "video.generate"
        ),
    ).execution_options(populate_existing=True))
    snapshot = run.input_snapshot or {}
    identity = snapshot.get("execution_identity")
    revision = await session.get(ProviderConnectionRevision, authority.connection_revision_id)
    if (
        operation is None or revision is None or not isinstance(identity, dict)
        or operation.connection_id != revision.connection_id
        or operation.credential_revision_id != revision.credential_revision_id
        or operation.actual_provider != revision.provider_type
        or operation.protocol_profile != revision.protocol_profile
        or identity.get("provider_model_binding_id") != str(authority.model_binding_id)
        or identity.get("connection_id") != str(revision.connection_id)
        or identity.get("connection_revision_id") != str(revision.id)
    ):
        raise NotFoundError("reference not found")
    admitted = operation.request_summary.get("egress_admission")
    refs = identity.get("resolved_references")
    if (
        admitted != snapshot.get("egress")
        or not matches_admitted_reference_destination(
            admitted, destination_id=authority.destination_revision_id,
            location=authority.processing_location, purpose=authority.production_purpose,
        )
        or identity != operation.request_summary.get("execution_identity")
        or identity.get("request_fingerprint") != operation.request_fingerprint
        or not isinstance(refs, list) or not any(
            isinstance(item, dict) and item.get("artifact_id") == str(artifact.id)
            and item.get("fingerprint") == artifact.content_hash
            and item.get("mime_type") == artifact.mime_type for item in refs
        )
    ):
        raise NotFoundError("reference not found")
    try:
        await admit_reference_delivery(session, project, authority)
    except ValidationAppError as exc:
        raise NotFoundError("reference not found") from exc


async def resolve_public_reference(
    session: AsyncSession,
    *,
    token: str,
) -> PublicArtifactReference:
    if len(token) < 32 or len(token) > 128:
        raise NotFoundError("reference not found")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        row = (
            (
                await session.execute(
                    text(
                        """
                    SELECT artifact_id, project_id, object_key, mime_type,
                           content_hash, expires_at, publication_id,
                           publication_item_id, public_asset_link_id
                    FROM app.artifact_reference_for_token(:token_hash)
                    """
                    ),
                    {"token_hash": token_hash},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise NotFoundError("reference not found")
        return PublicArtifactReference(
            artifact_id=row["artifact_id"],
            project_id=row["project_id"],
            object_key=str(row["object_key"]),
            mime_type=str(row["mime_type"]),
            content_hash=str(row["content_hash"]),
            expires_at=row["expires_at"],
            publication_id=row["publication_id"],
            publication_item_id=row["publication_item_id"],
            public_asset_link_id=row["public_asset_link_id"],
        )
    record = await session.scalar(
        select(ArtifactReferenceToken).where(
            ArtifactReferenceToken.token_hash == token_hash,
            ArtifactReferenceToken.expires_at > datetime.now(UTC),
        ).execution_options(populate_existing=True)
    )
    artifact = (
        await session.get(Artifact, record.artifact_id, populate_existing=True) if record else None
    )
    if (
        record is None
        or artifact is None
        or artifact.storage_state != "available"
        or artifact.deleted_at is not None
    ):
        raise NotFoundError("reference not found")
    await _verify_sqlite_reference_authority(session, record, artifact)
    blocked = await session.scalar(text(_SQLITE_REFERENCE_USE_DENIED), {
        "artifact": artifact.id.hex, "is_public": record.publication_id is not None,
    })
    if blocked or not await reference_source_available(
        session, record.project_id, artifact.id, public=record.publication_id is not None,
    ):
        raise NotFoundError("reference not found")
    if record.publication_id is not None:
        from app.assets.public_asset_models import (
            ProjectPublicAssetLink,
            PublicAssetPublication,
            PublicAssetPublicationItem,
        )

        publication = await session.get(PublicAssetPublication, record.publication_id)
        link = (
            await session.get(ProjectPublicAssetLink, record.public_asset_link_id)
            if record.public_asset_link_id is not None
            else None
        )
        item = (
            await session.get(
                PublicAssetPublicationItem, record.publication_item_id
            )
            if record.publication_item_id is not None
            else None
        )
        version = (
            await session.get(AssetVersion, publication.source_asset_version_id)
            if publication is not None
            else None
        )
        if (
            publication is None
            or link is None
            or item is None
            or version is None
            or publication.status != "available"
            or publication.withdrawn_at is not None
            or link.detached_at is not None
            or version.status != "formal"
            or item.artifact_id != artifact.id
        ):
            raise NotFoundError("reference not found")
    return PublicArtifactReference(
        artifact_id=artifact.id,
        project_id=artifact.project_id,
        object_key=artifact.object_key,
        mime_type=artifact.mime_type,
        content_hash=artifact.content_hash,
        expires_at=record.expires_at,
        publication_id=record.publication_id,
        publication_item_id=record.publication_item_id,
        public_asset_link_id=record.public_asset_link_id,
    )


async def read_public_reference_bytes(
    reference: PublicArtifactReference,
    *,
    store: ObjectStore | None = None,
) -> bytes:
    obj_store = store or get_object_store()
    try:
        data = await obj_store.get_bytes(object_key=reference.object_key)
    except Exception as exc:
        raise NotFoundError("reference not found") from exc
    if not data or hashlib.sha256(data).hexdigest() != reference.content_hash:
        raise NotFoundError("reference not found")
    return data
