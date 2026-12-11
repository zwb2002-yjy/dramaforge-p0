"""Synthetic persisted production admission for reference delivery tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from app.access.egress_models import ProviderDestinationRevision
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import SourceUseRevision
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.media_egress import media_egress_preview
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.execution_identity import ExecutionIdentityReference, ExecutionIdentitySnapshot
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.providers.reference_authority import ReferenceDeliveryAuthority, freeze_reference_authority
from app.shared.production_source_evidence import (
    PRODUCTION_SOURCE_GRANTS,
    ProductionSourceGrant,
    serialized_grants,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fixtures.public_asset_seed import seed_generated_artifact_lineage


@dataclass(frozen=True)
class ReferenceDeliverySeed:
    run: NodeRun
    operation: ProviderOperation
    authority: ReferenceDeliveryAuthority
    connection: ProviderConnection
    destination: ProviderDestinationRevision


async def seed_reference_result(
    session: AsyncSession,
    *,
    project: Project,
    owner: User,
    artifact: Artifact,
    source: Artifact,
    source_revision: SourceUseRevision | None,
    inherited_revisions: tuple[SourceUseRevision, ...] = (),
) -> None:
    """Seed synthetic completed Worker facts for a reference-bearing result."""
    producer = await seed_generated_artifact_lineage(
        session,
        project=project,
        owner=owner,
        artifact=artifact,
    )
    operation = (
        await session.scalars(
            select(ProviderOperation).where(
                ProviderOperation.node_run_id == producer.id,
            )
        )
    ).one()
    reference = ExecutionIdentityReference(
        role="reference_image",
        artifact_id=source.id,
        mime_type=source.mime_type,
        fingerprint=source.content_hash,
    )
    original = ExecutionIdentitySnapshot.model_validate(
        producer.input_snapshot["execution_identity"]
    )
    identity = original.model_copy(update={
        "resolved_references": [reference], "mode_id": "text_to_image",
    }).model_dump(mode="json")
    revisions = (
        (source_revision, *inherited_revisions)
        if source_revision is not None else inherited_revisions
    )
    evidence = serialized_grants(
        [
            ProductionSourceGrant(
                artifact_id=source.id,
                content_hash=source.content_hash,
                role=reference.role,
                input_role="reference:0",
                source_revisions={rev.subject_id: rev.id for rev in revisions},
            )
        ]
    )
    producer.input_snapshot = {
        **producer.input_snapshot,
        "execution_identity": identity,
        PRODUCTION_SOURCE_GRANTS: evidence,
    }
    operation.selection_plan = {**(operation.selection_plan or {}), "execution_identity": identity}
    operation.request_summary = {
        **operation.request_summary,
        "execution_identity": identity,
        PRODUCTION_SOURCE_GRANTS: evidence,
    }
    uses = SourceUseService(session, project=project, actor=owner)
    for revision in revisions:
        await uses.record_artifact_source_use(
            artifact_id=artifact.id,
            source_subject_id=revision.subject_id,
            source_project_id=project.id,
            source_revision_id=revision.id,
            consumer_node_run_id=producer.id,
            input_role="reference:0",
        )
    await session.flush()


async def seed_reference_delivery(
    session: AsyncSession,
    *,
    project: Project,
    owner: User,
    source: Artifact,
    processing_location: Literal["local", "external"] = "external",
    allowed: bool = False,
) -> ReferenceDeliverySeed:
    session.info["selected_workspace_id"] = project.workspace_id
    await select_access_scope(session, user_id=owner.id, workspace_id=project.workspace_id,
                          project_id=project.id)
    identity = uuid4().hex
    synthetic_result = Artifact(
        project_id=project.id, object_key=f"fixture/reference-result/{identity}",
        artifact_type="image", mime_type="image/png", content_hash=identity * 2,
        byte_size=64, storage_state="available",
    )
    session.add(synthetic_result)
    await session.flush()
    run = await seed_generated_artifact_lineage(
        session, project=project, owner=owner, artifact=synthetic_result,
    )
    await session.flush()
    operation = await session.scalar(
        select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
    )
    assert operation is not None
    connection = await session.get(ProviderConnection, operation.connection_id)
    binding = await session.get(ProviderModelBinding, operation.model_binding_id)
    revision = await session.get(
        ProviderConnectionRevision, operation.provider_connection_revision_id,
    )
    workspace = await session.get(Workspace, project.workspace_id)
    assert connection is not None and binding is not None and revision is not None
    assert workspace is not None
    if processing_location == "local":
        connection.base_url = "http://127.0.0.1:18939"
        revision = ProviderConnectionRevision(
            connection_id=connection.id, revision_no=revision.revision_no + 1,
            provider_type=connection.provider_type, protocol_profile=connection.protocol_profile,
            base_url=connection.base_url, auth_mode=connection.auth_mode,
            credential_revision_id=connection.credential_id,
        )
        session.add(revision)
        await session.flush()
        operation.provider_connection_revision_id = revision.id
    destination = await DestinationService(session, actor=owner, workspace=workspace).declare(
        binding_ref=str(binding.id), expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(binding, connection),
        processing_location=processing_location,
        purposes=["image_generation", "reference_delivery"],
    )
    # Return to the project after the workspace-scoped destination declaration.
    await select_access_scope(
        session, user_id=owner.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    policy = ProjectDataPolicy(session, actor=owner, project=project)
    if processing_location == "external":
        await policy.set_allow_external_cloud(allow_external_cloud=True)
    if allowed:
        await policy.put(
            expected_revision=0, mode="allowlisted",
            allowed_destination_revision_ids=[str(destination.id)],
            allowed_purposes=["image_generation", "reference_delivery"],
        )
    preview = await media_egress_preview(
        session, project=project, binding_id=binding.id, purpose="image_generation",
        artifact_ids=[source.id], legacy_current=not allowed,
    )
    assert not preview.blockers, preview.blockers
    admitted = preview.model_dump(mode="json")
    original = {
        **run.input_snapshot["execution_identity"],
        "connection_revision_id": str(revision.id),
        "provider_connection_revision_id": str(revision.id),
        "resolved_references": [{
            "role": "reference_image", "artifact_id": str(source.id),
            "mime_type": source.mime_type, "fingerprint": source.content_hash,
        }],
    }
    run.input_snapshot = {**run.input_snapshot, "execution_identity": original, "egress": admitted}
    operation.selection_plan = {"execution_identity": original}
    operation.request_summary = {
        **operation.request_summary, "execution_identity": original, "egress_admission": admitted,
    }
    await session.flush()
    authority = await freeze_reference_authority(
        session, project=project, binding_id=binding.id, connection_revision_id=revision.id,
        production_purpose="image_generation", frozen_egress=admitted,
    )
    return ReferenceDeliverySeed(run, operation, authority, connection, destination)
