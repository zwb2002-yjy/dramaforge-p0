"""P4-05 WorkbenchExecutionService tests (03 §35 / 07 §16)."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from datetime import date
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.models import Episode, Scene
from app.contracts.shot_reference import ShotReferenceIntent
from app.execution.models import NodeRun, ProviderOperation
from app.production.workbench_execution import (
    WorkbenchExecutionError,
    WorkbenchExecutionInput,
    WorkbenchExecutionService,
)
from app.providers.capabilities import Capability
from app.providers.catalog_loader import CATALOG_MODELS, hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.intents import VideoGenerationIntentV1
from app.providers.models import ProviderConnection, ProviderModelBinding
from app.shared.security import hash_password
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.project_media import select_project_media
from tests.unit.model_infra_fixture import unit_video_manifest


async def _seed(
    session: AsyncSession, manifest_override: dict | None = None
) -> tuple[Project, ProviderModelBinding, User]:
    user = User(
        email=f"workbench-{uuid4().hex}@example.com",
        display_name="Workbench",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        budget_limit=0,
        allow_external_cloud=True,
    )
    session.add(project)
    await session.flush()
    manifest = manifest_override or unit_video_manifest()
    entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id="unit-agnes-video",
        model_revision=f"test-{uuid4().hex[:8]}",
        display_name="Agnes Video",
        media_kind="video",
        lifecycle="active",
        catalog_source="official_static",
        capability_manifest_json=manifest,
        option_schema_json={},
        documented_at=date.fromisoformat("2026-08-10"),
        contract_manifest_hash=hash_manifest(manifest),
    )
    session.add(entry)
    await session.flush()
    from app.security.models import EncryptedProviderCredential

    credential = EncryptedProviderCredential(
        workspace_id=workspace.id,
        provider="agnes",
        revision_no=1,
        ciphertext="isolated-test-ciphertext",
        key_version="test",
    )
    session.add(credential)
    await session.flush()
    connection = ProviderConnection(
        workspace_id=workspace.id,
        provider_type="agnes",
        display_name="Agnes",
        base_url="https://api.agnes-ai.cn",
        protocol_profile="agnes_cn_v1",
        credential_id=credential.id,
        credential_revision=1,
        enabled=True,
        verification_status="verified",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(connection)
    await session.flush()
    from app.providers.models import ProviderConnectionRevision

    revision = ProviderConnectionRevision(
        connection_id=connection.id,
        revision_no=1,
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        base_url="https://api.agnes-ai.cn",
        credential_revision_id=connection.credential_id,
    )
    session.add(revision)
    await session.flush()
    binding = ProviderModelBinding(
        workspace_id=workspace.id,
        connection_id=connection.id,
        media_type="video",
        model_id="unit-agnes-video",
        purpose="video",
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=True,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id="unit-agnes-video",
        invoke_model_value="unit-agnes-video",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(binding)
    await session.flush()
    return project, binding, user


async def _seed_scene(session: AsyncSession, project: Project) -> Scene:
    episode = Episode(project_id=project.id, episode_number=1, title="E1", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Studio",
        time_of_day="day",
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    return scene


async def _seed_image_shot(
    session: AsyncSession,
    *,
    project: Project,
    user: User,
    connection_id: object,
) -> tuple[object, object, ProviderModelBinding]:
    from app.assets.models import Shot
    from app.execution.models import Artifact

    manifest = next(item for item in CATALOG_MODELS if item["model_id"] == "agnes-image-2.1-flash")
    entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id="agnes-image-2.1-flash",
        model_revision="v2",
        display_name="Agnes Image",
        media_kind="image",
        lifecycle="active",
        catalog_source="official_static",
        capability_manifest_json=manifest,
        option_schema_json={},
        documented_at=date.fromisoformat("2026-08-19"),
        contract_manifest_hash=hash_manifest(manifest),
    )
    session.add(entry)
    await session.flush()
    binding = ProviderModelBinding(
        workspace_id=project.workspace_id,
        connection_id=connection_id,
        media_type="image",
        model_id="agnes-image-2.1-flash",
        purpose="keyframe",
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=True,
        catalog_entry_id=entry.id,
        capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id="agnes-image-2.1-flash",
        invoke_model_value="agnes-image-2.1-flash",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(binding)
    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        version=1,
        visual_description="Image shot",
        image_prompt="character walks into frame",
    )
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="e" * 64,
        mime_type="image/png",
        byte_size=1,
    )
    session.add_all([shot, artifact])
    await session.flush()
    return shot, artifact, binding


def _input(
    *,
    shot_id=None,
    stage: str = "video",
    requested_binding_id=None,
    prompt: str = "character walks into frame",
    **overrides: object,
) -> WorkbenchExecutionInput:
    kwargs: dict[str, object] = {
        "project_id": uuid4(),
        "shot_id": shot_id or uuid4(),
        "stage": stage,
        "prompt": prompt,
        "semantic_intent": {"intent": "shot_video"},
        "mode_id": "explicit_binding",
    }
    if requested_binding_id is not None:
        kwargs["requested_binding_id"] = requested_binding_id
    kwargs.update(overrides)
    return WorkbenchExecutionInput(**kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_build_plan_resolved_and_frozen(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
    )
    assert plan.resolved_model.status == "RESOLVED"
    assert plan.plan_fingerprint is not None
    assert len(plan.plan_fingerprint) == 64
    assert plan.mode_id == "explicit_binding"
    assert plan.capability == Capability.VIDEO_IMAGE_TO_VIDEO
    assert plan.connection_revision_id is not None
    assert plan.credential_revision_id is not None


@pytest.mark.asyncio
async def test_plan_rejects_unsaved_browser_prompt_and_stale_shot_version(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    runs_before = list((await session.execute(select(NodeRun))).scalars())
    with pytest.raises(WorkbenchExecutionError) as prompt_error:
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id,
                requested_binding_id=binding.id,
                prompt="unsaved browser draft",
                expected_shot_version=shot.version,
            ),
        )
    assert prompt_error.value.details["code"] == "EXECUTION_PROMPT_MISMATCH"
    with pytest.raises(WorkbenchExecutionError) as stale_error:
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id,
                requested_binding_id=binding.id,
                expected_shot_version=shot.version - 1,
            ),
        )
    assert stale_error.value.details["code"] == "SHOT_VERSION_MISMATCH"
    runs_after = list((await session.execute(select(NodeRun))).scalars())
    assert [run.id for run in runs_after] == [run.id for run in runs_before]


@pytest.mark.asyncio
async def test_build_plan_fails_closed_when_model_unavailable(session: AsyncSession) -> None:
    project, _binding, user = await _seed(session)
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError):
        await service.build_plan(
            project=project,
            execution_input=_input(requested_binding_id=uuid4()),
        )
    # no NodeRun was created
    runs = (await session.execute(select(NodeRun))).scalars().all()
    assert runs == []


@pytest.mark.asyncio
async def test_build_plan_fails_closed_on_fatal_reference_gap(session: AsyncSession) -> None:
    from app.contracts.shot_reference import ShotReferenceIntent

    project, binding, user = await _seed(session)
    shot, artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    bad_reference = ShotReferenceIntent(
        purpose="brand_new_unknown_purpose",
        artifact_id=artifact.id,
    )
    runs_before = list((await session.execute(select(NodeRun))).scalars())
    with pytest.raises(WorkbenchExecutionError, match="capability gaps"):
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id,
                requested_binding_id=binding.id,
                references=[bad_reference],
            ),
        )
    runs_after = list((await session.execute(select(NodeRun))).scalars())
    assert [run.id for run in runs_after] == [run.id for run in runs_before]


@pytest.mark.asyncio
async def test_approximate_reference_requires_preview_then_explicit_acceptance(
    session: AsyncSession,
) -> None:
    from app.contracts.shot_reference import ShotReferenceIntent

    project, video_binding, user = await _seed(session)
    shot, artifact, binding = await _seed_image_shot(
        session,
        project=project,
        user=user,
        connection_id=video_binding.connection_id,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    unaccepted = _input(
        shot_id=shot.id,
        stage="image_keyframe",
        requested_binding_id=binding.id,
        mode_id="text_to_image",
        expected_shot_version=shot.version,
        references=[ShotReferenceIntent(purpose="style", artifact_id=artifact.id)],
    )
    runs_before = list((await session.execute(select(NodeRun))).scalars())

    preview = await service.build_plan(
        project=project,
        execution_input=unaccepted,
        allow_unaccepted_approximations=True,
    )
    assert [reference.delivery for reference in preview.planned_references] == ["approximate"]
    assert preview.accepted_approximations == []
    assert [gap.severity for gap in preview.capability_gaps] == ["warning"]
    assert [run.id for run in (await session.execute(select(NodeRun))).scalars()] == [
        run.id for run in runs_before
    ]

    with pytest.raises(WorkbenchExecutionError, match="explicit acceptance"):
        await service.build_plan(project=project, execution_input=unaccepted)

    accepted = unaccepted.model_copy(update={"accept_approximations": True})
    accepted_preview = await service.build_plan(project=project, execution_input=accepted)
    assert accepted_preview.accepted_approximations == ["style"]
    assert accepted_preview.capability_gaps == []
    assert accepted_preview.plan_fingerprint != preview.plan_fingerprint

    run = await service.create_and_dispatch(project=project, execution_input=accepted)
    assert run.input_snapshot is not None
    frozen = run.input_snapshot["workbench_plan"]
    assert frozen["accepted_approximations"] == ["style"]
    assert frozen["planned_references"][0]["delivery"] == "approximate"


@pytest.mark.asyncio
async def test_reference_identity_is_hydrated_and_frozen_in_node_run_snapshot(
    session: AsyncSession,
) -> None:
    """A persisted Binding resolves to a concrete artifact before queueing."""

    project, video_binding, user = await _seed(session)
    from app.assets.models import Asset, AssetVersion, AssetVersionReference, Shot
    from app.contracts.shot_reference import ShotReferenceIntent
    from app.execution.models import Artifact
    from app.production.models import ShotReferenceBinding

    # The shared seed only needs one additional image binding to exercise the
    # keyframe path; no provider call is made by WorkbenchExecutionService.
    image_manifest = next(
        item for item in CATALOG_MODELS if item["model_id"] == "agnes-image-2.1-flash"
    )
    image_entry = ModelCatalogEntry(
        provider_type="agnes",
        protocol_profile="agnes_cn_v1",
        model_id="agnes-image-2.1-flash",
        model_revision="v2",
        display_name="Agnes Image",
        media_kind="image",
        lifecycle="active",
        catalog_source="official_static",
        capability_manifest_json=image_manifest,
        option_schema_json={},
        documented_at=date.fromisoformat("2026-08-19"),
        contract_manifest_hash=hash_manifest(image_manifest),
    )
    session.add(image_entry)
    await session.flush()
    image_binding = ProviderModelBinding(
        workspace_id=project.workspace_id,
        connection_id=video_binding.connection_id,
        media_type="image",
        model_id="agnes-image-2.1-flash",
        purpose="keyframe",
        enabled=True,
        documented=True,
        contract_tested=True,
        account_verified=True,
        quality_gated=True,
        catalog_entry_id=image_entry.id,
        capability_manifest_hash=image_entry.contract_manifest_hash,
        remote_resource_kind="model",
        remote_resource_id="agnes-image-2.1-flash",
        invoke_model_value="agnes-image-2.1-flash",
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(image_binding)
    await session.flush()

    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=11,
        version=1,
        visual_description="Reference keyframe",
        image_prompt="character walks into frame",
    )
    session.add(shot)
    await session.flush()
    asset = Asset(
        project_id=project.id,
        kind="character",
        name="Reference character",
        description="",
        status="active",
        metadata_json={},
    )
    session.add(asset)
    await session.flush()
    version = AssetVersion(
        project_id=project.id,
        asset_id=asset.id,
        version_number=1,
        kind="character",
        name="Reference character v1",
        description="",
        metadata_json={},
        status="formal",
        created_by=user.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="c" * 64,
        mime_type="image/png",
        byte_size=1,
    )
    session.add(artifact)
    await session.flush()
    session.add(
        AssetVersionReference(
            project_id=project.id,
            asset_version_id=version.id,
            artifact_id=artifact.id,
            reference_role="front_face",
            label="front",
            sort_order=0,
            metadata_json={},
        )
    )
    reference_binding = ShotReferenceBinding(
        project_id=project.id,
        shot_id=shot.id,
        stage="image",
        asset_id=asset.id,
        resolution_mode="current_formal",
        purpose="identity",
        label="Reference character",
        metadata_json={},
        created_by=user.id,
    )
    session.add(reference_binding)
    await session.flush()

    service = WorkbenchExecutionService(session, user_id=user.id)
    execution_input = _input(
        shot_id=shot.id,
        stage="image_keyframe",
        requested_binding_id=image_binding.id,
        mode_id="text_to_image",
        references=[
            ShotReferenceIntent(
                binding_id=reference_binding.id,
                purpose="identity",
                asset_version_id=version.id,
                artifact_id=artifact.id,
                mime_type="image/jpeg",  # server must hydrate the real MIME
            )
        ],
    )
    plan = await service.build_plan(project=project, execution_input=execution_input)
    assert len(plan.planned_references) == 1
    planned = plan.planned_references[0]
    assert planned.binding_id == reference_binding.id
    assert planned.artifact_id == artifact.id
    assert planned.asset_version_id == version.id
    assert planned.mime_type == artifact.mime_type
    assert planned.fingerprint == artifact.content_hash

    run = await service.create_and_dispatch(
        project=project,
        execution_input=execution_input,
    )
    snapshot = run.input_snapshot or {}
    assert snapshot["references"] == snapshot["workbench_plan"]["planned_references"]
    assert snapshot["references"][0]["artifact_id"] == str(artifact.id)

    # The single keyframe dispatch materializes the required pure prompt
    # upstream so the real Worker never sees an UPSTREAM_RUN_MISSING failure.
    runs = (await session.execute(select(NodeRun))).scalars().all()
    node_keys = {str((item.input_snapshot or {}).get("node_key")) for item in runs}
    assert {"prompt", "keyframe"} <= node_keys
    prompt_run = next(
        item for item in runs if str((item.input_snapshot or {}).get("node_key")) == "prompt"
    )
    assert prompt_run.status == "queued"
    assert prompt_run.input_snapshot is not None
    assert prompt_run.input_snapshot["source_commit"]
    ops = (await session.execute(select(ProviderOperation))).scalars().all()
    assert ops == []


@pytest.mark.asyncio
async def test_cross_project_reference_fails_before_plan_or_graph_write(
    session: AsyncSession,
) -> None:
    project, _binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    from app.execution.models import Artifact

    foreign = Artifact(
        project_id=uuid4(),
        artifact_type="image",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="d" * 64,
        mime_type="image/png",
        byte_size=1,
    )
    session.add(foreign)
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    from app.contracts.shot_reference import ShotReferenceIntent

    with pytest.raises(WorkbenchExecutionError, match="current project"):
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id,
                references=[
                    ShotReferenceIntent(
                        purpose="identity",
                        artifact_id=foreign.id,
                    )
                ],
            ),
        )
    from app.production.models import ProductionGraph

    graphs = (await session.execute(select(ProductionGraph))).scalars().all()
    assert len(graphs) == 1


@pytest.mark.asyncio
async def test_create_and_dispatch_creates_queued_node_run(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    execution_input = _input(shot_id=shot.id, requested_binding_id=binding.id)
    run = await service.create_and_dispatch(
        project=project,
        execution_input=execution_input,
    )
    assert run.status == "queued"
    assert run.input_snapshot is not None
    assert run.input_snapshot["plan_fingerprint"] is not None
    assert run.idempotency_key.startswith("workbench:video:")
    # graph was created with shot scope
    from app.production.models import ProductionGraph

    graphs = (await session.execute(select(ProductionGraph))).scalars().all()
    assert len(graphs) == 1
    assert graphs[0].scope_type == "shot"
    assert graphs[0].scope_entity_id == execution_input.shot_id
    # no provider operation created (dispatch is queue-only)
    ops = (await session.execute(select(ProviderOperation))).scalars().all()
    assert ops == []


@pytest.mark.asyncio
async def test_create_and_dispatch_bounds_long_caller_idempotency_key(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    override = "shot-production:" + ("x" * 144)
    raw = f"workbench:video:{override}"

    run = await service.create_and_dispatch(
        project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
        idempotency_key_override=override,
    )

    assert run.status == "queued"
    assert len(run.idempotency_key) <= 160
    assert run.idempotency_key == (
        f"workbench:video:sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
    )


@pytest.mark.asyncio
async def test_snapshot_contains_no_secrets(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    run = await service.create_and_dispatch(
        project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
    )
    forbidden = ("api_key", "apikey", "authorization", "ciphertext", "password", "bearer", "secret")

    def walk(value: object, path: str = "") -> list[str]:
        hits: list[str] = []
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = str(key).casefold().replace("-", "_")
                if any(frag in normalized for frag in forbidden):
                    hits.append(f"{path}.{key}")
                hits.extend(walk(child, f"{path}.{key}"))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                hits.extend(walk(child, f"{path}[{index}]"))
        return hits

    assert walk(run.input_snapshot or {}) == []


def test_service_has_no_legacy_gate_or_direct_provider_path() -> None:
    import inspect

    from app.production import workbench_execution as module

    source = inspect.getsource(module)
    # Docstring mentions are allowed; only actual usage must be absent.
    code = source.split('"""')[2] if source.startswith('"""') else source
    forbidden = (
        "require_legacy_execution_allowed(",
        "BudgetAuthorization(",
        "AgentApproval(",
        "from app.director",
        "ProviderAdapter",
        "httpx.",
    )
    hits = [token for token in forbidden if token in code]
    assert hits == []


async def _seed_video_shot(
    session: AsyncSession,
    *,
    project: Project,
    user: User,
) -> tuple[object, object]:
    """Create a Shot + keyframe artifact and mark it formal (P4-08/09)."""
    from uuid import uuid4 as _uuid4

    from app.assets.models import Shot
    from app.execution.models import Artifact, NodeRun
    from app.execution.shot_pipeline import (
        SHOT_PIPELINE_TEMPLATE_KEY,
        shot_pipeline_definition,
    )
    from app.production.formal_selection import set_formal_keyframe
    from app.production.service import GraphService

    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        version=1,
        visual_description="A video shot",
        video_prompt="character walks into frame",
    )
    session.add(shot)
    await session.flush()
    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id,
        scope_type="shot",
        scope_entity_id=shot.id,
        template_key=SHOT_PIPELINE_TEMPLATE_KEY,
        created_by=user.id,
        definition=shot_pipeline_definition(shot_id=str(shot.id)),
    )
    assert graph.current_version_id is not None
    materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
    version = await graphs.publish(version_id=materialized.version.id, published_by=user.id)
    node = materialized.nodes["keyframe"]
    run = NodeRun(
        project_id=project.id,
        graph_version_id=version.id,
        graph_node_id=node.id,
        idempotency_key=f"video-kf:{_uuid4().hex}",
        input_hash="a" * 64,
        status="running",
        input_snapshot={},
        created_by=user.id,
    )
    session.add(run)
    await session.flush()
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"obj/{_uuid4().hex}",
        content_hash="b" * 64,
        mime_type="image/png",
        byte_size=1,
        produced_by_run_id=run.id,
    )
    session.add(artifact)
    await session.flush()
    run.result_artifact_id = artifact.id
    run.status = "completed"
    await session.flush()
    from tests.formal_fixture import approve_candidate

    await approve_candidate(session, shot=shot, artifact=artifact, actor_id=user.id)
    await set_formal_keyframe(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
    )
    await session.flush()
    return shot, artifact


@pytest.mark.asyncio
async def test_video_plan_fails_closed_without_formal_keyframe(session: AsyncSession) -> None:
    """P4-09: video execution without a formal keyframe must fail closed
    (the latest image must never be used as a fallback)."""
    project, binding, user = await _seed(session)
    from app.assets.models import Shot

    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=2,
        version=1,
        visual_description="No formal keyframe yet",
        video_prompt="character walks into frame",
    )
    session.add(shot)
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError, match="formal keyframe"):
        await service.build_plan(
            project=project,
            execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
        )


@pytest.mark.asyncio
async def test_text_video_plan_needs_no_formal_keyframe(session: AsyncSession) -> None:
    from app.assets.models import Shot

    project, binding, user = await _seed(session)
    entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
    assert entry is not None
    contract = dict(
        next(item for item in CATALOG_MODELS if item["model_id"] == "@contract/sglang-h3-t2v-v1")
    )
    contract["provider_type"] = "agnes"
    contract["protocol_profile"] = "agnes_cn_v1"
    contract["model_id"] = "unit-agnes-video"
    entry.capability_manifest_json = contract
    entry.contract_manifest_hash = hash_manifest(contract)
    binding.capability_manifest_hash = entry.contract_manifest_hash
    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=3,
        version=1,
        visual_description="A text-only video shot",
        video_prompt="character walks into frame",
    )
    session.add(shot)
    await session.flush()
    plan = await WorkbenchExecutionService(session, user_id=user.id).build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id,
            requested_binding_id=binding.id,
            mode_id="text_to_video",
        ),
    )
    assert plan.capability == Capability.VIDEO_TEXT_TO_VIDEO
    assert plan.planned_references == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["last_frame", "first_last_frame"])
async def test_fl2va_plan_keeps_tail_and_formal_first_roles_distinct(
    session: AsyncSession,
    mode: str,
) -> None:
    from app.contracts.shot_reference import ShotReferenceIntent

    project, binding, user = await _seed(session)
    shot, artifact = await _seed_video_shot(session, project=project, user=user)
    entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
    assert entry is not None
    contract = dict(
        next(item for item in CATALOG_MODELS if item["model_id"] == "@contract/sglang-h3-fl2va-v1")
    )
    contract.update(
        provider_type="agnes", protocol_profile="agnes_cn_v1", model_id="unit-agnes-video"
    )
    entry.capability_manifest_json = contract
    entry.contract_manifest_hash = hash_manifest(contract)
    binding.capability_manifest_hash = entry.contract_manifest_hash
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id,
            requested_binding_id=binding.id,
            mode_id=mode,
            references=[ShotReferenceIntent(purpose="last_frame", artifact_id=artifact.id)],
        ),
    )
    roles = [reference.role for reference in plan.planned_references]
    assert roles == (["last_frame"] if mode == "last_frame" else ["first_frame", "last_frame"])
    assert plan.capability == (
        Capability.VIDEO_LAST_FRAME_TO_VIDEO
        if mode == "last_frame"
        else Capability.VIDEO_FIRST_LAST_FRAME
    )


@pytest.mark.asyncio
async def test_ref2va_plan_validates_saved_media_without_formal_keyframe(
    session: AsyncSession,
) -> None:
    from decimal import Decimal

    from app.assets.models import Shot
    from app.contracts.shot_reference import ShotReferenceIntent
    from app.execution.models import Artifact

    project, binding, user = await _seed(session)
    entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
    assert entry is not None
    contract = dict(
        next(
            item
            for item in CATALOG_MODELS
            if item["model_id"] == "@contract/sglang-h3-ref2va-v1" and item["lifecycle"] == "active"
        )
    )
    contract.update(
        provider_type="agnes", protocol_profile="agnes_cn_v1", model_id="unit-agnes-video"
    )
    entry.capability_manifest_json = contract
    entry.contract_manifest_hash = hash_manifest(contract)
    binding.capability_manifest_hash = entry.contract_manifest_hash
    scene = await _seed_scene(session, project)
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=3,
        version=1,
        visual_description="Reference shot",
        video_prompt="character walks into frame",
    )
    artifact = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="f" * 64,
        mime_type="video/mp4",
        byte_size=1,
        duration_seconds=Decimal("5"),
    )
    session.add_all([shot, artifact])
    await session.flush()
    execution_input = _input(
        shot_id=shot.id,
        requested_binding_id=binding.id,
        mode_id="omni_reference",
        references=[ShotReferenceIntent(purpose="action", artifact_id=artifact.id)],
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=execution_input)
    assert plan.capability == Capability.VIDEO_REFERENCE_TO_VIDEO
    assert [ref.role for ref in plan.planned_references] == ["reference_video"]
    from app.providers.execution_preflight import resolve_execution_model_preflight

    # Preflight uses the same exact binding, not a static name for its remote ID.

    await select_project_media(session, project.id, binding)
    await session.flush()
    preflight = await resolve_execution_model_preflight(
        session,
        project=project,
        video_mode="omni_reference",
    )
    video = next(stage for stage in preflight.stages if stage.stage == "video")
    assert video.ready is True
    assert video.contract_display_name == entry.display_name
    assert video.model_revision == entry.model_revision
    artifact.duration_seconds = Decimal("16")
    await session.flush()
    with pytest.raises(WorkbenchExecutionError, match="duration must"):
        await service.build_plan(project=project, execution_input=execution_input)


@pytest.mark.asyncio
async def test_video_plan_injects_formal_keyframe_reference(session: AsyncSession) -> None:
    project, binding, user = await _seed(session)
    shot, artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
    )
    first_frame = [r for r in plan.planned_references if r.purpose == "first_frame"]
    assert len(first_frame) == 1
    assert first_frame[0].artifact_id == artifact.id


@pytest.mark.parametrize("stage", ["image_keyframe", "video"])
async def test_preview_rejects_project_ratio_outside_model_contract_before_dispatch(
    session: AsyncSession, stage: str
) -> None:
    project, video_binding, user = await _seed(session)
    if stage == "image_keyframe":
        shot, _artifact, binding = await _seed_image_shot(
            session, project=project, user=user, connection_id=video_binding.connection_id
        )
    else:
        shot, _artifact = await _seed_video_shot(session, project=project, user=user)
        binding = video_binding
    project.aspect_ratio = "16:9"
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    command = _input(shot_id=shot.id, stage=stage, requested_binding_id=binding.id)
    existing_runs = list((await session.scalars(select(NodeRun.id))).all())
    with pytest.raises(WorkbenchExecutionError, match="aspect ratio 16:9") as error:
        await service.build_plan(project=project, execution_input=command)
    assert error.value.details == {
        "code": "MODEL_OUTPUT_ASPECT_RATIO_UNSUPPORTED",
        "aspect_ratio": "16:9",
        "supported": ["9:16"],
    }
    with pytest.raises(WorkbenchExecutionError, match="aspect ratio 16:9"):
        await service.create_and_dispatch(project=project, execution_input=command)
    assert list((await session.scalars(select(NodeRun.id))).all()) == existing_runs
    assert list((await session.scalars(select(ProviderOperation))).all()) == []


@pytest.mark.asyncio
async def test_new_contract_auto_matches_formal_and_rejects_reference_conflict(
    session: AsyncSession,
) -> None:
    from app.execution.models import Artifact

    project, binding, user = await _seed(session)
    shot, formal = await _seed_video_shot(session, project=project, user=user)
    entry = await session.get(ModelCatalogEntry, binding.catalog_entry_id)
    assert entry is not None
    manifest = deepcopy(entry.capability_manifest_json)
    manifest["operations"]["video.generate"]["input_contracts"] = {
        "formal_frame": {
            "input_slots": {"first_frame": {"minimum": 1, "maximum": 1}},
            "minimum_total_references": 1,
            "common_options": {"duration_seconds": {"type": "integer", "enum": [5], "default": 5}},
        },
        "reference_video": {
            "input_slots": {"reference_video": {"maximum": 3}},
            "minimum_total_references": 1,
        },
    }
    entry.capability_manifest_json = manifest
    entry.contract_manifest_hash = hash_manifest(manifest)
    binding.capability_manifest_hash = entry.contract_manifest_hash
    await session.flush()

    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id),
    )
    assert plan.mode_id == "formal_frame"
    assert plan.resolved_model.mode_id == "formal_frame"
    assert [ref.artifact_id for ref in plan.planned_references] == [formal.id]

    reference_video = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash="c" * 64,
        mime_type="video/mp4",
        byte_size=10,
    )
    session.add(reference_video)
    await session.flush()
    with pytest.raises(WorkbenchExecutionError, match="Formal 首帧") as error:
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id,
                requested_binding_id=binding.id,
                references=[ShotReferenceIntent(purpose="action", artifact_id=reference_video.id)],
            ),
        )
    assert error.value.details["code"] == "MODEL_INPUT_COMBINATION_UNSUPPORTED"


@pytest.mark.asyncio
async def test_frozen_effective_creative_content_enters_plan_and_run(
    session: AsyncSession,
) -> None:
    from app.director.creative_capabilities.creative_compiler import (
        CreativeCapabilityCompiler,
    )
    from app.director.creative_capabilities.freeze import freeze_shot_capabilities
    from app.director.creative_capabilities.packs_library import STYLE_PACKS
    from app.director.creative_capabilities.shot_language_library import (
        SHOT_LANGUAGE_PACKS,
    )
    from app.director.creative_capabilities.skill_library import BASELINE_SKILLS

    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    base_prompt = "lead wears a white suit; static camera; do not push in"
    shot.video_prompt = base_prompt
    shot.director_state = {
        "camera": {"movement": "static_no_push"},
        "production_design": "white suit on the lead",
    }
    scene = await session.get(Scene, shot.scene_id)
    assert scene is not None
    scene.design_state = {
        "continuity_context": {
            "scene_id": str(scene.id),
            "character_asset_versions": {},
            "wardrobe_asset_versions": {},
            "location_asset_versions": {},
            "visual_bible_revision": 2,
            "voice_design": {},
            "story_entry_state": "explicit wardrobe change to red in this scene",
            "story_exit_target": "keep red wardrobe",
            "previous_formal_evidence": [],
        }
    }
    style = next(item for item in STYLE_PACKS if item.style_key == "cinematic_realism_v1")
    style = style.model_copy(update={"production_design": "black suit on the lead"})
    shot_language = SHOT_LANGUAGE_PACKS[1].model_copy(update={"camera_motion": "dolly_in"})
    skill = next(item for item in BASELINE_SKILLS if item.skill_key == "emotional-performance-v1")
    intent = CreativeCapabilityCompiler().compile(
        user_intent={
            "production_design": "white suit on the lead",
            "camera_motion": "static_no_push",
        },
        accepted_proposal={"camera_motion": "slow_push"},
        style=style,
        shot_language=shot_language,
        skill_stack=[skill],
    )
    await freeze_shot_capabilities(
        session,
        project_id=project.id,
        shot_id=shot.id,
        intent=intent,
        actor_id=user.id,
    )
    await session.flush()

    execution_input = _input(
        shot_id=shot.id,
        requested_binding_id=binding.id,
        prompt=base_prompt,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=execution_input)
    assert "white suit on the lead" in plan.prompt
    assert "static_no_push" in plan.prompt
    assert skill.strategy in plan.prompt
    assert "black suit on the lead" not in plan.prompt
    assert "dolly_in" not in plan.prompt
    assert "slow_push" not in plan.prompt
    assert plan.semantic_intent["continuity_context"]["story_entry_state"] == (
        "explicit wardrobe change to red in this scene"
    )
    assert plan.semantic_intent["creative_value_sources"]["camera_motion"] == ("user_confirmed")

    run = await service.create_and_dispatch(
        project=project,
        execution_input=execution_input,
    )
    frozen_plan = run.input_snapshot["workbench_plan"]
    assert frozen_plan["prompt"] == plan.prompt
    assert (
        frozen_plan["semantic_intent"]["continuity_context"]
        == (plan.semantic_intent["continuity_context"])
    )

    # Resume reads the NodeRun's frozen plan, not mutable Scene/Shot state.
    scene.design_state = {
        "continuity_context": {
            "story_entry_state": "later edit: green wardrobe",
            "visual_bible_revision": 99,
        }
    }
    shot.director_state = {"camera": {"movement": "later_dolly_in"}}
    await session.flush()
    resumed = await service.get_recent_plan(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
    )
    assert len(resumed) == 1
    assert resumed[0].semantic_intent["continuity_context"]["story_entry_state"] == (
        "explicit wardrobe change to red in this scene"
    )
    assert "later edit: green wardrobe" not in resumed[0].prompt
    assert "later_dolly_in" not in resumed[0].prompt


@pytest.mark.asyncio
async def test_scene_frozen_capabilities_are_inherited_by_shots(
    session: AsyncSession,
) -> None:
    """Scene scope is the shared configuration; Shots inherit it at plan time.

    The Owner configures the Scene once.  No Shot carries a copied selection;
    the plan resolves Project + Scene + Shot and freezes that single effective
    intent into the run snapshot.
    """

    from app.director.creative_capabilities.creative_compiler import (
        CreativeCapabilityCompiler,
    )
    from app.director.creative_capabilities.freeze import freeze_scene_capabilities
    from app.director.creative_capabilities.packs_library import STYLE_PACKS
    from app.director.creative_capabilities.skill_library import BASELINE_SKILLS

    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    base_prompt = "documentary wide shot of the water town at dawn"
    shot.video_prompt = base_prompt
    shot.director_state = {}
    scene = await session.get(Scene, shot.scene_id)
    assert scene is not None
    scene.design_state = {}

    style = next(item for item in STYLE_PACKS if item.style_key == "documentary_natural_v1")
    skill = next(item for item in BASELINE_SKILLS if item.skill_key == "emotional-performance-v1")
    intent = CreativeCapabilityCompiler().compile(style=style, skill_stack=[skill])
    scene_freeze = await freeze_scene_capabilities(
        session,
        project_id=project.id,
        scene_id=scene.id,
        intent=intent,
        actor_id=user.id,
    )
    await session.flush()

    # The configuration lives on the Scene only.  The Shot keeps no copied
    # capability state, so inheritance cannot be mistaken for an override.
    assert scene_freeze.design_state["creative_capabilities"]["effective_intent"]
    assert "creative_capabilities" not in (shot.director_state or {})

    execution_input = _input(
        shot_id=shot.id,
        requested_binding_id=binding.id,
        prompt=base_prompt,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=execution_input)
    effective = plan.semantic_intent["effective_creative_intent"]
    assert skill.strategy in plan.prompt
    # The Scene's style pack content — not a Shot copy — is what the plan
    # resolves into the effective intent.
    assert effective["lighting"] == style.lighting
    assert effective["production_design"] == style.production_design
    assert (
        plan.semantic_intent["creative_snapshot_hashes"]["scene"]
        == (scene_freeze.design_state["creative_capabilities"]["compiled_hash"])
    )

    run = await service.create_and_dispatch(
        project=project,
        execution_input=execution_input,
    )
    frozen_plan = run.input_snapshot["workbench_plan"]
    assert frozen_plan["prompt"] == plan.prompt
    assert frozen_plan["semantic_intent"]["skill_guidance"][0]["skill_key"] == (
        "emotional-performance-v1"
    )


@pytest.mark.asyncio
async def test_regenerated_candidate_gets_its_own_review_run(session: AsyncSession) -> None:
    """A new media candidate must be admitted by a review of that candidate.

    The review gate binds a decision to the exact upstream Artifact.  When a
    Shot is regenerated, reusing the review run that judged the previous
    candidate leaves the new candidate with no admissible evidence: the review
    page reports missing evidence and Formal can never be reached.
    """

    project, video_binding, user = await _seed(session)
    shot, _keyframe_seed, binding = await _seed_image_shot(
        session,
        project=project,
        user=user,
        connection_id=video_binding.connection_id,
    )
    from app.execution.models import Artifact, GraphNode

    command = _input(
        project_id=project.id,
        shot_id=shot.id,
        stage="image_keyframe",
        requested_binding_id=binding.id,
        mode_id="text_to_image",
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)

    def _review_runs():
        return (
            select(NodeRun)
            .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
            .where(GraphNode.node_key == "identity_review")
            .order_by(NodeRun.attempt_no)
        )

    first_media = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="regen:keyframe:one",
    )
    await session.commit()
    first_review = (await session.execute(_review_runs())).scalars().first()
    assert first_review is not None, "the first dispatch must queue a review run"
    # The first candidate's review is finished and its evidence is stored, which
    # is exactly the state a reviewer leaves behind before regenerating.
    evidence = Artifact(
        project_id=project.id,
        artifact_type="probe",
        storage_state="available",
        object_key="projects/test/reviews/identity/probe.json",
        content_hash="identity-evidence-hash",
        mime_type="application/json",
        byte_size=128,
        produced_by_run_id=first_review.id,
    )
    session.add(evidence)
    await session.flush()
    first_review.status = "completed"
    first_review.result_artifact_id = evidence.id
    await session.commit()

    # Regeneration: a new keyframe attempt for the same Shot.
    second_media = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="regen:keyframe:two",
    )
    await session.commit()
    assert second_media.id != first_media.id

    reviews = (await session.execute(_review_runs())).scalars().all()
    assert len(reviews) == 2, "a new candidate needs a review of that candidate"
    newest = reviews[-1]
    assert newest.id != first_review.id
    assert newest.status == "queued", "the new review must actually run for the new candidate"
    assert newest.input_snapshot["upstream_node_run_id"] == str(second_media.id)
    assert newest.parent_run_id == first_review.id

    # Complete both producers before the review worker reads its input.
    from app.execution.artifact_inputs import _bind_review_input_artifacts

    for media in (first_media, second_media):
        result = Artifact(
            project_id=project.id,
            artifact_type="image",
            storage_state="available",
            object_key=f"fixture/{media.id}.png",
            content_hash=media.id.hex * 2,
            mime_type="image/png",
            byte_size=128,
            produced_by_run_id=media.id,
        )
        session.add(result)
        await session.flush()
        media.result_artifact_id = result.id
        media.status = "completed"
    await session.flush()
    review_node = await session.get(GraphNode, first_review.graph_node_id)
    assert review_node is not None
    bound = await _bind_review_input_artifacts(session, run=first_review, node=review_node)
    assert bound["upstream_node_run_id"] == str(first_media.id)
    assert bound["upstream_artifact_id"] == str(first_media.result_artifact_id)


@pytest.mark.asyncio
async def test_ensure_stage_review_run_serves_a_candidate_without_evidence(
    session: AsyncSession,
) -> None:
    """A candidate that exists without evidence can obtain its review.

    A graph published before the gate existed, or a candidate whose tail review
    was consumed by an earlier attempt, would otherwise dead-end the review page:
    no evidence means no decision can ever be recorded.
    """

    from app.execution.models import Artifact, GraphNode
    from app.production.workbench_execution import ensure_stage_review_run

    project, video_binding, user = await _seed(session)
    shot, _keyframe_seed, binding = await _seed_image_shot(
        session,
        project=project,
        user=user,
        connection_id=video_binding.connection_id,
    )
    command = _input(
        project_id=project.id,
        shot_id=shot.id,
        stage="image_keyframe",
        requested_binding_id=binding.id,
        mode_id="text_to_image",
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    media_run = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="evidence:keyframe:one",
    )
    await session.commit()

    candidate = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key="projects/test/keyframes/candidate.png",
        content_hash="candidate-hash",
        mime_type="image/png",
        byte_size=2048,
        produced_by_run_id=media_run.id,
    )
    session.add(candidate)
    await session.flush()

    review_run = await ensure_stage_review_run(
        session,
        project=project,
        shot=shot,
        artifact_id=candidate.id,
        stage="image_keyframe",
        created_by=user.id,
    )
    await session.commit()

    assert review_run.status == "queued"
    assert review_run.input_snapshot["upstream_node_run_id"] == str(media_run.id)

    # Asking again is the same review, not a second run for one candidate.
    same = await ensure_stage_review_run(
        session,
        project=project,
        shot=shot,
        artifact_id=candidate.id,
        stage="image_keyframe",
        created_by=user.id,
    )
    await session.commit()
    assert same.id == review_run.id
    review_nodes = await session.execute(
        select(NodeRun)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(GraphNode.node_key == "identity_review")
    )
    assert len(review_nodes.scalars().all()) == 1

    # An artifact without an admitted producer is refused, not silently bound.
    orphan = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key="projects/test/keyframes/orphan.png",
        content_hash="orphan-hash",
        mime_type="image/png",
        byte_size=1024,
    )
    session.add(orphan)
    await session.flush()
    with pytest.raises(WorkbenchExecutionError) as mismatch:
        await ensure_stage_review_run(
            session,
            project=project,
            shot=shot,
            artifact_id=orphan.id,
            stage="image_keyframe",
            created_by=user.id,
        )
    assert mismatch.value.details["code"] == "ARTIFACT_PRODUCER_MISSING"


@pytest.mark.asyncio
async def test_command_replay_is_frozen_and_new_keys_allocate_attempts(session, monkeypatch):
    from app.shared.errors import ConflictError

    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    command = _input(
        project_id=project.id,
        shot_id=shot.id,
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    first = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="command:one",
    )
    await session.commit()
    first_id, first_hash = first.id, first.input_hash
    second = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="command:two",
    )
    assert second.attempt_no == first.attempt_no + 1
    assert second.parent_run_id == first.id
    await session.commit()

    async def no_resolution(**kwargs):
        raise AssertionError("A committed receipt must never re-resolve the model")

    monkeypatch.setattr(service, "build_plan", no_resolution)
    binding.enabled = False
    shot.version += 1
    await session.commit()
    replay = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="command:one",
    )
    assert replay.id == first_id and replay.input_hash == first_hash
    with pytest.raises(ConflictError) as conflict:
        await service.create_and_dispatch(
            project=project,
            execution_input=command.model_copy(update={"prompt": "changed"}),
            idempotency_key_override="command:one",
        )
    assert conflict.value.details["code"] == "EXECUTION_COMMAND_REUSED"
    assert list((await session.execute(select(ProviderOperation))).scalars()) == []


async def _completed_keyframe_artifact(
    session: AsyncSession,
    *,
    project: Project,
    shot: object,
    user: User,
    source: object,
):
    """Re-home a seeded image onto a completed keyframe NodeRun of this shot.

    ``set_formal_keyframe`` accepts only an artifact whose ``produced_by_run_id``
    is a successful ``keyframe`` NodeRun inside the shot's own graph, so the
    fixture needs that lineage before it can ask the gate anything.
    """
    from app.execution.models import Artifact, NodeRun, ProviderOperation  # noqa: F401
    from app.execution.shot_pipeline import SHOT_PIPELINE_TEMPLATE_KEY, shot_pipeline_definition
    from app.production.service import GraphService

    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id,
        scope_type="shot",
        scope_entity_id=shot.id,
        template_key=SHOT_PIPELINE_TEMPLATE_KEY,
        created_by=user.id,
        definition=shot_pipeline_definition(shot_id=str(shot.id)),
    )
    assert graph.current_version_id is not None
    materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
    node = materialized.nodes["keyframe"]
    run = NodeRun(
        project_id=project.id,
        graph_version_id=graph.current_version_id,
        graph_node_id=node.id,
        idempotency_key=f"gate-kf:{uuid4().hex}",
        input_hash=hashlib.sha256(uuid4().bytes).hexdigest(),
        status="running",
        input_snapshot={
            "shot_id": str(shot.id),
            "node_key": "keyframe",
            "stage": "image_keyframe",
        },
        created_by=user.id,
    )
    session.add(run)
    await session.flush()
    source.produced_by_run_id = run.id
    run.result_artifact_id = source.id
    run.status = "completed"
    await session.flush()
    from app.execution.models import Artifact as _Artifact

    return await session.get(_Artifact, source.id)


@pytest.mark.asyncio
async def test_keyframe_dispatch_queues_the_review_that_the_formal_gate_requires(session):
    """The Formal keyframe gate must be satisfiable through the product path.

    ``set_formal_keyframe(..., )`` only admits an
    artifact whose stored human decision points at a review NodeRun that has its
    own evidence artifact. The graph a Workbench dispatch freezes must therefore
    describe the review node -- ``materialize_definition`` refuses a relational
    node the frozen definition omits -- and the review run must be queued when the
    media run is, or the gate can never be satisfied and the whole downstream
    chain (video requires a Formal keyframe) stops.

    The second half drives the review through the Worker's own execution path and
    then the product's own selection call, so it fails if the gate and the
    pipeline ever drift apart again.
    """
    from app.execution.models import Artifact, GraphNode
    from app.execution.product_path import execute_media_node_run
    from app.production.formal_selection import set_formal_keyframe
    from app.production.service import GraphService
    from app.shared.errors import ValidationAppError
    from app.storage.minio_store import reset_object_store_for_tests

    project, video_binding, user = await _seed(session)
    shot, keyframe_seed, binding = await _seed_image_shot(
        session,
        project=project,
        user=user,
        connection_id=video_binding.connection_id,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    command = _input(
        project_id=project.id,
        shot_id=shot.id,
        stage="image_keyframe",
        requested_binding_id=binding.id,
        mode_id="text_to_image",
        expected_shot_version=shot.version,
    )

    # The gate must refuse while no review exists, so the test cannot pass by
    # accident on an ungated call. A candidate is any image the keyframe NodeRun
    # of this shot produced, so the seeded artifact proves the gate's own answer
    # without running media generation.
    keyframe = await _completed_keyframe_artifact(
        session, project=project, shot=shot, user=user, source=keyframe_seed
    )
    with pytest.raises(ValidationAppError) as blocked:
        await set_formal_keyframe(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=keyframe.id,
            expected_shot_version=shot.version,
        )
    assert blocked.value.details["code"] == "REVIEW_APPROVAL_REQUIRED"
    # The gate names its own blocker: no decision yet, and (with a queued review)
    # a machine check still awaiting the person.
    assert blocked.value.details["reason"] in {
        "REVIEW_DECISION_MISSING",
        "REVIEW_AWAITING_HUMAN",
    }

    media_run = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        idempotency_key_override="gate:keyframe",
    )
    await session.commit()

    # The frozen graph carries the review node the gate reads.
    graphs = GraphService(session)
    materialized = await graphs.materialize_definition(version_id=media_run.graph_version_id)
    assert {"identity_review", "video_drift_review"} <= set(materialized.nodes)

    review_run = await session.scalar(
        select(NodeRun)
        .join(GraphNode, GraphNode.id == NodeRun.graph_node_id)
        .where(
            NodeRun.graph_version_id == media_run.graph_version_id,
            GraphNode.node_key == "identity_review",
        )
    )
    assert review_run is not None, "the keyframe dispatch must queue its review run"
    assert review_run.status == "queued"
    assert review_run.input_snapshot["node_key"] == "identity_review"
    assert review_run.input_snapshot["shot_id"] == str(shot.id)

    # The review waits for this producer even though an older image is available.
    from app.execution.artifact_inputs import _bind_review_input_artifacts

    with pytest.raises(ValidationAppError) as pending:
        await _bind_review_input_artifacts(
            session, run=review_run, node=materialized.nodes["identity_review"]
        )
    assert pending.value.details["code"] == "UPSTREAM_RUN_MISSING"
    keyframe = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="available",
        object_key=f"fixture/{media_run.id}.png",
        content_hash=media_run.id.hex * 2,
        mime_type="image/png",
        byte_size=128,
        produced_by_run_id=media_run.id,
    )
    session.add(keyframe)
    await session.flush()
    media_run.result_artifact_id = keyframe.id
    media_run.status = "completed"
    await session.commit()

    # The Worker's own execution path completes the review and stores evidence.
    await execute_media_node_run(
        session, node_run_id=review_run.id, store=reset_object_store_for_tests()
    )
    await session.commit()
    await session.refresh(review_run)
    assert review_run.status == "completed"
    evidence = await session.get(Artifact, review_run.result_artifact_id)
    assert evidence is not None, "a review run must persist an evidence artifact"
    # The binding the gate resolves the review by. Without it the review exists
    # but the read model cannot tell which media it judged.
    await session.refresh(review_run)
    assert review_run.input_snapshot["identity_evidence_policy"]
    assert "identity_evidence_policy" in review_run.input_snapshot

    from app.delivery.models import HumanReviewDecision
    from app.production.review_gate import record_human_decision

    decision = await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=keyframe.id,
        review_node_run_id=review_run.id,
        review_kind="identity",
        decision="approved",
        reason="审片：关键帧可用。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="gate:keyframe:decision",
    )
    await session.commit()
    assert isinstance(decision, HumanReviewDecision)

    # The same call the product endpoint makes is now admitted.
    updated = await set_formal_keyframe(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=keyframe.id,
        expected_shot_version=shot.version,
    )
    await session.commit()
    assert updated.formal_keyframe_artifact_id == keyframe.id


@pytest.mark.asyncio
async def test_project_creative_snapshot_is_inherited_and_shot_override_wins(
    session: AsyncSession,
) -> None:
    from app.access.models import ProjectCreativeProfile
    from app.director.creative_capabilities.creative_compiler import CreativeCapabilityCompiler
    from app.director.creative_capabilities.freeze import serialize_compiled_creative_intent
    from app.director.creative_capabilities.packs_library import STYLE_PACKS
    from sqlalchemy import func

    project, binding, user = await _seed(session)
    shot, _ = await _seed_video_shot(session, project=project, user=user)
    style = STYLE_PACKS[0]
    frozen = serialize_compiled_creative_intent(CreativeCapabilityCompiler().compile(style=style))
    profile = ProjectCreativeProfile(
        project_id=project.id,
        start_type="FREE",
        selected_style_ids=[style.style_key],
        strategy_snapshot={"creative_capabilities": frozen},
        version=1,
    )
    session.add(profile)
    shot.video_prompt = "A traveller arrives at the station"
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
        ),
    )
    assert style.lighting in plan.prompt
    assert plan.semantic_intent["creative_snapshot_hashes"]["project"] == frozen["compiled_hash"]
    assert not any(item.key == f"style:{style.style_key}" for item in plan.pending_suggestions)
    scene = await session.get(Scene, shot.scene_id)
    assert scene is not None
    scene.design_state = {
        "creative_capabilities": serialize_compiled_creative_intent(
            CreativeCapabilityCompiler().compile(user_intent={"lighting": "Soft morning light"})
        )
    }
    await session.flush()
    scene_plan = await service.build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
        ),
    )
    assert (
        scene_plan.semantic_intent["effective_creative_intent"]["lighting"] == "Soft morning light"
    )
    assert "Soft morning light" in scene_plan.prompt
    assert style.lighting not in scene_plan.prompt
    history = {"video_model_id": "old-provider/old-video"}
    shot.director_state = {
        "model_overrides": history,
        "creative_capabilities": serialize_compiled_creative_intent(
            CreativeCapabilityCompiler().compile(
                user_intent={"lighting": "Only candlelight", "model_overrides": history}
            )
        )
    }
    await session.flush()
    changed = await service.build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
        ),
    )
    assert changed.semantic_intent["effective_creative_intent"]["lighting"] == "Only candlelight"
    assert "model_overrides" not in changed.semantic_intent["director_state"]
    assert "model_overrides" not in changed.semantic_intent["effective_creative_intent"]
    assert shot.director_state["model_overrides"] == history
    assert style.lighting not in changed.prompt
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0


def _video_manifest_with_contract() -> dict:
    manifest = unit_video_manifest()
    op = manifest["operations"]["video.generate"]
    op["input_contracts"] = {
        "image_to_video": {
            "input_slots": {
                "first_frame": {"minimum": 1, "maximum": 1, "media_types": ["image/*"]},
            },
            "common_options": {
                "motion_bucket_id": {"type": "integer", "minimum": 1, "maximum": 255},
                "duration_seconds": {"type": "number", "enum": [4.0, 5.0], "default": 5},
                "aspect_ratio": {"type": "string", "enum": ["9:16", "16:9"]},
                "resolution": {"type": "string", "enum": ["720p", "1080p"]},
                "prompt_override": {"type": "string"},
            },
            "native_options": {
                "fps": {"type": "integer", "enum": [12, 24, 30]},
            },
        }
    }
    return manifest


@pytest.mark.asyncio
async def test_generation_settings_flow_into_plan_and_node_run(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.video_prompt = "hero stands on the cliff"
    shot.director_state = {
        "generation_settings": {
            "schema_version": 1,
            "video": {
                "mode_id": "image_to_video",
                "request_duration_seconds": 4.0,
                "common_options": {"aspect_ratio": "9:16"},
                "native_options": {"resolution": "720p"},
                "prompt_override": "cinematic camera pan, hero on the cliff",
            },
        }
    }
    await session.flush()

    execution_input = WorkbenchExecutionInput(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
        prompt=shot.video_prompt,
        mode_id="image_to_video",
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=execution_input)

    assert plan.duration_seconds == 4.0
    assert plan.effective_options == {
        "aspect_ratio": "9:16",
        "resolution": "720p",
        "duration_seconds": 4.0,
    }
    assert plan.prompt == "cinematic camera pan, hero on the cliff"
    assert plan.prompt_override == "cinematic camera pan, hero on the cliff"
    assert plan.supports_prompt_override is True

    run = await service.create_and_dispatch(
        project=project,
        execution_input=execution_input,
    )
    assert run.input_snapshot["duration_seconds"] == 4.0
    assert run.input_snapshot["options"] == {
        "aspect_ratio": "9:16",
        "resolution": "720p",
        "duration_seconds": 4.0,
    }
    assert run.input_snapshot["prompt_override"] == "cinematic camera pan, hero on the cliff"


@pytest.mark.asyncio
async def test_generation_duration_does_not_use_timeline_duration(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.duration_seconds = 3
    shot.director_state = {"generation_settings": {"video": {"request_duration_seconds": 4}}}
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    execution_input = _input(
        shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
    )
    plan = await service.build_plan(project=project, execution_input=execution_input)
    assert plan.duration_seconds == 4.0
    assert plan.effective_options["duration_seconds"] == 4.0
    run = await service.create_and_dispatch(project=project, execution_input=execution_input)
    assert run.input_snapshot["duration_seconds"] == 4.0


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [4.5, 6, 0, -1, "NaN", "invalid"])
async def test_invalid_generation_duration_is_rejected_before_dispatch(
    session: AsyncSession,
    requested: object,
) -> None:
    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.director_state = {
        "generation_settings": {"video": {"request_duration_seconds": requested}}
    }
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc:
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
            ),
        )
    assert exc.value.details["code"] == "MODEL_DURATION_UNSUPPORTED"


@pytest.mark.asyncio
async def test_integer_duration_manifest_accepts_whole_seconds(
    session: AsyncSession,
) -> None:
    manifest = _video_manifest_with_contract()
    duration = manifest["operations"]["video.generate"]["input_contracts"]["image_to_video"][
        "common_options"
    ]["duration_seconds"]
    duration.update({"type": "integer", "enum": [4, 5]})
    project, binding, user = await _seed(session, manifest_override=manifest)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.director_state = {"generation_settings": {"video": {"request_duration_seconds": 4}}}
    await session.flush()
    service = WorkbenchExecutionService(session, user_id=user.id)
    execution_input = _input(
        shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
    )
    plan = await service.build_plan(project=project, execution_input=execution_input)
    assert plan.duration_seconds == 4
    assert plan.effective_options["duration_seconds"] == 4
    run = await service.create_and_dispatch(project=project, execution_input=execution_input)
    assert run.input_snapshot["duration_seconds"] == 4


@pytest.mark.asyncio
async def test_implicit_duration_default_must_match_model_contract(
    session: AsyncSession,
) -> None:
    manifest = _video_manifest_with_contract()
    duration = manifest["operations"]["video.generate"]["input_contracts"]["image_to_video"][
        "common_options"
    ]["duration_seconds"]
    duration.update({"type": "integer", "enum": [4, 6]})
    project, binding, user = await _seed(session, manifest_override=manifest)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc:
        await service.build_plan(
            project=project,
            execution_input=_input(
                shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
            ),
        )
    assert exc.value.details["code"] == "MODEL_DURATION_UNSUPPORTED"


@pytest.mark.asyncio
async def test_undeclared_options_rejected_by_preflight(
    session: AsyncSession,
) -> None:
    # default unit_video_manifest does not declare custom options
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.video_prompt = "hero stands on the cliff"
    shot.director_state = {
        "generation_settings": {
            "schema_version": 1,
            "video": {
                "common_options": {"undeclared_custom_option": 123},
            },
        }
    }
    await session.flush()

    execution_input = WorkbenchExecutionInput(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
        prompt=shot.video_prompt,
        mode_id="image_to_video",
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc_info:
        await service.build_plan(project=project, execution_input=execution_input)
    assert exc_info.value.details.get("code") == "MODEL_OPTION_UNDECLARED"
    assert exc_info.value.details.get("option") == "undeclared_custom_option"


@pytest.mark.asyncio
async def test_prompt_override_rejected_when_slot_not_declared(
    session: AsyncSession,
) -> None:
    # default unit_video_manifest has no prompt_override slot
    project, binding, user = await _seed(session)
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.video_prompt = "hero stands on the cliff"
    shot.director_state = {
        "generation_settings": {
            "schema_version": 1,
            "video": {
                "prompt_override": "override prompt without declaration",
            },
        }
    }
    await session.flush()

    execution_input = WorkbenchExecutionInput(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
        prompt=shot.video_prompt,
        mode_id="image_to_video",
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc_info:
        await service.build_plan(project=project, execution_input=execution_input)
    assert exc_info.value.details.get("code") == "PROMPT_OVERRIDE_SLOT_UNDECLARED"


@pytest.mark.asyncio
async def test_conflicting_common_and_native_options_rejected(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.video_prompt = "hero stands on the cliff"
    shot.director_state = {
        "generation_settings": {
            "schema_version": 1,
            "video": {
                "common_options": {"motion_bucket_id": 100},
                "native_options": {"motion_bucket_id": 200},
            },
        }
    }
    await session.flush()

    execution_input = WorkbenchExecutionInput(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
        prompt=shot.video_prompt,
        mode_id="image_to_video",
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc_info:
        await service.build_plan(project=project, execution_input=execution_input)
    assert exc_info.value.details.get("code") == "MODEL_OPTION_CONFLICT"


@pytest.mark.asyncio
async def test_prompt_override_contract_constraints(
    session: AsyncSession,
) -> None:
    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    shot.video_prompt = "hero stands on the cliff"
    shot.director_state = {
        "generation_settings": {
            "schema_version": 1,
            "video": {
                "prompt_override": "   ",
            },
        }
    }
    await session.flush()

    execution_input = WorkbenchExecutionInput(
        project_id=project.id,
        shot_id=shot.id,
        stage="video",
        prompt=shot.video_prompt,
        mode_id="image_to_video",
        requested_binding_id=binding.id,
        expected_shot_version=shot.version,
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    with pytest.raises(WorkbenchExecutionError) as exc_info:
        await service.build_plan(project=project, execution_input=execution_input)
    assert exc_info.value.details.get("code") == "PROMPT_CONTRACT_UNSUPPORTED"

    shot.director_state["generation_settings"]["video"]["prompt_override"] = "x" * 4005
    await session.flush()
    with pytest.raises(WorkbenchExecutionError) as exc_info2:
        await service.build_plan(project=project, execution_input=execution_input)
    assert exc_info2.value.details.get("code") == "PROMPT_CONTRACT_UNSUPPORTED"


@pytest.mark.asyncio
async def test_compiler_contract_preview_is_side_effect_free_for_text_video(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.providers.compile_preview import CompilePreview

    project, binding, user = await _seed(session, manifest_override=_video_manifest_with_contract())
    shot, _artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(
        project=project,
        execution_input=_input(
            shot_id=shot.id, requested_binding_id=binding.id, prompt=shot.video_prompt
        ),
    )
    # I2V now invokes the real Compiler with normalized reference slots.
    # A blocked model contract is distinct from a paid Provider call, and
    # immutable Formal first-frame identity must be present in the proof.
    assert plan.planned_references
    assert plan.planned_references[0].fingerprint == "b" * 64
    media_preview = await service.preview_compiler_contract(project=project, plan=plan)
    assert media_preview is not None
    assert media_preview.transport_verified is False
    assert media_preview.account_verified is False
    assert media_preview.readiness in {"contract_validated", "blocked"}
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0

    # A pure no-reference semantic plan uses the actual compiler preview
    # function, never the paid provider runtime.
    text_plan = plan.model_copy(
        update={
            "mode_id": "text_to_video",
            "ui_mode_id": "text_to_video",
            "input_contract_id": None,
            "planned_references": [],
            "capability_gaps": [],
        }
    )
    seen: list[VideoGenerationIntentV1] = []

    async def fake_contract_preview(**kwargs: object) -> CompilePreview:
        intent = kwargs["intent"]
        assert isinstance(intent, VideoGenerationIntentV1)
        assert kwargs["references"] == []
        seen.append(intent)
        return CompilePreview(
            readiness="contract_validated",
            prompt_hash="a" * 64,
            semantic_hash="b" * 64,
            manifest_hash="c" * 64,
            reference_ids=[],
            effective_options={"duration_seconds": 5},
        )

    monkeypatch.setattr("app.production.workbench_execution.preview_compile", fake_contract_preview)
    preview = await service.preview_compiler_contract(project=project, plan=text_plan)
    assert preview is not None
    assert preview.readiness == "contract_validated"
    assert len(seen) == 1
    assert seen[0].mode_id == "text_to_video"
    assert seen[0].output.duration_seconds == int(text_plan.duration_seconds)
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0


@pytest.mark.asyncio
async def test_plan_history_filters_media_stage_before_pagination(session):
    from datetime import UTC, datetime, timedelta

    from app.execution.models import GraphNode

    project, binding, user = await _seed(session)
    shot, artifact = await _seed_video_shot(session, project=project, user=user)
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project,
        execution_input=_input(shot_id=shot.id, requested_binding_id=binding.id))
    source = await session.get(NodeRun, artifact.produced_by_run_id)
    video = await session.scalar(select(GraphNode).where(
        GraphNode.graph_version_id == source.graph_version_id, GraphNode.node_key == "video"))
    review = await session.scalar(select(GraphNode).where(
        GraphNode.graph_version_id == source.graph_version_id,
        GraphNode.node_key == "identity_review"))
    now = datetime.now(UTC)
    for index in range(26):
        session.add(NodeRun(project_id=project.id, graph_version_id=source.graph_version_id,
            graph_node_id=video.id if index == 0 else review.id, attempt_no=100 + index,
            idempotency_key=f"history-{uuid4()}", input_hash="f" * 64, status="failed",
            created_by=user.id, created_at=now + timedelta(seconds=index),
            input_snapshot={"shot_id": str(shot.id),
                            "workbench_plan": plan.model_dump(mode="json")}))
    await session.flush()
    history = await service.get_recent_plan(project_id=project.id, shot_id=shot.id,
                                            stage="video", limit=20)
    assert len(history) == 1 and history[0].plan_fingerprint == plan.plan_fingerprint
    assert await service.get_recent_plan(project_id=project.id, shot_id=shot.id,
                                          stage="image_keyframe") == []
