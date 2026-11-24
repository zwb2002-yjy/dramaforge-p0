"""Professional project asset-card and version API."""

from __future__ import annotations

import hashlib
from datetime import datetime
from functools import partial
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.access.models import Project
from app.access.projects import ProjectService
from app.api.deps import CsrfDep, CurrentUser, SessionDep, require_selected_workspace
from app.assets.asset_card_service import AssetCardReadService
from app.assets.from_artifact_service import (
    AssetFromArtifactRequest,
    AssetFromArtifactService,
)
from app.assets.models import (
    Asset,
    AssetTag,
    AssetTagLink,
    AssetVersion,
)
from app.assets.research_bodies import content_hash
from app.assets.tag_service import AssetTagService
from app.assets.version_service import AssetVersionService
from app.contracts.delivery_verification import DeliveryPlanRef
from app.contracts.production_commands import ExecutionReceipt
from app.production.asset_commands import (
    AssetExecutionRead,
    AssetVideoExecutionBody,
    AssetVoiceExecutionBody,
    list_asset_executions,
    submit_asset_execution,
    submit_asset_video_execution,
    submit_asset_voice_batch,
    submit_asset_voice_execution,
)
from app.production.asset_plan import (
    AssetExecutionBody,
    AssetExecutionPlanRead,
    AssetImagePlanBody,
    AssetVideoPlanBody,
    AssetVideoPlanRead,
    AssetVoicePlanBody,
    AssetVoicePlanRead,
    build_asset_image_plan,
    build_asset_video_plan,
    build_asset_voice_plan,
)
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError

router = APIRouter(tags=["assets"], dependencies=[Depends(require_selected_workspace)])


class AssetImagePlanInput(BaseModel):
    stage: Literal["asset_image"]
    request: AssetImagePlanBody


class AssetVoicePlanInput(BaseModel):
    stage: Literal["asset_voice"]
    request: AssetVoicePlanBody


class AssetVideoPlanInput(BaseModel):
    stage: Literal["asset_video"]
    request: AssetVideoPlanBody


AssetPlanInput = Annotated[
    AssetImagePlanInput | AssetVoicePlanInput | AssetVideoPlanInput,
    Field(discriminator="stage"),
]


class AssetExecutionGoal(BaseModel):
    delivery_plan: DeliveryPlanRef | None = None


class AssetImageExecutionInput(AssetExecutionGoal):
    stage: Literal["asset_image"]
    request: AssetExecutionBody


class AssetVoiceExecutionInput(AssetExecutionGoal):
    stage: Literal["asset_voice"]
    request: AssetVoiceExecutionBody


class AssetVideoExecutionInput(AssetExecutionGoal):
    stage: Literal["asset_video"]
    request: AssetVideoExecutionBody


AssetExecutionInput = Annotated[
    AssetImageExecutionInput | AssetVoiceExecutionInput | AssetVideoExecutionInput,
    Field(discriminator="stage"),
]


class AssetFields(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)
    status: Literal["draft", "active", "recycled"] = "active"
    tags: list[str] = Field(default_factory=list, max_length=40)


class AssetCreateBody(AssetFields):
    request_key: str | None = Field(default=None, min_length=1, max_length=160)
    base_public_asset_link_id: UUID | None = None


class AssetUpdateBody(AssetFields):
    expected_version: int = Field(ge=1)


class AssetRead(BaseModel):
    id: UUID
    project_id: UUID
    kind: str
    name: str
    description: str
    metadata: dict[str, object]
    status: str
    tags: list[str]
    version: int
    created_at: datetime
    updated_at: datetime


class AssetVersionRead(BaseModel):
    base_publication_id: UUID | None = None
    base_public_asset_link_id: UUID | None = None
    id: UUID
    asset_id: UUID
    version_number: int
    kind: str
    name: str
    description: str
    metadata: dict[str, object]
    status: str
    created_by: UUID
    created_at: datetime


def _asset_read(asset: Asset, *, tags: list[str] | None = None) -> AssetRead:
    return AssetRead(
        id=asset.id,
        project_id=asset.project_id,
        kind=asset.kind,
        name=asset.name,
        description=asset.description,
        metadata=dict(asset.metadata_json),
        status=asset.status,
        tags=list(tags or []),
        version=asset.version,
        created_at=asset.created_at,
        updated_at=asset.updated_at,
    )


