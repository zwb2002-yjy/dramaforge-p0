"""One synthetic formal asset and its fixed reference for library read tests."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Episode, Scene, Shot
from app.assets.voice import VoiceExecutionSpec
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.delivery_graph import FINAL_FILM_NODE, delivery_graph
from app.production.service import GraphService
from app.providers.catalog_loader import ModelCatalogLoader, hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.execution_contract import freeze_execution_contract
from app.providers.execution_identity import ExecutionIdentitySnapshot
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.security.models import EncryptedProviderCredential
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed_asset(
    session,
    *,
    project: Project,
    owner: User,
    media_kind: str = "image",
    seed_lineage: bool = True,
) -> tuple[AssetVersion, Artifact]:
    mime, extension = {
        "image": ("image/png", "png"),
        "video": ("video/mp4", "mp4"),
        "audio": ("audio/wav", "wav"),
    }[media_kind]
    artifact = Artifact(
        project_id=project.id,
        artifact_type=media_kind,
        object_key=f"tmp/{uuid4().hex}.{extension}",
        content_hash=uuid4().hex * 2,
        mime_type=mime,
        storage_state="available",
        byte_size=16,
        width=1024 if media_kind != "audio" else None,
        height=768 if media_kind != "audio" else None,
    )
    session.add(artifact)
    await session.flush()
    asset = Asset(
        project_id=project.id,
        kind="character" if media_kind == "image" else media_kind,
        name="古桥匠人",
        description="",
        status="active",
        version=1,
    )
    session.add(asset)
    await session.flush()
    version = AssetVersion(
        project_id=project.id,
        asset_id=asset.id,
        version_number=1,
        kind=asset.kind,
        name="古桥匠人",
        description="",
        status="formal",
        created_by=owner.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    session.add(
        AssetVersionReference(
            project_id=project.id,
            asset_version_id=version.id,
            artifact_id=artifact.id,
            reference_role="primary",
            label="primary",
            sort_order=0,
        )
    )
    if seed_lineage:
        await seed_generated_artifact_lineage(
            session,
            project=project,
            owner=owner,
            artifact=artifact,
            asset_id=asset.id,
        )
    await session.commit()
    await select_access_scope(
        session,
        user_id=owner.id,
        workspace_id=project.workspace_id,
        project_id=project.id,
    )
    return version, artifact


async def seed_media_run(
    session: AsyncSession,
    *,
    project: Project,
    owner: User,
    artifact: Artifact,
    node_type: str,
    asset_id: UUID | None = None,
    shot_id: UUID | None = None,
) -> NodeRun:
    """Seed an original result on the appropriate graph without dispatching a job."""
    if node_type == "export":
        _, materialized = await delivery_graph(session, project_id=project.id, actor_id=owner.id)
        node = materialized.nodes[FINAL_FILM_NODE]
        scope = {"project_id": str(project.id)}
    else:
        scope_type, scope_entity_id = "asset", asset_id
        if asset_id is None:
            scope_type = "shot"
            if shot_id is None:
                shot_id = await _seed_shot(session, project)
            shot = await session.get(Shot, shot_id)
            assert shot is not None and shot.project_id == project.id
            scope_entity_id = shot_id
        assert scope_entity_id is not None
        node_key = "image" if scope_type == "asset" and node_type == "keyframe" else node_type
        graphs = GraphService(session)
        graph = await graphs.create_graph(
            project_id=project.id,
            scope_type=scope_type,
            scope_entity_id=scope_entity_id,
            template_key="asset-image-v1" if asset_id else "public-asset-fixture",
            created_by=owner.id,
            definition={"nodes": [{"key": node_key, "type": node_type}], "edges": []},
        )
        assert graph.current_version_id is not None
        version = await graphs.publish(version_id=graph.current_version_id, published_by=owner.id)
        materialized = await graphs.materialize_definition(version_id=version.id)
        node = materialized.nodes[node_key]
        scope = {f"{scope_type}_id": str(scope_entity_id)}
    moment = datetime.now(UTC)
    fingerprint = sha256(f"fixture:{artifact.id}:{node_type}".encode()).hexdigest()
    run = NodeRun(
        project_id=project.id,
        graph_version_id=materialized.version.id,
        graph_node_id=node.id,
        idempotency_key=f"public-fixture:{artifact.id}",
        input_hash=fingerprint,
        status="completed",
        result_artifact_id=artifact.id,
        started_at=moment,
        finished_at=moment,
        created_by=owner.id,
        input_snapshot={
            **scope,
            "project_id": str(project.id),
            "node_key": node.node_key,
            "stage": node_type,
            "professional_unified": True,
            "execution_path": "unified-v1",
        },
        output_summary={"artifact_id": str(artifact.id), "content_hash": artifact.content_hash},
    )
    session.add(run)
    await session.flush()
    artifact.produced_by_run_id = run.id
    node.latest_successful_run_id = run.id
    return run


async def _seed_shot(session: AsyncSession, project: Project) -> UUID:
    number = await session.scalar(
        select(func.max(Episode.episode_number)).where(
            Episode.project_id == project.id,
        )
    )
    episode = Episode(project_id=project.id, episode_number=(number or 0) + 1)
    session.add(episode)
    await session.flush()
    scene = Scene(episode_id=episode.id, scene_number=1, location_name="Fixture", time_of_day="day")
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id, scene_id=scene.id, shot_number=1, visual_description="Fixture"
    )
    session.add(shot)
    await session.flush()
    return shot.id


async def seed_generated_artifact_lineage(
    session: AsyncSession,
    *,
    project: Project,
    owner: User,
    artifact: Artifact,
    asset_id: UUID | None = None,
    shot_id: UUID | None = None,
) -> NodeRun:
    """Give a synthetic stored result internally consistent generation evidence."""
    media_type, node_type, catalog_model = {
        "image": ("image", "keyframe", "agnes-image-2.1-flash"),
        "video": ("video", "video", "agnes-video-2.5-flash"),
        "audio": ("voice", "voice", "@contract/openai-speech-wav"),
    }[artifact.artifact_type]
    manifest = next(
        row.as_dict() for row in ModelCatalogLoader().load() if row.identity[2] == catalog_model
    )
    model_revision = f"fixture-{uuid4().hex}"
    manifest["model_revision"] = model_revision
    provider, protocol = manifest["provider_type"], manifest["protocol_profile"]
    entry = ModelCatalogEntry(
        provider_type=provider,
        protocol_profile=protocol,
        model_id=catalog_model,
        model_revision=model_revision,
        display_name="Synthetic publication fixture",
        media_kind=media_type,
        catalog_source=manifest["catalog_source"],
        capability_manifest_json=manifest,
        option_schema_json=manifest["option_schema"],
        contract_manifest_hash=hash_manifest(manifest),
    )
    predecessor = await session.scalar(
        select(EncryptedProviderCredential)
        .where(
            EncryptedProviderCredential.workspace_id == project.workspace_id,
            EncryptedProviderCredential.provider == provider,
        )
        .order_by(EncryptedProviderCredential.revision_no.desc())
        .limit(1)
    )
    credential = EncryptedProviderCredential(
        workspace_id=project.workspace_id,
        provider=provider,
        revision_no=1 if predecessor is None else predecessor.revision_no + 1,
        supersedes_id=predecessor.id if predecessor is not None else None,
        ciphertext="synthetic-fixture-not-a-key",
        key_version="fixture",
    )
    session.add_all([entry, credential])
    await session.flush()
    connection = ProviderConnection(
        workspace_id=project.workspace_id,
        provider_type=provider,
        protocol_profile=protocol,
        display_name="Synthetic publication fixture",
        base_url="https://provider.invalid",
        credential_id=credential.id,
        credential_revision=credential.revision_no,
        created_by=owner.id,
        updated_by=owner.id,
        enabled=True,
        verification_status="verified",
    )
    session.add(connection)
    await session.flush()
    revision = ProviderConnectionRevision(
        connection_id=connection.id,
        provider_type=provider,
        protocol_profile=protocol,
        base_url=connection.base_url,
        credential_revision_id=credential.id,
    )
    invocation_model = "synthetic-speech-model" if media_type == "voice" else catalog_model
    binding = ProviderModelBinding(
        workspace_id=project.workspace_id,
        connection_id=connection.id,
        media_type=media_type,
        model_id=invocation_model,
        purpose=node_type,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id=invocation_model,
        invoke_model_value=invocation_model,
        created_by=owner.id,
        updated_by=owner.id,
        enabled=True,
        documented=True,
        account_verified=True,
        contract_tested=True,
        quality_gated=True,
    )
    session.add_all([revision, binding])
    await session.flush()
    run = await seed_media_run(
        session,
        project=project,
        owner=owner,
        artifact=artifact,
        node_type=node_type,
        asset_id=asset_id,
        shot_id=shot_id,
    )
    evidence: dict[str, object]
    selection = None
    path = "unified-v1"
    if media_type == "voice":
        voice = VoiceExecutionSpec(
            engine="voice_model",
            voice="fixture",
            provider_type=provider,
            engine_version=f"voice-model:{entry.contract_manifest_hash[:12]}",
            model_id=invocation_model,
            protocol_profile=protocol,
            manifest_hash=entry.contract_manifest_hash,
            binding_id=binding.id,
            connection_revision_id=revision.id,
        )
        path = voice.engine_version
        evidence = {"voice_execution": voice.model_dump(mode="json")}
    else:
        frozen = ExecutionIdentitySnapshot(
            requested_model=invocation_model,
            resolved_model=invocation_model,
            resolution_source="project",
            provider_model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            model_revision=entry.model_revision,
            manifest_hash=entry.contract_manifest_hash,
            invoke_model_value=invocation_model,
            connection_id=connection.id,
            connection_revision_id=revision.id,
            credential_revision_id=credential.id,
            capability="image.generate" if media_type == "image" else "video.generate",
            mode_id="t2i_basic" if media_type == "image" else "text_to_video",
            request_fingerprint=run.input_hash,
            execution_contract=freeze_execution_contract(
                provider_type=provider,
                protocol_profile=protocol,
                product_policy={"fixture": True},
            ),
        ).model_dump(mode="json")
        evidence = {"execution_identity": frozen}
        selection = evidence.copy()
    run.input_snapshot = {**run.input_snapshot, **evidence}
    session.add(
        ProviderOperation(
            node_run_id=run.id,
            attempt_no=run.attempt_no,
            purpose="primary",
            operation_kind=f"{node_type}.generate",
            actual_provider=provider,
            actual_model=invocation_model,
            protocol_profile=protocol,
            status="succeeded",
            request_fingerprint=run.input_hash,
            connection_id=connection.id,
            provider_connection_revision_id=revision.id,
            credential_revision_id=credential.id,
            model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            capability_manifest_hash=entry.contract_manifest_hash,
            execution_path_version=path,
            provider_operation_id=f"synthetic-result-{artifact.id}",
            selection_plan=selection,
            request_summary=evidence,
            response_summary={"status": "succeeded", "local": False, **evidence},
            submitted_at=run.started_at,
            completed_at=run.finished_at,
        )
    )
    await session.flush()
    return run
