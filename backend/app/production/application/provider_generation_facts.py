"""Materialized production evidence for the model-bindings settings read."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import Project
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.providers.models import ProviderModelBinding


class ProviderGenerationFacts:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def verified_binding_ids(
        self,
        *,
        workspace_id: UUID,
        connection_id: UUID,
        revision_id: UUID,
        credential_revision_id: UUID | None,
        provider_type: str,
        protocol_profile: str,
    ) -> set[UUID]:
        """Read existing facts in the caller's workspace transaction; never promote a binding."""
        statement = (
            select(ProviderModelBinding.id)
            .join(ProviderOperation, ProviderOperation.model_binding_id == ProviderModelBinding.id)
            .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
            .join(Project, Project.id == NodeRun.project_id)
            .join(Artifact, Artifact.id == NodeRun.result_artifact_id)
            .where(
                ProviderModelBinding.workspace_id == workspace_id,
                ProviderModelBinding.connection_id == connection_id,
                Project.workspace_id == workspace_id,
                Artifact.project_id == Project.id,
                Project.deleted_at.is_(None),
                Artifact.produced_by_run_id == NodeRun.id,
                Artifact.storage_state == "available",
                Artifact.deleted_at.is_(None),
                Artifact.byte_size > 0,
                NodeRun.status.in_({"completed", "completed_after_cancel"}),
                ProviderOperation.status == "succeeded",
                ProviderOperation.execution_path_version == "unified-v1",
                ProviderOperation.connection_id == connection_id,
                ProviderOperation.provider_connection_revision_id == revision_id,
                ProviderOperation.credential_revision_id.is_not_distinct_from(
                    credential_revision_id
                ),
                ProviderOperation.actual_provider == provider_type,
                ProviderOperation.protocol_profile == protocol_profile,
                ProviderOperation.actual_model == ProviderModelBinding.invoke_model_value,
                ProviderOperation.catalog_entry_id == ProviderModelBinding.catalog_entry_id,
                ProviderOperation.capability_manifest_hash
                == ProviderModelBinding.capability_manifest_hash,
            )
            .distinct()
        )
        return set(await self._session.scalars(statement))