async def _asset_tag_names(session: SessionDep, asset_id: UUID) -> list[str]:
    rows = (
        await session.execute(
            select(AssetTag.name)
            .join(AssetTagLink, AssetTagLink.tag_id == AssetTag.id)
            .where(AssetTagLink.asset_id == asset_id)
            .order_by(AssetTag.normalized_name)
        )
    ).scalars()
    return list(rows)


def _version_read(version: AssetVersion) -> AssetVersionRead:
    return AssetVersionRead(
        base_publication_id=version.base_publication_id,
        base_public_asset_link_id=version.base_public_asset_link_id,
        id=version.id,
        asset_id=version.asset_id,
        version_number=version.version_number,
        kind=version.kind,
        name=version.name,
        description=version.description,
        metadata=dict(version.metadata_json),
        status=version.status,
        created_by=version.created_by,
        created_at=version.created_at,
    )


@router.get("/projects/{project_id}/assets", response_model=list[AssetRead])
async def list_project_assets(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    kind: str | None = None,
    status: str | None = None,
    name: str | None = None,
    tags: str | None = None,
) -> list[AssetRead]:
    tag_list = [item.strip() for item in tags.split(",") if item.strip()] if tags else None
    rows = await AssetTagService(session).list_assets(
        project_id=project_id,
        actor=user,
        kind=kind,
        status=status,
        name=name,
        tags=tag_list,
    )
    asset_ids = [row.id for row in rows]
    tag_rows = (
        (
            await session.execute(
                select(AssetTagLink.asset_id, AssetTag.name)
                .join(AssetTag, AssetTag.id == AssetTagLink.tag_id)
                .where(AssetTagLink.asset_id.in_(asset_ids))
                .order_by(AssetTag.normalized_name)
            )
        ).all()
        if asset_ids
        else []
    )
    tags_by_asset: dict[UUID, list[str]] = {asset_id: [] for asset_id in asset_ids}
    for asset_id, tag_name in tag_rows:
        tags_by_asset[asset_id].append(tag_name)
    return [_asset_read(row, tags=tags_by_asset[row.id]) for row in rows]


@router.post("/projects/{project_id}/assets", response_model=AssetRead, status_code=201)
async def create_project_asset(
    project_id: UUID,
    body: AssetCreateBody,
    response: Response,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    key = body.request_key.strip() if body.request_key is not None else None
    if key == "":
        raise ValidationAppError("请求键不能为空")
    link_id = body.base_public_asset_link_id
    if link_id is not None and (not key or body.status == "recycled"):
        raise ValidationAppError("新项目变体需要请求键及可用状态")
    digest = content_hash(body.model_dump(mode="json", exclude={"request_key"})) if key else None
    await session.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    if key:
        prev = await session.scalar(
            select(Asset).where(Asset.project_id == project_id, Asset.creation_request_key == key)
        )
        if prev is not None:
            if prev.creation_request_hash != digest:
                raise ConflictError(
                    "请求键已用于另一项创建决定", details={"code": "ASSET_CREATION_REQUEST_REUSED"}
                )
            response.status_code = 200
            return _asset_read(prev, tags=await _asset_tag_names(session, prev.id))
    if await session.scalar(
        select(Asset.id).where(
            Asset.project_id == project_id, Asset.kind == body.kind, Asset.name == body.name
        )
    ):
        raise ConflictError("项目中已有同类别、同名素材", details={"code": "ASSET_NAME_TAKEN"})
    publication_id = await AssetVersionService(session).public_base(
        project_id=project_id,
        asset_kind=body.kind,
        actor=user,
        link_id=link_id,
    )
    asset = Asset(
        project_id=project_id,
        kind=body.kind,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        status="draft" if link_id else body.status,
        creation_request_key=key,
        creation_request_hash=digest,
        version=1,
    )
    session.add(asset)
    await session.flush()
    version = AssetVersion(
        project_id=project_id,
        asset_id=asset.id,
        version_number=1,
        kind=body.kind,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        status="candidate" if link_id or body.status == "draft" else "formal",
        base_public_asset_link_id=link_id,
        base_publication_id=publication_id,
        created_by=user.id,
    )
    session.add(version)
    await session.flush()
    if version.status == "formal":
        asset.current_version_id = version.id
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id,
        asset_id=asset.id,
        actor=user,
        names=list(body.tags),
    )
    await session.commit()
    return _asset_read(asset, tags=[tag.name for tag in tags])


