"""Freeze and persist real per-input source facts without a Provider request."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest
from app.assets.from_artifact_service import read_verified_production_sources
from app.assets.models import Asset
from app.assets.source_use import SourceUseService, vision_source_revisions
from app.assets.source_use_models import ArtifactSourceUse
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.production_source_use import (
    freeze_media_production_sources,
    persist_production_artifact,
)
from app.production.service import GraphService
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.execution_identity import ExecutionIdentityReference, ExecutionIdentitySnapshot
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import ProviderConnectionRevision, ProviderModelBinding
from app.shared.db import set_rls_context
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import PRODUCTION_SOURCE_GRANTS, media_completion_grants
from app.storage.minio_store import StoredObject
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_asset_adoption_pg import AdoptionWorld
from test_asset_adoption_pg import world as world
from test_director_agent_http_pg import HttpDatabase
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import _async_url
from test_director_turn_lifecycle_pg import pytestmark as pytestmark
from tests.unit.model_infra_fixture import seed_model_infra


def _hash(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@pytest.mark.parametrize("kind", ["image", "video"])
async def test_result_and_frozen_source_use_edges_are_one_transaction(
    world, http_database: HttpDatabase, kind
):
    w: AdoptionWorld = world
    project, owner = w.project, w.owner
    async with w.admin() as db:
        await seed_model_infra(db, project=project, user=owner)
        profile = await db.scalar(
            select(ProductionModelProfile).where(
                ProductionModelProfile.project_id == project.id,
            )
        )
        assert profile is not None
        binding_id = (
            profile.image_model_binding_id if kind == "image" else profile.video_model_binding_id
        )
        binding = await db.get(ProviderModelBinding, binding_id)
        assert binding is not None
        entry = await db.get(ModelCatalogEntry, binding.catalog_entry_id)
        revision = await db.scalar(
            select(ProviderConnectionRevision).where(
                ProviderConnectionRevision.connection_id == binding.connection_id,
            )
        )
        assert entry is not None and revision is not None
        source = Artifact(
            project_id=project.id,
            artifact_type="image",
            storage_state="available",
            mime_type="image/png",
            object_key=f"fixtures/{uuid4()}.png",
            content_hash=_hash("private source"),
            byte_size=512,
        )
        target = Asset(project_id=project.id, kind=kind, name="合成验收目标", status="draft")
        db.add_all([source, target])
        await db.flush()
        grant = await SourceUseService(db, project=project, actor=owner).declare(
            artifact_id=source.id,
            allowed_uses=["creation", "external_processing"],
            statement="隔离合成用途",
            request_key="original-source",
        )
        node_type = "keyframe" if kind == "image" else "video"
        graphs = GraphService(db)
        graph = await graphs.create_graph(
            project_id=project.id,
            scope_type="asset",
            scope_entity_id=target.id,
            template_key="asset-image-v1",
            created_by=owner.id,
            definition={"nodes": [{"key": node_type, "type": node_type}], "edges": []},
        )
        assert graph.current_version_id is not None
        materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
        node = materialized.nodes[node_type]
        reference = ExecutionIdentityReference(
            role="first_frame" if kind == "video" else "reference_image",
            artifact_id=source.id,
            mime_type=source.mime_type,
            fingerprint=source.content_hash,
        )
        identity = ExecutionIdentitySnapshot(
            requested_model=binding.model_id,
            resolved_model=binding.model_id,
            resolution_source="project",
            provider_model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            model_revision=entry.model_revision,
            manifest_hash=entry.contract_manifest_hash,
            invoke_model_value=binding.invoke_model_value,
            connection_id=binding.connection_id,
            connection_revision_id=revision.id,
            credential_revision_id=revision.credential_revision_id,
            capability=f"{kind}.generate",
            mode_id="i2v" if kind == "video" else "reference_image",
            request_fingerprint=_hash("frozen request"),
            resolved_references=[reference],
        ).model_dump(mode="json")
        pending = NodeRun(
            project_id=project.id,
            graph_node_id=node.id,
            graph_version_id=materialized.version.id,
            status="running",
            started_at=datetime.now(UTC),
            created_by=owner.id,
            input_snapshot={"execution_identity": identity},
            idempotency_key="issued-original",
            input_hash=_hash("accepted user decision"),
        )
        db.add(pending)
        await db.commit()

    engine = create_async_engine(
        _async_url(http_database.name),
        connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    app = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with app() as db:
            assert await db.scalar(text("SELECT current_user")) == "dramaforge_app"
            await set_rls_context(
                db, user_id=owner.id, workspace_id=project.workspace_id, project_id=project.id
            )
            chosen = await freeze_media_production_sources(
                db,
                project_id=project.id,
                references=[reference],
                allow_undeclared=False,
            )
            assert chosen == [
                {
                    "artifact_id": str(source.id),
                    "content_hash": source.content_hash,
                    "role": reference.role,
                    "input_role": "reference:0",
                    "source_revisions": {str(grant.subject_id): str(grant.id)},
                }
            ]
            run = await db.get(NodeRun, pending.id)
            assert run is not None
            run.input_snapshot = {**run.input_snapshot, PRODUCTION_SOURCE_GRANTS: chosen}
            op = ProviderOperation(
                node_run_id=run.id,
                attempt_no=run.attempt_no,
                purpose="primary",
                status="submitted",
                operation_kind=f"{node_type}.generate",
                actual_provider=revision.provider_type,
                actual_model=binding.invoke_model_value,
                protocol_profile=revision.protocol_profile,
                request_fingerprint=identity["request_fingerprint"],
                connection_id=binding.connection_id,
                provider_connection_revision_id=revision.id,
                credential_revision_id=revision.credential_revision_id,
                model_binding_id=binding.id,
                catalog_entry_id=entry.id,
                capability_manifest_hash=entry.contract_manifest_hash,
                selection_plan={"execution_identity": identity},
                request_summary={"execution_identity": identity, PRODUCTION_SOURCE_GRANTS: chosen},
                execution_path_version="unified-v1",
                provider_operation_id=f"isolated-issued:{run.id}",
            )
            db.add(op)
            await db.commit()

        async with w.admin() as db:
            withdrawn = await SourceUseService(db, project=project, actor=owner).declare(
                artifact_id=source.id,
                state="revoked",
                expected_version=grant.result_version,
                allowed_uses=[],
                statement="撤回",
                request_key="withdraw-after-acceptance",
            )
            assert withdrawn.id != grant.id
            old = Artifact(
                project_id=project.id,
                artifact_type=kind,
                storage_state="available",
                mime_type="image/png" if kind == "image" else "video/mp4",
                object_key=f"fixtures/{uuid4()}-historic",
                content_hash=_hash("prior imported bytes"),
                byte_size=800,
            )
            db.add(old)
            await db.commit()

        async with app() as db:
            await set_rls_context(
                db,
                user_id=owner.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            run = await db.get(NodeRun, pending.id)
            provider_op = await db.get(ProviderOperation, op.id)
            assert run is not None and provider_op is not None
            with pytest.raises(ValidationAppError) as duplicate:
                await persist_production_artifact(
                    db,
                    run=run,
                    artifact_type=kind,
                    grants=media_completion_grants(run.input_snapshot, provider_op.request_summary),
                    stored=StoredObject(
                        old.object_key, old.content_hash, old.byte_size, old.mime_type
                    ),
                )
            assert duplicate.value.details["code"] == "PRODUCTION_SOURCE_EVIDENCE_INVALID"
            historic = await db.get(Artifact, old.id)
            assert historic is not None and historic.produced_by_run_id is None
            assert (
                await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.artifact_id == old.id,
                    )
                )
                == 0
            )

        stored = StoredObject(
            object_key=f"fixtures/{uuid4()}",
            content_hash=_hash("original generated output"),
            mime_type="image/png" if kind == "image" else "video/mp4",
            byte_size=800,
        )
        for rollback in (True, False):
            async with app() as db:
                await set_rls_context(
                    db,
                    user_id=owner.id,
                    workspace_id=project.workspace_id,
                    project_id=project.id,
                )
                run = await db.get(NodeRun, pending.id)
                provider_op = await db.get(ProviderOperation, op.id)
                assert run is not None and provider_op is not None
                original = media_completion_grants(run.input_snapshot, provider_op.request_summary)
                artifact = await persist_production_artifact(
                    db,
                    run=run,
                    artifact_type=kind,
                    stored=stored,
                    grants=original,
                )
                run.status = "completed"
                run.result_artifact_id = artifact.id
                run.output_summary = {
                    "artifact_id": str(artifact.id),
                    "content_hash": artifact.content_hash,
                }
                provider_op.status = "succeeded"
                provider_op.completed_at = datetime.now(UTC)
                await db.flush()
                previous = (
                    await db.scalars(
                        select(ArtifactSourceUse).where(
                            ArtifactSourceUse.artifact_id == artifact.id,
                        )
                    )
                ).one()
                assert (
                    previous.source_revision_id == grant.id
                    and previous.consumer_node_run_id == run.id
                )
                assert await read_verified_production_sources(db, project.id, [artifact.id]) == {
                    artifact.id: (source.id,),
                }
                if rollback:
                    await db.rollback()
                else:
                    await db.commit()
            async with w.admin() as db:
                assert await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.project_id == project.id,
                    )
                ) == (0 if rollback else 1)
                visible = await db.scalar(
                    select(Artifact.id).where(Artifact.object_key == stored.object_key)
                )
                assert (visible is None) == rollback
        async with app() as db:
            await set_rls_context(
                db,
                user_id=owner.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            run = await db.get(NodeRun, pending.id)
            provider_op = await db.get(ProviderOperation, op.id)
            assert (
                run is not None and provider_op is not None and run.result_artifact_id is not None
            )
            replayed = await persist_production_artifact(
                db,
                run=run,
                artifact_type=kind,
                stored=stored,
                grants=media_completion_grants(run.input_snapshot, provider_op.request_summary),
            )
            assert replayed.id == run.result_artifact_id
            assert (
                await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.artifact_id == replayed.id,
                    )
                )
                == 1
            )
            with pytest.raises(ValidationAppError) as refused:
                await vision_source_revisions(db, project_id=project.id, artifact_ids=[replayed.id])
            assert refused.value.details["code"] == "SOURCE_USE_BLOCKED"
    finally:
        await engine.dispose()
