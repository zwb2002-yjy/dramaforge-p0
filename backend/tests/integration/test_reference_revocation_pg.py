"""An existing Provider URL obeys committed source declarations at read time."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.api.v1.provider_references import provider_reference_get, provider_reference_head
from app.assets.source_use import SourceUseService
from app.config import Settings
from app.execution.models import Artifact, NodeRun
from app.providers.destinations import DestinationService
from app.providers.models import ArtifactReferenceToken, ProviderConnectionRevision
from app.providers.reference_delivery import issue_artifact_reference, resolve_public_reference
from app.shared.db import set_rls_context
from app.shared.errors import NotFoundError
from app.storage.minio_store import get_object_store
from sqlalchemy import select, text
from starlette.requests import Request
from test_phase5_restart_recovery_pg import pg_session as pg_session
from test_phase5_restart_recovery_pg import pytestmark as pytestmark
from test_project_egress_pg import egress_database, migration

from fixtures.final_film_seed import _seed_renderable_final_film
from fixtures.public_asset_seed import seed_generated_artifact_lineage
from fixtures.reference_delivery_seed import seed_reference_delivery


@pytest.mark.parametrize("public", [False, True], ids=["private", "published"])
async def test_token_rechecks_source_lineage_before_object_io(pg_session, monkeypatch, public):
    db = pg_session
    project, owner, _, _, videos = await _seed_renderable_final_film(db)
    source = videos[0]
    consumer = (await db.scalars(select(NodeRun).where(NodeRun.project_id == project.id))).first()
    assert consumer is not None
    store = get_object_store()
    data = b"synthetic derivative"
    blob = await store.put_bytes(object_key=f"fixture/{uuid4()}", data=data, mime_type="image/png")
    derived = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=blob.object_key,
        content_hash=blob.content_hash,
        byte_size=blob.byte_size,
        mime_type=blob.mime_type,
        produced_by_run_id=consumer.id,
    )
    db.add(derived)
    await db.flush()
    producer = consumer
    if public:
        producer = await seed_generated_artifact_lineage(
            db, project=project, owner=owner, artifact=derived,
        )
    service = SourceUseService(db, project=project, actor=owner)
    declaration = await service.declare(
        artifact_id=source.id,
        expected_version=0,
        state="declared",
        allowed_uses=["creation", "external_processing", "library_reference"],
        statement="Synthetic fixture",
        request_key="permit",
    )
    await service.record_artifact_source_use(
        artifact_id=derived.id,
        source_subject_id=declaration.subject_id,
        source_project_id=project.id,
        source_revision_id=declaration.id,
        consumer_node_run_id=producer.id,
        input_role="test",
    )
    reference_scope = {}
    if public:
        from app.assets.models import Asset, AssetVersion, AssetVersionReference
        from app.assets.public_assets import (
            ProjectPublicAssetLinkService,
            PublicAssetService,
            PublicDisplay,
        )

        asset = Asset(
            project_id=project.id, kind="image", name="Fixture", description="", status="active"
        )
        db.add(asset)
        await db.flush()
        version = AssetVersion(
            project_id=project.id,
            asset_id=asset.id,
            version_number=1,
            kind="image",
            name="Fixture",
            description="",
            status="formal",
            created_by=owner.id,
        )
        db.add(version)
        await db.flush()
        asset.current_version_id = version.id
        db.add(
            AssetVersionReference(
                project_id=project.id,
                asset_version_id=version.id,
                artifact_id=derived.id,
                reference_role="primary",
                label="",
                sort_order=0,
            )
        )
        await db.flush()
        db.info["selected_workspace_id"] = project.workspace_id
        await set_rls_context(
            db, user_id=owner.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        publication = await PublicAssetService(db, actor=owner).publish(
            version.id, display=PublicDisplay(name="Fixture", description="", style_labels=[])
        )
        link, _ = await ProjectPublicAssetLinkService(
            db, actor=owner, project_id=project.id
        ).create(publication_id=publication.id, local_label="Fixture", request_key="link")
        reference_scope = {
            "publication_id": publication.id,
            "publication_item_id": publication.items[0].id,
            "public_asset_link_id": link.id,
            "owner_user_id": owner.id,
        }
    delivery = await seed_reference_delivery(db, project=project, owner=owner, source=derived)
    grant = await issue_artifact_reference(
        db,
        artifact=derived,
        project=project,
        run=delivery.run,
        authority=delivery.authority,
        **reference_scope,
        settings=Settings(
            app_env="test",
            reference_public_base_url="https://references.example",
            reference_token_ttl_seconds=600,
        ),
    )
    token = grant.url.rsplit("/", 1)[1]
    await db.commit()
    reads = []
    original = store.get_bytes

    async def counted(*, object_key):
        reads.append(object_key)
        return await original(object_key=object_key)

    monkeypatch.setattr(store, "get_bytes", counted)

    def req(method):
        return Request({"type": "http", "method": method, "path": "/reference", "headers": []})

    await db.execute(text("SET LOCAL ROLE dramaforge_app"))
    assert (await provider_reference_get(token, req("GET"), db)).body == data
    await db.commit()
    assert reads == [blob.object_key]
    await service.declare(
        artifact_id=source.id,
        expected_version=declaration.result_version,
        state="revoked",
        allowed_uses=[],
        statement="",
        request_key="withdraw",
    )
    await db.commit()
    await db.execute(text("SET LOCAL ROLE dramaforge_app"))
    for method, handler in [("GET", provider_reference_get), ("HEAD", provider_reference_head)]:
        with pytest.raises(NotFoundError):
            await handler(token, req(method), db)
    assert reads == [blob.object_key]


async def _synthetic_authorized_source(db):
    owner = User(
        email=f"reference-{uuid4()}@example.com", display_name="Fixture", password_hash="x",
    )
    db.add(owner)
    await db.flush()
    workspace = Workspace(owner_user_id=owner.id, name="Synthetic reference authorization")
    db.add(workspace)
    await db.flush()
    project = Project(
        workspace_id=workspace.id, name="Reference proof", aspect_ratio="16:9", budget_limit=0,
        work_type="single_comic",
    )
    db.add(project)
    await db.flush()
    db.info["selected_workspace_id"] = workspace.id
    blob = await get_object_store().put_bytes(
        object_key=f"fixture/{uuid4()}.png", data=b"synthetic image contents",
        mime_type="image/png",
    )
    artifact = Artifact(
        project_id=project.id, artifact_type="image", storage_state="available",
        object_key=blob.object_key, content_hash=blob.content_hash,
        mime_type=blob.mime_type, byte_size=blob.byte_size,
    )
    db.add(artifact)
    await db.flush()
    await SourceUseService(db, project=project, actor=owner).declare(
        artifact_id=artifact.id, allowed_uses=["creation", "external_processing"],
        statement="Synthetic fixture", request_key="authority-fixture",
    )
    return owner, workspace, project, artifact


@pytest.mark.parametrize("location", ["local", "external"])
async def test_token_rechecks_current_policy_and_original_destination_pg(pg_session, location):
    db = pg_session
    owner, workspace, project, artifact = await _synthetic_authorized_source(db)
    seed = await seed_reference_delivery(
        db, project=project, owner=owner, source=artifact,
        processing_location=location, allowed=True,
    )
    await db.commit()
    await db.execute(text("SET LOCAL ROLE dramaforge_app"))
    await set_rls_context(db, user_id=owner.id, workspace_id=workspace.id, project_id=project.id)
    grant = await issue_artifact_reference(
        db, artifact=artifact, project=project, run=seed.run, authority=seed.authority,
        settings=Settings(app_env="test", reference_public_base_url="https://references.example"),
    )
    token = grant.url.rsplit("/", 1)[1]
    assert not await db.scalar(text("""
        SELECT has_function_privilege('dramaforge_app',
                   'app.pre0139_artifact_reference_for_token(text)', 'EXECUTE')
    """))
    await db.commit()

    async def redeem():
        await db.execute(text("SET LOCAL ROLE dramaforge_app"))
        try:
            return await resolve_public_reference(db, token=token)
        finally:
            await db.commit()

    assert (await redeem()).content_hash == artifact.content_hash
    policy = ProjectDataPolicy(db, actor=owner, project=project)
    await policy.put(
        expected_revision=1, mode="local_only",
        allowed_destination_revision_ids=[], allowed_purposes=[],
    )
    await db.commit()
    if location == "local":
        assert (await redeem()).artifact_id == artifact.id
    else:
        with pytest.raises(NotFoundError):
            await redeem()
    await policy.put(
        expected_revision=2, mode="allowlisted",
        allowed_destination_revision_ids=[str(seed.destination.id)],
        allowed_purposes=["image_generation"],
    )
    await db.commit()
    with pytest.raises(NotFoundError):
        await redeem()
    await policy.put(
        expected_revision=3, mode="allowlisted",
        allowed_destination_revision_ids=[str(seed.destination.id)],
        allowed_purposes=["image_generation", "reference_delivery"],
    )
    await db.commit()
    assert (await redeem()).artifact_id == artifact.id
    if location == "local":
        connection = seed.connection
        previous = await db.get(ProviderConnectionRevision, seed.authority.connection_revision_id)
        db.add(ProviderConnectionRevision(
            connection_id=connection.id, revision_no=previous.revision_no + 1,
            provider_type=connection.provider_type, protocol_profile=connection.protocol_profile,
            base_url=connection.base_url, auth_mode=connection.auth_mode,
            credential_revision_id=connection.credential_id,
        ))
    else:
        successor = await DestinationService(db, actor=owner, workspace=workspace).declare(
            binding_ref=str(seed.authority.model_binding_id), expected_revision=1,
            expected_configuration_hash=seed.destination.configuration_hash,
            processing_location=location, purposes=["image_generation", "reference_delivery"],
        )
        await policy.put(
            expected_revision=4, mode="allowlisted",
            allowed_destination_revision_ids=[str(seed.destination.id), str(successor.id)],
            allowed_purposes=["image_generation", "reference_delivery"],
        )
    await db.commit()
    with pytest.raises(NotFoundError):
        await redeem()


async def test_reference_authority_migration_refuses_rollback_with_live_grants():
    async with egress_database() as (name, _engine, factory), factory() as db:
        owner, workspace, project, artifact = await _synthetic_authorized_source(db)
        protected = ArtifactReferenceToken(
            workspace_id=workspace.id, project_id=project.id, artifact_id=artifact.id,
            created_by_user_id=owner.id, token_hash=uuid4().hex * 2,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        db.add(protected)
        await db.commit()
        refused = migration(name, "downgrade", "20261125_0138")
        assert refused.returncode != 0
        assert "REFERENCE_DELIVERY_ROLLBACK_HAS_LIVE_GRANTS" in refused.stderr
        protected.expires_at = datetime.now(UTC) - timedelta(seconds=10)
        await db.commit()
        down = migration(name, "downgrade", "20261125_0138")
        assert down.returncode == 0, down.stderr
        up = migration(name, "upgrade", "head")
        assert up.returncode == 0, up.stderr
        assert await db.scalar(select(ArtifactReferenceToken.id)) == protected.id