@router.post(
    "/projects/{project_id}/assets/{asset_id}/execution-plan",
    response_model=AssetExecutionPlanRead | AssetVoicePlanRead | AssetVideoPlanRead,
)
async def plan_asset_media(
    project_id: UUID,
    asset_id: UUID,
    body: AssetPlanInput,
    user: CurrentUser,
    session: SessionDep,
) -> AssetExecutionPlanRead | AssetVoicePlanRead | AssetVideoPlanRead:
    """Read-only asset plan: zero Graph/NodeRun/Provider side effects."""
    project = await ProjectService(session).get_project_for_owner(
        project_id=project_id, actor=user
    )
    if isinstance(body, AssetVoicePlanInput):
        return await build_asset_voice_plan(
            session, project=project, asset_id=asset_id, body=body.request
        )
    if isinstance(body, AssetVideoPlanInput):
        return await build_asset_video_plan(
            session, project=project, asset_id=asset_id, body=body.request
        )
    return await build_asset_image_plan(
        session, project=project, asset_id=asset_id, body=body.request
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/executions",
    response_model=ExecutionReceipt,
)
async def submit_asset_execution_route(
    project_id: UUID,
    asset_id: UUID,
    body: AssetExecutionInput,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> ExecutionReceipt:
    """One explicit asset command; the original receipt is returned on replay."""
    from app.director.business_flows import content_hash
    from app.director.flow_production import (
        bind_asset_flow_authorization,
        record_production_receipt,
    )
    from app.production.application.authorization import ProductionAuthorizations
    from app.production.application.facts import ProductionFacts

    attempt = None
    authorizations = ProductionAuthorizations(session)
    if body.delivery_plan is not None:
        project = await ProjectService(session).get_project_for_owner(
            project_id=project_id, actor=user,
        )
        execution = body.request.model_dump(mode="json")
        key = content_hash([
            str(asset_id), body.stage,
            idempotency_key or [body.delivery_plan.model_dump(mode="json"), execution],
        ])
        idempotency_key = f"asset-flow:{key}"
        attempt = await bind_asset_flow_authorization(
            session, project=project, actor=user, delivery_plan=body.delivery_plan,
            asset_id=asset_id, stage=body.stage, execution=execution,
            command_key=idempotency_key,
            write_grant=partial(
                authorizations.approve_asset_user_action,
                actor=user, project_id=project_id, asset_id=asset_id,
                body=execution, command_key=idempotency_key,
            ),
        )
    if isinstance(body, AssetVideoExecutionInput):
        receipt = await submit_asset_video_execution(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    elif isinstance(body, AssetVoiceExecutionInput):
        voice_submit = (
            submit_asset_voice_batch
            if body.request.max_provider_operations > 1
            else submit_asset_voice_execution
        )
        receipt = await voice_submit(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    else:
        receipt = await submit_asset_execution(
            session,
            actor=user,
            project_id=project_id,
            asset_id=asset_id,
            body=body.request,
            idempotency_key=idempotency_key,
        )
    if attempt is not None:
        if attempt.authorization_ref is None:
            raise ConflictError("素材制作没有对应的确认")
        grant = await authorizations.record_asset_user_receipt(
            actor=user, project_id=project_id, authorization_id=attempt.authorization_ref,
            receipt=receipt,
        )
        await record_production_receipt(
            session, attempt=attempt, receipt=receipt, grant=grant,
            read_execution=ProductionFacts(session).flow_observation,
        )
    await session.commit()
    return receipt


@router.get(
    "/projects/{project_id}/assets/{asset_id}/executions",
    response_model=list[AssetExecutionRead],
)
async def read_asset_executions(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetExecutionRead]:
    """Read the original NodeRuns for this asset; no model resolution or Provider call."""
    return await list_asset_executions(
        session, actor=user, project_id=project_id, asset_id=asset_id
    )


@router.patch("/projects/{project_id}/assets/{asset_id}", response_model=AssetRead)
async def update_project_asset(
    project_id: UUID,
    asset_id: UUID,
    body: AssetUpdateBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    asset = (
        await session.execute(
            select(Asset)
            .where(Asset.id == asset_id, Asset.project_id == project_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if asset is None:
        raise NotFoundError("asset not found")
    if asset.version != body.expected_version:
        raise ConflictError(
            "asset version conflict",
            details={"expected_version": body.expected_version, "actual_version": asset.version},
        )
    publication, link = await AssetVersionService(session).version_base(asset, user, kind=body.kind)
    if link and asset.current_version_id is None:
        raise ConflictError(
            "请先明确采用项目变体候选", details={"code": "ASSET_VARIANT_REQUIRES_ADOPTION"}
        )
    next_version = asset.version + 1
    asset.kind = body.kind
    asset.name = body.name
    asset.description = body.description
    asset.metadata_json = dict(body.metadata)
    asset.status = body.status
    asset.version = next_version
    current_formals = (
        (
            await session.execute(
                select(AssetVersion)
                .where(
                    AssetVersion.project_id == project_id,
                    AssetVersion.asset_id == asset.id,
                    AssetVersion.status == "formal",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    for current in current_formals:
        current.status = "historical"
    version = AssetVersion(
        project_id=project_id,
        asset_id=asset.id,
        version_number=next_version,
        kind=body.kind,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        status="formal",
        base_publication_id=publication,
        base_public_asset_link_id=link,
        created_by=user.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id,
        asset_id=asset.id,
        actor=user,
        names=list(body.tags),
    )
    await session.commit()
    return _asset_read(asset, tags=[tag.name for tag in tags])


@router.get(
    "/projects/{project_id}/assets/{asset_id}/versions",
    response_model=list[AssetVersionRead],
)
async def list_asset_versions(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetVersionRead]:
    await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    asset_exists = (
        await session.execute(
            select(Asset.id).where(Asset.id == asset_id, Asset.project_id == project_id)
        )
    ).scalar_one_or_none()
    if asset_exists is None:
        raise NotFoundError("asset not found")
    rows = (
        (
            await session.execute(
                select(AssetVersion)
                .where(AssetVersion.project_id == project_id, AssetVersion.asset_id == asset_id)
                .order_by(AssetVersion.version_number.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_version_read(row) for row in rows]


class AssetTagRead(BaseModel):
    id: UUID
    project_id: UUID
    name: str
    normalized_name: str


class AssetTagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class AssetTagsUpdate(BaseModel):
    tags: list[str] = Field(default_factory=list, max_length=40)


class AssetCardRead(BaseModel):
    asset_id: UUID
    project_id: UUID
    kind: str
    name: str
    description: str
    status: str
    version: int
    metadata: dict[str, object]
    current_version_id: UUID | None
    current_version_number: int | None
    current_version_status: str | None
    references: list[dict[str, object]]
    missing_reference_roles: list[str]


class PromoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=1, max_length=160)
    expected_asset_version: int = Field(ge=1)
    public_display: PublicDisplayBody | None = None
    eligibility_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class AssetCandidateBody(BaseModel):
    request_key: str = Field(min_length=1, max_length=160)
    expected_asset_version: int = Field(ge=1)
    base_public_asset_link_id: UUID | None = None
    name: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)


class CandidateReceiptRead(BaseModel):
    asset_id: UUID
    asset_version_id: UUID
    version_number: int
    created_asset_revision: int


class PublicDisplayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2_000)
    style_labels: list[str] = Field(default_factory=list, max_length=20)


class AssetAdoptionReceiptRead(BaseModel):
    asset_id: UUID
    asset_version_id: UUID
    accepted_asset_revision: int
    publication_id: UUID | None


class GeneratedAdoptionMemberRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    media_kind: str
    reference_role: str | None
    available: bool


class AssetAdoptionEligibilityRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    status: Literal["private", "available", "restricted"]
    generated_member_count: int
    generated_members: list[GeneratedAdoptionMemberRead]
    eligibility_fingerprint: str


class AssetFromArtifactBody(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    artifact_id: UUID
    description: str = Field(default="", max_length=12000)
    metadata: dict[str, object] = Field(default_factory=dict)
    reference_role: str = Field(default="primary", min_length=1, max_length=40)
    public_display: PublicDisplayBody | None = None
    eligibility_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_asset_id: UUID | None = None
    expected_asset_version: int | None = Field(default=None, ge=1)


@router.get("/projects/{project_id}/asset-tags", response_model=list[AssetTagRead])
async def list_asset_tags(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> list[AssetTagRead]:
    tags = await AssetTagService(session).list_tags(project_id=project_id, actor=user)
    return [
        AssetTagRead(
            id=tag.id,
            project_id=tag.project_id,
            name=tag.name,
            normalized_name=tag.normalized_name,
        )
        for tag in tags
    ]


@router.post("/projects/{project_id}/asset-tags", response_model=AssetTagRead, status_code=201)
async def create_asset_tag(
    project_id: UUID,
    body: AssetTagCreate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetTagRead:
    tag = await AssetTagService(session).create_tag(
        project_id=project_id, actor=user, name=body.name
    )
    await session.commit()
    return AssetTagRead(
        id=tag.id,
        project_id=tag.project_id,
        name=tag.name,
        normalized_name=tag.normalized_name,
    )


@router.put("/projects/{project_id}/assets/{asset_id}/tags", response_model=list[AssetTagRead])
async def set_asset_tags(
    project_id: UUID,
    asset_id: UUID,
    body: AssetTagsUpdate,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> list[AssetTagRead]:
    tags = await AssetTagService(session).set_asset_tags(
        project_id=project_id, asset_id=asset_id, actor=user, names=list(body.tags)
    )
    await session.commit()
    return [
        AssetTagRead(
            id=tag.id,
            project_id=tag.project_id,
            name=tag.name,
            normalized_name=tag.normalized_name,
        )
        for tag in tags
    ]


@router.post(
    "/projects/{project_id}/assets/{asset_id}/recycle",
    response_model=AssetRead,
)
async def recycle_asset(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    asset = await AssetTagService(session).recycle_asset(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    response = _asset_read(asset, tags=await _asset_tag_names(session, asset.id))
    await session.commit()
    return response


@router.post(
    "/projects/{project_id}/assets/{asset_id}/restore",
    response_model=AssetRead,
)
async def restore_asset(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetRead:
    asset = await AssetTagService(session).restore_asset(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    response = _asset_read(asset, tags=await _asset_tag_names(session, asset.id))
    await session.commit()
    return response


@router.post(
    "/projects/{project_id}/assets/from-artifact",
    response_model=AssetAdoptionReceiptRead,
    status_code=201,
)
async def create_asset_from_artifact(
    project_id: UUID,
    body: AssetFromArtifactBody,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=160),
) -> AssetAdoptionReceiptRead:
    """Adopt one artifact and return its immutable first-adoption receipt."""
    from app.assets.public_assets import PublicDisplay
    from app.director.creative_goal_flows import reconcile_asset_artifact_adoption

    receipt = await AssetFromArtifactService(session).create_with_receipt(
        project_id=project_id,
        actor=user,
        request=AssetFromArtifactRequest(
            kind=body.kind,
            name=body.name,
            artifact_id=body.artifact_id,
            description=body.description,
            metadata=body.metadata,
            reference_role=body.reference_role,
            target_asset_id=body.target_asset_id,
            expected_asset_version=body.expected_asset_version,
        ),
        request_key=idempotency_key,
        eligibility_fingerprint=body.eligibility_fingerprint,
        public_display=(
            PublicDisplay(
                name=body.public_display.name,
                description=body.public_display.description,
                style_labels=body.public_display.style_labels,
            )
            if body.public_display is not None
            else None
        ),
    )
    if receipt.created:
        project = await ProjectService(session).get_project_for_owner(
            project_id=project_id, actor=user,
        )
        await reconcile_asset_artifact_adoption(
            session, project=project, actor=user, artifact_id=body.artifact_id,
        )
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return AssetAdoptionReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        accepted_asset_revision=receipt.accepted_asset_revision,
        publication_id=receipt.publication_id,
    )


@router.get(
    "/projects/{project_id}/assets/adoption-eligibility",
    response_model=AssetAdoptionEligibilityRead,
)
async def read_asset_adoption_eligibility(
    project_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    artifact_id: UUID | None = None,
    asset_version_id: UUID | None = None,
) -> AssetAdoptionEligibilityRead:
    """Project-owner preview of the verified generated members and their availability."""
    from app.assets.public_assets import PublicAssetService

    eligibility = await PublicAssetService(session, actor=user).adoption_eligibility(
        project_id, artifact_id=artifact_id, asset_version_id=asset_version_id,
    )
    return AssetAdoptionEligibilityRead.model_validate(eligibility)


@router.get("/projects/{project_id}/assets/{asset_id}/card", response_model=AssetCardRead)
async def read_asset_card(
    project_id: UUID,
    asset_id: UUID,
    user: CurrentUser,
    session: SessionDep,
) -> AssetCardRead:
    card = await AssetCardReadService(session).read_card(
        project_id=project_id, asset_id=asset_id, actor=user
    )
    return AssetCardRead.model_validate(card)


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions",
    response_model=CandidateReceiptRead,
    status_code=201,
)
async def create_asset_candidate(
    project_id: UUID,
    asset_id: UUID,
    body: AssetCandidateBody,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> CandidateReceiptRead:
    request_hash = hashlib.sha256(
        f"candidate:{asset_id}:{body.expected_asset_version}:{body.name or ''}:"
        f"{body.description or ''}:{body.base_public_asset_link_id or ''}".encode()
    ).hexdigest()
    receipt = await AssetVersionService(session).create_candidate_with_receipt(
        project_id=project_id,
        asset_id=asset_id,
        actor=user,
        expected_asset_version=body.expected_asset_version,
        request_key=body.request_key,
        request_hash=request_hash,
        name=body.name,
        description=body.description,
        metadata_json=dict(body.metadata),
        base_public_asset_link_id=body.base_public_asset_link_id,
    )
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return CandidateReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        version_number=receipt.version_number,
        created_asset_revision=receipt.created_asset_revision,
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions/{version_id}/promote",
    response_model=AssetAdoptionReceiptRead,
    status_code=201,
)
async def promote_asset_version(
    project_id: UUID,
    asset_id: UUID,
    version_id: UUID,
    body: PromoteBody,
    user: CurrentUser,
    session: SessionDep,
    response: Response,
    _csrf: CsrfDep,
) -> AssetAdoptionReceiptRead:
    from app.assets.public_assets import PublicDisplay
    from app.director.creative_goal_flows import reconcile_asset_adoption

    display = (
        PublicDisplay(
            name=body.public_display.name,
            description=body.public_display.description,
            style_labels=body.public_display.style_labels,
        )
        if body.public_display is not None
        else None
    )
    receipt = await AssetVersionService(session).promote_with_receipt(
        project_id=project_id,
        asset_id=asset_id,
        version_id=version_id,
        actor=user,
        expected_asset_version=body.expected_asset_version,
        request_key=body.request_key,
        public_display=display,
        eligibility_fingerprint=body.eligibility_fingerprint,
    )
    if receipt.created:
        project = await ProjectService(session).get_project_for_owner(
            project_id=project_id, actor=user,
        )
        await reconcile_asset_adoption(session, project=project, actor=user, version_id=version_id)
    await session.commit()
    if not receipt.created:
        response.status_code = 200
    return AssetAdoptionReceiptRead(
        asset_id=receipt.asset_id,
        asset_version_id=receipt.asset_version_id,
        accepted_asset_revision=receipt.accepted_asset_revision,
        publication_id=receipt.publication_id,
    )


@router.post(
    "/projects/{project_id}/assets/{asset_id}/versions/{version_id}/reject",
    response_model=AssetVersionRead,
)
async def reject_asset_version(
    project_id: UUID,
    asset_id: UUID,
    version_id: UUID,
    user: CurrentUser,
    session: SessionDep,
    _csrf: CsrfDep,
) -> AssetVersionRead:
    from app.director.creative_goal_flows import reconcile_asset_adoption

    project = await ProjectService(session).get_project_for_owner(project_id=project_id, actor=user)
    await session.scalar(select(Project.id).where(Project.id == project.id).with_for_update())
    version = await AssetVersionService(session).reject(
        project_id=project_id, asset_id=asset_id, version_id=version_id, actor=user
    )
    await reconcile_asset_adoption(session, project=project, actor=user, version_id=version_id)
    await session.commit()
    return _version_read(version)
