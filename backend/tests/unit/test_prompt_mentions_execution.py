"""Persisted @labels through Workbench plans and the actual Worker HTTP compiler."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from io import BytesIO

import httpx
import pytest
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.config import Settings
from app.contracts.production_commands import ExecutionBody
from app.contracts.shot_reference import ShotReferenceIntent
from app.director.story_media_sources import recheck_workbench_story_media_sources
from app.execution.media_submission import prepare_media_submission
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.application.commands import ProductionCommands
from app.production.models import ShotReferenceBinding
from app.production.workbench_execution import WorkbenchExecutionError, WorkbenchExecutionService
from app.providers.agnes import AgnesImageCompiler, AgnesRuntime
from app.providers.availability_models import (
    ProviderAvailabilityEvidence,
    ProviderModelAvailability,
)
from app.providers.catalog_loader import hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.models import ProviderConnection, ProviderConnectionRevision
from app.providers.runtime import ProviderRuntimeResolver, ResolvedRuntime
from app.shared.errors import ValidationAppError
from PIL import Image
from sqlalchemy import func, select
from tests.unit.model_infra_fixture import unit_image_manifest
from tests.unit.test_workbench_execution import _input, _seed, _seed_image_shot


async def _setup(session, count=1, *, supported=1):
    project, video_binding, user = await _seed(session)
    shot, _, image_binding = await _seed_image_shot(
        session, project=project, user=user, connection_id=video_binding.connection_id
    )
    entry = await session.get(ModelCatalogEntry, image_binding.catalog_entry_id)
    # This tests ordered transport with a Mock Provider, not supplier admission.
    # Keep its exact synthetic identity and account evidence distinct from the
    # frozen official revisions whose new Create qualification remains blocked.
    manifest = unit_image_manifest()
    entry.model_id = manifest["model_id"]
    entry.model_revision = manifest["model_revision"]
    image_binding.model_id = manifest["model_id"]
    image_binding.remote_resource_id = manifest["model_id"]
    image_binding.invoke_model_value = manifest["model_id"]
    if supported > 1:
        # An isolated Mock Provider contract declares multi-image input explicitly.
        # Current shipped single-image manifests stay unchanged and reject extras.
        manifest["operations"] = {
            "image.generate": {
                "operation": "image.generate",
                "capabilities": ["image.i2i"],
                "input_contracts": {
                    "multiple": {
                        "input_slots": {
                            "reference_image": {
                                "minimum": 1,
                                "maximum": supported,
                                "media_types": ["image/*"],
                            }
                        },
                        "minimum_total_references": 1,
                        "common_options": {
                            "size": {"type": "string", "default": "1K", "enum": ["1K"]},
                            "aspect_ratio": {"type": "string", "default": "9:16", "enum": ["9:16"]},
                        },
                        "native_options": {
                            "response_format": {"type": "string", "default": "url", "enum": ["url"]}
                        },
                    }
                },
            }
        }
    entry.capability_manifest_json = manifest
    entry.contract_manifest_hash = hash_manifest(manifest)
    image_binding.capability_manifest_hash = entry.contract_manifest_hash
    connection = await session.get(ProviderConnection, image_binding.connection_id)
    revision = await session.scalar(
        select(ProviderConnectionRevision).where(
            ProviderConnectionRevision.connection_id == connection.id
        )
    )
    evidence = ProviderAvailabilityEvidence(
        workspace_id=project.workspace_id,
        connection_id=connection.id,
        connection_revision_id=revision.id,
        credential_revision_id=revision.credential_revision_id,
        remote_model_id=image_binding.model_id,
        verifier_kind="model_list",
        status="visible",
        listed_model_ids_json=[image_binding.model_id],
    )
    session.add(evidence)
    await session.flush()
    session.add(
        ProviderModelAvailability(
            workspace_id=project.workspace_id,
            connection_id=connection.id,
            connection_revision_id=revision.id,
            credential_revision_id=revision.credential_revision_id,
            remote_model_id=image_binding.model_id,
            effective_status="visible",
            positive_evidence_id=evidence.id,
            latest_evidence_id=evidence.id,
        )
    )
    blobs = {}
    intents = []
    bindings = []
    assets = []
    for index in range(count):
        buffer = BytesIO()
        Image.new("RGB", (1, 1), (index + 1, 20, 30)).save(buffer, "PNG")
        content = buffer.getvalue()
        asset = Asset(
            project_id=project.id,
            kind="character",
            name=f"角色{index + 1}",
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
            name=asset.name,
            status="formal",
            metadata_json={},
            created_by=user.id,
        )
        session.add(version)
        await session.flush()
        asset.current_version_id = version.id
        artifact = Artifact(
            project_id=project.id,
            artifact_type="image",
            storage_state="available",
            object_key=f"mention/{index}",
            content_hash=hashlib.sha256(content).hexdigest(),
            mime_type="image/png",
            byte_size=len(content),
            width=1,
            height=1,
        )
        session.add(artifact)
        await session.flush()
        session.add(
            AssetVersionReference(
                project_id=project.id,
                asset_version_id=version.id,
                artifact_id=artifact.id,
                reference_role="front_face",
                sort_order=0,
                label="正面",
                metadata_json={},
            )
        )
        binding = ShotReferenceBinding(
            project_id=project.id,
            shot_id=shot.id,
            stage="image",
            asset_id=asset.id,
            purpose="identity",
            label=f"@角色{index + 1}",
            sort_order=index,
            resolution_mode="current_formal",
            metadata_json={},
            created_by=user.id,
        )
        session.add(binding)
        await session.flush()
        blobs[artifact.object_key] = content
        intents.append(
            ShotReferenceIntent(
                binding_id=binding.id,
                asset_version_id=version.id,
                artifact_id=artifact.id,
                purpose="identity",
            )
        )
        bindings.append(binding)
        assets.append(asset)
    shot.image_prompt = " 与 ".join(binding.label for binding in bindings) + " 在窗边交谈"
    await session.flush()
    command = _input(
        shot_id=shot.id,
        stage="image_keyframe",
        prompt=shot.image_prompt,
        requested_binding_id=image_binding.id,
        expected_shot_version=shot.version,
        mode_id="text_to_image",
        references=list(reversed(intents)),
    )
    return project, user, shot, image_binding, entry, command, bindings, assets, blobs


async def test_multi_subject_dispatch_stops_before_provider_http(session, monkeypatch):
    project, user, shot, binding, entry, command, _bindings, _assets, _blobs = await _setup(
        session, count=0
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=command)
    proof = await service.preview_compiler_contract(project=project, plan=plan)
    assert proof is not None and proof.wire_fingerprint is not None
    run = await service.create_and_dispatch(
        project=project, execution_input=command, prepared_plan=plan,
        confirmed_compiler_wire_fingerprint=proof.wire_fingerprint,
    )
    # Preserve the existing submission boundary: it reads the shot's participation
    # facts while model identity and execution parameters remain frozen in the plan.
    shot.director_state = {"workflow_participations": [
        {"screen_role": "primary"}, {"screen_role": "secondary"},
    ]}
    await session.flush()
    captured = []

    def receive(request):
        captured.append(request)
        raise AssertionError("Unsupported multi-subject requests must never reach HTTP")

    runtime = AgnesRuntime(
        settings=Settings(agnes_enabled=True, agnes_api_key="isolated-mock-key"),
        transport=httpx.MockTransport(receive),
    )
    connection = await session.get(ProviderConnection, binding.connection_id)
    resolved = ResolvedRuntime(
        runtime=runtime, image_compiler=AgnesImageCompiler(), video_compiler=None,
        connection=connection, binding=binding, catalog_entry=entry,
        model_id=binding.model_id, invoke_model_value=binding.invoke_model_value,
        manifest_hash=entry.contract_manifest_hash,
    )

    async def resolve(_self, **kwargs):
        return resolved

    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_resolution", resolve)
    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_identity", resolve)

    class NoReferences:
        async def get_bytes(self, *, object_key):
            raise AssertionError("No references should be loaded before the rejection")

    with pytest.raises(ValidationAppError) as caught:
        prepared = await prepare_media_submission(
            session, project=project, run=run, node_type="keyframe",
            snap=dict(run.input_snapshot), obj_store=NoReferences(), prompt=plan.prompt,
            canonical_image_bytes=None, has_canonical_binding=False, canonical_artifact=None,
            frozen_identity=None, workbench_plan=plan, op=None, now=datetime.now(UTC),
            check_workbench_story_sources=recheck_workbench_story_media_sources,
        )
        await prepared.runtime.submit_image(prepared.compiled)
    assert caught.value.details["code"] == "MULTI_SUBJECT_UNSUPPORTED"
    assert captured == []
    await session.refresh(run)
    assert run.status == "failed"
    assert run.error_code == "MULTI_SUBJECT_UNSUPPORTED"


@pytest.mark.parametrize("count", [1, 2])
async def test_mentions_reach_the_actual_http_body_in_saved_order(session, monkeypatch, count):
    project, user, shot, binding, entry, command, bindings, assets, blobs = await _setup(
        session, count, supported=count
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=command)
    assert plan.prompt == " 与 ".join(f"参考图片{i + 1}" for i in range(count)) + " 在窗边交谈"
    assert [ref.binding_id for ref in plan.planned_references] == [row.id for row in bindings]
    mapping = plan.semantic_intent["prompt_reference_map"]
    assert [row["asset_id"] for row in mapping] == [str(asset.id) for asset in assets]
    assert [row["ordinal"] for row in mapping] == list(range(1, count + 1))
    proof = await service.preview_compiler_contract(project=project, plan=plan)
    assert proof is not None and proof.readiness == "contract_validated"
    assert proof.wire_fingerprint is not None
    run = await service.create_and_dispatch(
        project=project,
        execution_input=command,
        prepared_plan=plan,
        confirmed_compiler_wire_fingerprint=proof.wire_fingerprint,
    )
    captured = []

    def receive(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"url": "https://output.invalid/result.png"}]})

    runtime = AgnesRuntime(
        settings=Settings(agnes_enabled=True, agnes_api_key="isolated-mock-key"),
        transport=httpx.MockTransport(receive),
    )
    connection = await session.get(ProviderConnection, binding.connection_id)
    resolved = ResolvedRuntime(
        runtime=runtime,
        image_compiler=AgnesImageCompiler(),
        video_compiler=None,
        connection=connection,
        binding=binding,
        catalog_entry=entry,
        model_id=binding.model_id,
        invoke_model_value=binding.invoke_model_value,
        manifest_hash=entry.contract_manifest_hash,
    )

    runtime_resolutions = []

    async def resolve(_self, **kwargs):
        assert kwargs["workspace_id"] == project.workspace_id
        runtime_resolutions.append(kwargs)
        return resolved

    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_resolution", resolve)
    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_identity", resolve)

    class Store:
        async def get_bytes(self, *, object_key):
            return blobs[object_key]

    # Rename mutable Assets after acceptance: the Worker still consumes the exact
    # frozen Artifact identities and prompt, never a new name/version lookup.
    for index, asset in enumerate(assets):
        asset.name = f"验收后改名{index + 1}"
        bindings[index].label = f"@验收后标签{index + 1}"
        bindings[index].version += 1
        new_version = AssetVersion(
            project_id=project.id,
            asset_id=asset.id,
            version_number=2,
            kind="character",
            name=asset.name,
            status="formal",
            metadata_json={},
            created_by=user.id,
        )
        session.add(new_version)
        await session.flush()
        asset.current_version_id = new_version.id
    await session.flush()
    prepared = await prepare_media_submission(
        session,
        project=project,
        run=run,
        node_type="keyframe",
        snap=dict(run.input_snapshot),
        obj_store=Store(),
        prompt=plan.prompt,
        canonical_image_bytes=None,
        has_canonical_binding=False,
        canonical_artifact=None,
        frozen_identity=None,
        workbench_plan=plan,
        op=None,
        now=datetime.now(UTC),
        check_workbench_story_sources=recheck_workbench_story_media_sources,
    )
    assert captured == []  # Preparation is not a Provider create.
    plan_resolutions = [call for call in runtime_resolutions if "resolution" in call]
    identity_resolutions = [call for call in runtime_resolutions if "identity" in call]
    assert len(plan_resolutions) == len(identity_resolutions) == 1
    assert plan_resolutions[0]["connection_revision_id"] == plan.connection_revision_id
    assert plan_resolutions[0]["credential_revision_id"] == plan.credential_revision_id
    frozen = identity_resolutions[0]["identity"]
    assert frozen.connection_revision_id == plan.connection_revision_id
    assert frozen.credential_revision_id == plan.credential_revision_id
    assert frozen.invoke_model_value == binding.invoke_model_value
    result = await prepared.runtime.submit_image(prepared.compiled)
    assert result.status == "succeeded"
    assert captured[0]["prompt"] == plan.prompt
    assert prepared.compiled.reference_artifact_ids == [
        ref.artifact_id for ref in plan.planned_references
    ]
    assert prepared.identity_json["connection_revision_id"] == str(plan.connection_revision_id)
    assert prepared.identity_json["credential_revision_id"] == str(plan.credential_revision_id)
    # Decode only inside the test; image bytes never enter console/evidence output.
    import base64

    delivered = captured[0]["extra_body"]["image"]
    assert len(delivered) == count
    assert [
        hashlib.sha256(base64.b64decode(value.split(",", 1)[1])).hexdigest() for value in delivered
    ] == [ref.fingerprint for ref in plan.planned_references]


async def test_workbench_prepares_two_reference_urls_on_the_frozen_allowlisted_destination(
    session, monkeypatch,
):
    from app.access.models import Workspace
    from app.access.project_data_policy import ProjectDataPolicy
    from app.assets.source_use import SourceUseService
    from app.providers import reference_delivery
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.models import ArtifactReferenceToken
    from app.shared.production_source_evidence import PRODUCTION_SOURCE_GRANTS

    project, user, _shot, binding, entry, command, _, _, blobs = await _setup(
        session, 2, supported=2,
    )
    workspace = await session.get(Workspace, project.workspace_id)
    connection = await session.get(ProviderConnection, binding.connection_id)
    uses = SourceUseService(session, project=project, actor=user)
    declared = {}
    for index, ref in enumerate(command.references):
        revision = await uses.declare(
            artifact_id=ref.artifact_id,
            allowed_uses=["creation", "external_processing"],
            statement="Synthetic Workbench reference", request_key=f"reference-{index}",
        )
        declared[str(ref.artifact_id)] = {str(revision.subject_id): str(revision.id)}
    destination = await DestinationService(session, actor=user, workspace=workspace).declare(
        binding_ref=str(binding.id), expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(binding, connection),
        processing_location="external", purposes=["image_generation", "reference_delivery"],
    )
    await ProjectDataPolicy(session, actor=user, project=project).put(
        expected_revision=0, mode="allowlisted",
        allowed_destination_revision_ids=[str(destination.id)],
        allowed_purposes=["image_generation", "reference_delivery"],
    )
    monkeypatch.setattr(reference_delivery, "get_settings", lambda: Settings(
        app_env="test", reference_public_base_url="https://references.example",
    ))
    monkeypatch.setattr(
        AgnesImageCompiler, "reference_transport_for", lambda self, model: "public_url",
    )
    service = WorkbenchExecutionService(session, user_id=user.id)
    plan = await service.build_plan(project=project, execution_input=command)
    proof = await service.preview_compiler_contract(project=project, plan=plan)
    assert proof is not None and proof.wire_fingerprint is not None
    run = await service.create_and_dispatch(
        project=project, execution_input=command, prepared_plan=plan,
        confirmed_compiler_wire_fingerprint=proof.wire_fingerprint,
    )

    captured = []

    class SyntheticUrlCompiler(AgnesImageCompiler):
        async def compile(self, intent, model, references, **kwargs):
            captured.extend(references)
            return await super().compile(intent, model, references, **kwargs)

    resolved = ResolvedRuntime(
        runtime=object(), image_compiler=SyntheticUrlCompiler(), video_compiler=None,
        connection=connection, binding=binding, catalog_entry=entry,
        model_id=binding.model_id, invoke_model_value=binding.invoke_model_value,
        manifest_hash=entry.contract_manifest_hash,
    )

    async def resolve(_self, **kwargs):
        return resolved

    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_resolution", resolve)
    monkeypatch.setattr(ProviderRuntimeResolver, "resolve_runtime_for_identity", resolve)

    class Store:
        async def get_bytes(self, *, object_key):
            return blobs[object_key]

    prepared = await prepare_media_submission(
        session, project=project, run=run, node_type="keyframe",
        snap=dict(run.input_snapshot), obj_store=Store(), prompt=plan.prompt,
        canonical_image_bytes=None, has_canonical_binding=False, canonical_artifact=None,
        frozen_identity=None, workbench_plan=plan, op=None, now=datetime.now(UTC),
        check_workbench_story_sources=recheck_workbench_story_media_sources,
    )
    assert len(captured) == 2
    assert prepared.operation.node_run_id == run.id
    evidence = run.input_snapshot[PRODUCTION_SOURCE_GRANTS]
    assert evidence == prepared.operation.request_summary[PRODUCTION_SOURCE_GRANTS]
    assert evidence == [
        {
            "artifact_id": str(ref.artifact_id), "content_hash": ref.fingerprint,
            "role": ref.role, "input_role": f"reference:{index}",
            "source_revisions": declared[str(ref.artifact_id)],
        }
        for index, ref in enumerate(captured)
    ]
    for actual, expected in zip(captured, plan.planned_references, strict=True):
        assert actual.artifact_id == expected.artifact_id and actual.content_bytes is None
        assert actual.content_url is not None
        token = actual.content_url.rsplit("/", 1)[1]
        returned = await reference_delivery.resolve_public_reference(session, token=token)
        assert returned.artifact_id == actual.artifact_id
    persisted = list(await session.scalars(select(ArtifactReferenceToken)))
    assert len(persisted) == 2
    assert {item.egress_admission["destination_revision_id"] for item in persisted} == {
        str(destination.id),
    }


async def test_unbound_mentions_fail_before_any_graph_run_or_provider_operation(session):
    project, user, shot, _, _, command, _, _, _ = await _setup(session)
    shot.image_prompt = "@未绑定角色走进房间"
    command = command.model_copy(update={"prompt": shot.image_prompt})
    with pytest.raises(WorkbenchExecutionError) as failure:
        await WorkbenchExecutionService(session, user_id=user.id).build_plan(
            project=project, execution_input=command
        )
    assert failure.value.details["code"] == "REFERENCE_MENTION_UNRESOLVED"
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0
    assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0


async def test_single_image_manifest_rejects_multi_reference_requests(session):
    project, user, _, _, _, command, _, _, _ = await _setup(session, 2)
    with pytest.raises(WorkbenchExecutionError) as failure:
        await WorkbenchExecutionService(session, user_id=user.id).build_plan(
            project=project, execution_input=command
        )
    assert failure.value.details["code"] == "MODEL_INPUT_COMBINATION_UNSUPPORTED"
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0


async def test_changed_order_changes_prompt_ordinals_and_invalidates_the_old_plan(session):
    project, user, shot, _, _, command, bindings, _, _ = await _setup(session, 2, supported=2)
    service = WorkbenchExecutionService(session, user_id=user.id)
    before = await service.build_plan(project=project, execution_input=command)
    bindings[0].sort_order = 3
    bindings[0].version += 1
    await session.flush()
    after = await service.build_plan(project=project, execution_input=command)
    assert after.prompt.startswith("参考图片2 与 参考图片1")
    assert after.plan_fingerprint != before.plan_fingerprint
    with pytest.raises(ValidationAppError) as failure:
        await ProductionCommands(session).submit_user_execution(
            actor=user,
            project_id=project.id,
            shot_id=shot.id,
            command_key="changed-order",
            body=ExecutionBody(
                stage=command.stage,
                prompt=command.prompt,
                mode_id=command.mode_id,
                requested_binding_id=command.requested_binding_id,
                references=command.references,
                expected_shot_version=shot.version,
                plan_fingerprint=before.plan_fingerprint,
                semantic_intent=command.semantic_intent,
            ),
        )
    assert failure.value.details["code"] == "PLAN_FINGERPRINT_MISMATCH"
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0
