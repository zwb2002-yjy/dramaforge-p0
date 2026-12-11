"""Frozen server-side destination identity for Provider reference delivery."""

from __future__ import annotations

from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.egress_admission import AdmissionDecision, EgressAdmission
from app.access.egress_models import PROCESSING_LOCATIONS, ProviderDestinationRevision
from app.access.models import Project
from app.providers.destinations import destination_configuration_hash
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.shared.errors import ValidationAppError

ReferenceProductionPurpose = Literal["image_generation", "video_generation"]
ReferenceProcessingLocation = Literal["local", "external", "unknown"]


class ReferenceDeliveryAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model_binding_id: UUID
    connection_revision_id: UUID
    destination_revision_id: UUID
    processing_location: ReferenceProcessingLocation
    production_purpose: ReferenceProductionPurpose
    model_id: str
    invoke_model_value: str
    catalog_entry_id: UUID
    manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    def purposes(self) -> list[str]:
        return [self.production_purpose, "reference_delivery"]


def _unavailable() -> ValidationAppError:
    return ValidationAppError(
        "当前引用缺少有效的冻结目的地或模型连接身份",
        details={"code": "REFERENCE_DESTINATION_UNAVAILABLE"},
    )


def matches_admitted_reference_destination(
    evidence: object, *, destination_id: UUID, location: str, purpose: str,
) -> bool:
    if not isinstance(evidence, dict):
        return False
    source = evidence.get("source_eligibility")
    return (
        evidence.get("blockers") == []
        and isinstance(source, dict) and source.get("allowed") is True
        and evidence.get("purpose") == purpose
        and evidence.get("destination_revision_id") == str(destination_id)
        and evidence.get("actual_processing_location") == location
    )


async def _declared_destination(
    session: AsyncSession,
    *,
    project: Project,
    binding_id: UUID,
    connection_revision_id: UUID,
) -> tuple[ProviderModelBinding, ProviderDestinationRevision]:
    pair = (await session.execute(
        select(ProviderModelBinding, ProviderConnection)
        .join(ProviderConnection, ProviderConnection.id == ProviderModelBinding.connection_id)
        .where(
            ProviderModelBinding.id == binding_id,
            ProviderModelBinding.workspace_id == project.workspace_id,
            ProviderConnection.workspace_id == project.workspace_id,
            ProviderModelBinding.enabled.is_(True), ProviderConnection.enabled.is_(True),
        )
        .execution_options(populate_existing=True)
    )).one_or_none()
    if pair is None or project.deleted_at is not None:
        raise _unavailable()
    binding, connection = pair
    revision = await session.scalar(
        select(ProviderConnectionRevision)
        .where(ProviderConnectionRevision.connection_id == connection.id)
        .order_by(ProviderConnectionRevision.revision_no.desc()).limit(1)
    )
    destination = await session.scalar(
        select(ProviderDestinationRevision)
        .where(
            ProviderDestinationRevision.workspace_id == project.workspace_id,
            ProviderDestinationRevision.binding_ref == str(binding.id),
        )
        .order_by(ProviderDestinationRevision.revision.desc()).limit(1)
    )
    if (
        revision is None or revision.id != connection_revision_id
        or revision.credential_revision_id != connection.credential_id
        or revision.provider_type != connection.provider_type
        or revision.protocol_profile != connection.protocol_profile
        or revision.base_url != connection.base_url or revision.auth_mode != connection.auth_mode
        or revision.gateway_ref != connection.gateway_ref or destination is None
        or destination.processing_location not in PROCESSING_LOCATIONS
        or destination.configuration_hash != destination_configuration_hash(binding, connection)
        or destination.route_manifest.get("primary_origin") != destination.upstream_origin
        or destination.route_manifest.get("model_id") != binding.model_id
        or destination.route_manifest.get("purpose") != binding.purpose
        or destination.route_manifest.get("protocol") != connection.protocol_profile
        or (destination.processing_location == "local"
            and destination.location_evidence.get("origin_class") != "private")
    ):
        raise _unavailable()
    return binding, destination


async def freeze_reference_authority(
    session: AsyncSession,
    *,
    project: Project,
    binding_id: UUID,
    connection_revision_id: UUID,
    production_purpose: ReferenceProductionPurpose,
    frozen_egress: object,
) -> ReferenceDeliveryAuthority:
    """Use the same destination the user previewed and the Worker actually resolved."""
    binding, destination = await _declared_destination(
        session, project=project, binding_id=binding_id,
        connection_revision_id=connection_revision_id,
    )
    if (
        not matches_admitted_reference_destination(
            frozen_egress, destination_id=destination.id,
            location=destination.processing_location, purpose=production_purpose,
        )
        or binding.catalog_entry_id is None or not binding.invoke_model_value
        or not binding.capability_manifest_hash
    ):
        raise _unavailable()
    return ReferenceDeliveryAuthority(
        model_binding_id=binding.id, connection_revision_id=connection_revision_id,
        destination_revision_id=destination.id,
        processing_location=cast(ReferenceProcessingLocation, destination.processing_location),
        production_purpose=production_purpose, model_id=binding.model_id,
        invoke_model_value=binding.invoke_model_value, catalog_entry_id=binding.catalog_entry_id,
        manifest_hash=binding.capability_manifest_hash,
    )


async def admit_reference_delivery(
    session: AsyncSession, project: Project, authority: ReferenceDeliveryAuthority,
) -> AdmissionDecision:
    binding, destination = await _declared_destination(
        session, project=project, binding_id=authority.model_binding_id,
        connection_revision_id=authority.connection_revision_id,
    )
    if (
        authority.destination_revision_id != destination.id
        or authority.processing_location != destination.processing_location
        or authority.model_id != binding.model_id
        or authority.invoke_model_value != binding.invoke_model_value
        or authority.catalog_entry_id != binding.catalog_entry_id
        or authority.manifest_hash != binding.capability_manifest_hash
        or binding.media_type != ("image" if authority.production_purpose == "image_generation"
                                  else "video")
        or not set(authority.purposes()).issubset(destination.purposes)
    ):
        raise _unavailable()
    decision = await EgressAdmission(session).decide(
        project, purpose="reference_delivery", required_purposes=authority.purposes(),
        destination_id=authority.destination_revision_id,
        processing_location=authority.processing_location,
    )
    if not decision.allowed:
        raise ValidationAppError(
            "当前项目外发策略不允许交付本次引用", details={"code": decision.reason_code},
        )
    return decision
