"""Use the actual Director plan, approval and Worker compiler for adopted images."""

import json
from base64 import b64encode
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.egress_models import ProviderDestinationRevision
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.source_use import SourceUseService
from app.config import clear_settings_cache
from app.director.agent_sources import AgentSourceBasis
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import STORY_FLOW_KEY, CompleteFilmPlanInput, film_media_key
from app.director.film_materials import FilmMaterialsInput, read_film_materials
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.execution.media_submission import prepare_media_submission
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.production.workbench_execution import WorkbenchExecutionPlan
from app.providers import catalog_publication, create_admission, eligibility
from app.providers.availability_projection import (
    ModelAvailabilityObservation,
    record_model_availability,
)
from app.providers.catalog_loader import CATALOG_MODELS, hash_manifest
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.providers.openai_compatible_media import OpenAICompatibleVideoCompiler
from app.providers.runtime import CompiledVideoRequest
from app.providers.workspace_credentials import configured_byok_keyring
from app.security.credentials import store_credential
from app.shared.errors import ValidationAppError
from app.storage.minio_store import InMemoryObjectStore
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_node_run_dispatch
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.fixtures.project_media import select_project_media


@pytest.fixture(autouse=True)
def offline_byok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BYOK_KEYRING", "")
    monkeypatch.setenv("BYOK_FERNET_KEY", Fernet.generate_key().decode("ascii"))
    clear_settings_cache()


async def _h3(
    session: AsyncSession, *, project: Project, actor: User,
) -> tuple[ProviderModelBinding, ProviderConnectionRevision, ProviderDestinationRevision]:
    manifest = next(
        item for item in CATALOG_MODELS
        if item["model_id"] == "@contract/sglang-h3-ref2va-v1" and item["lifecycle"] == "active"
    )
    model_id = "/models/offline-h3"
    entry = ModelCatalogEntry(
        provider_type=manifest["provider_type"], protocol_profile=manifest["protocol_profile"],
        model_id=manifest["model_id"], model_revision=manifest["model_revision"],
        display_name=manifest["display_name"], media_kind="video", lifecycle="active",
        catalog_source=manifest["catalog_source"], capability_manifest_json=manifest,
        option_schema_json={}, documented_at=date.fromisoformat(manifest["documented_at"]),
        contract_manifest_hash=hash_manifest(manifest),
    )
    credential = await store_credential(
        session, workspace_id=project.workspace_id, provider=entry.provider_type,
        plaintext="offline-synthetic-token", keyring=configured_byok_keyring(),
    )
    connection = ProviderConnection(
        workspace_id=project.workspace_id, provider_type=entry.provider_type,
        protocol_profile=entry.protocol_profile, display_name=entry.display_name,
        base_url="http://127.0.0.1:18939", credential_id=credential.id,
        enabled=True, verification_status="verified",
        created_by=actor.id, updated_by=actor.id,
    )
    session.add_all([entry, connection])
    await session.flush()
    revision = ProviderConnectionRevision(
        connection_id=connection.id, revision_no=1, provider_type=entry.provider_type,
        protocol_profile=entry.protocol_profile, base_url=connection.base_url,
        credential_revision_id=credential.id,
    )
    binding = ProviderModelBinding(
        workspace_id=project.workspace_id, connection_id=connection.id,
        media_type="video", model_id=model_id, purpose="video", enabled=True,
        documented=True, contract_tested=True, account_verified=True, quality_gated=True,
        catalog_entry_id=entry.id, capability_manifest_hash=entry.contract_manifest_hash,
        remote_resource_kind="model", remote_resource_id=model_id, invoke_model_value=model_id,
        created_by=actor.id, updated_by=actor.id,
    )
    session.add_all([revision, binding])
    await session.flush()
    # Pass only a simulated catalog result through the real exact-identity projection.
    visible = await record_model_availability(
        session,
        ModelAvailabilityObservation(
            workspace_id=project.workspace_id,
            connection_id=connection.id,
            connection_revision_id=revision.id,
            credential_revision_id=credential.id,
            verifier_kind="unit_model_list",
            remote_model_id=model_id,
            status="visible",
            listed_model_ids=(model_id,),
        ),
    )
    assert visible is not None
    workspace = await session.get(Workspace, project.workspace_id)
    assert workspace is not None
    destination = await DestinationService(session, actor=actor, workspace=workspace).declare(
        binding_ref=str(binding.id), expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(binding, connection),
        processing_location="local", purposes=["video_generation"],
    )
    await select_access_scope(
        session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    await select_project_media(session, project.id, binding)
    return binding, revision, destination


@pytest.fixture
def offline_approved_h3_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate review of just this exact contract, only for offline Worker verification."""
    original = catalog_publication.catalog_new_create_blocker

    def simulated_review(provider_type, protocol_profile, model_id, model_revision, digest, **kw):
        blocker = original(provider_type, protocol_profile, model_id, model_revision, digest, **kw)
        if (provider_type, protocol_profile, model_id, model_revision) == (
            "openai_compatible_media", "openai_media_v1", "@contract/sglang-h3-ref2va-v1", "v3",
        ):
            assert blocker == "DYNAMIC_MODEL_CAPABILITY_UNVERIFIED"
            return None
        return blocker

    for module in (catalog_publication, create_admission, eligibility):
        monkeypatch.setattr(module, "catalog_new_create_blocker", simulated_review)


async def _image(
    session: AsyncSession, *, project: Project, actor: User, kind: str, name: str, order: int,
) -> tuple[Asset, Artifact, dict[str, object]]:
    artifact = Artifact(
        project_id=project.id, artifact_type="image", storage_state="available",
        object_key=f"images/offline-{uuid4()}.png",
        content_hash=sha256(name.encode()).hexdigest(),
        mime_type="image/png", byte_size=len(name.encode()),
    )
    asset = Asset(project_id=project.id, kind=kind, name=name, status="active")
    session.add_all([asset, artifact])
    await session.flush()
    version = AssetVersion(
        project_id=project.id, asset_id=asset.id, version_number=order + 1,
        kind=kind, name=name, status="formal", created_by=actor.id,
    )
    session.add(version)
    await session.flush()
    asset.current_version_id = version.id
    member = AssetVersionReference(
        project_id=project.id, asset_version_id=version.id, artifact_id=artifact.id,
        reference_role="keyframe", label=name, sort_order=order,
    )
    session.add(member)
    await session.flush()
    await SourceUseService(session, project=project, actor=actor).declare(
        artifact_id=artifact.id, allowed_uses=["creation", "external_processing", "export"],
        statement="Synthetic test image.", request_key=f"offline-source-{uuid4()}",
    )
    return asset, artifact, {
        "kind": "asset_version", "asset_id": asset.id, "asset_version_id": version.id,
        "asset_version_reference_id": member.id,
        "purpose": "identity" if kind == "character" else "generic_reference",
    }


def _film(
    binding: ProviderModelBinding, references: list[dict[str, object]],
) -> CompleteFilmPlanInput:
    prompt = "小林走向水边。"
    return CompleteFilmPlanInput.model_validate({
        "title": "水边",
        "episodes": [{
            "episode_number": 1, "title": "水边",
            "story_markdown": (
                f"# 第1集：水边\n## 场景1：河岸\n### 镜头1：远景\n画面：{prompt}\n时长：5"
            ),
            "clips": [{"source": {"kind": "generated_media", "generation_key": "motion"},
                       "duration_seconds": 5}],
            "generations": [{
                "key": "motion", "draft_shot": {"scene_number": 1, "shot_number": 1},
                "execution": {"stage": "video", "mode_id": "omni_reference",
                              "prompt": prompt, "requested_binding_id": binding.id,
                              "output": {"aspect_ratio": "9:16", "duration_seconds": 5}},
                "image_references": references,
                "selection_rule": "approved_plan_technical_selection_v1",
            }],
        }],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "transport", "asset_permission", "asset_version"])
async def test_adopted_images_are_disclosed_and_confirmed_into_exact_worker_wire(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    offline_approved_h3_contract: None, change: str | None,
) -> None:
    project, actor, thread = await seed_master_run_project(session, work_type="single_comic")
    turn = await seed_master_run_turn(session, project, actor, thread)
    binding, revision, destination = await _h3(session, project=project, actor=actor)
    person, person_image, person_ref = await _image(
        session, project=project, actor=actor, kind="character", name="Xiaolin", order=0,
    )
    scene, scene_image, scene_ref = await _image(
        session, project=project, actor=actor, kind="scene", name="Riverside", order=1,
    )
    scope = MasterRunService(
        session, actor=actor, project=project, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    )
    run = await scope.create_for_origin_turn(turn_id=turn.id, goal="制作短片")
    materials = await read_film_materials(
        session, project=project, actor_id=actor.id, scope="offline-film-preview",
        request=FilmMaterialsInput(), fits=lambda _: True,
    )
    pointers = {str(item["name"]): item["source"] for item in materials.items}
    for asset, info in ((person, person_ref), (scene, scene_ref)):
        assert pointers[asset.name] == {
            k: str(v) for k, v in info.items() if k != "purpose"
        }
    references = [
        {**pointers[asset.name], "purpose": info["purpose"]}
        for asset, info in ((scene, scene_ref), (person, person_ref))
    ]
    plan, proposal_id = await scope.propose_complete_film(
        turn, film=_film(binding, references), source_basis=AgentSourceBasis(),
    )
    preview = await scope.complete_film_preview(plan)
    facts = preview.episodes[0].generation_facts["motion"]
    assert facts.connection_revision_id == revision.id
    assert facts.credential_revision_id == revision.credential_revision_id
    assert facts.egress.destination_revision_id == destination.id
    assert facts.egress.payload_summary.reference_count == 2
    assert facts.pinned_image_references is not None
    assert [(pin.source.asset_id, pin.asset_version_number, pin.source.purpose)
            for pin in facts.pinned_image_references] == [
        (person.id, 1, "identity"), (scene.id, 2, "generic_reference"),
    ]
    assert [pin.source.asset_version_reference_id for pin in facts.pinned_image_references] == [
        person_ref["asset_version_reference_id"], scene_ref["asset_version_reference_id"],
    ]
    assert not await session.scalar(select(func.count(NodeRun.id)))
    result = await ProposalService(
        session, actor=actor, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    ).partial_apply(
        project=project, proposal_id=proposal_id,
        apply_input=PartialApplyInput(decisions=[ProposalDecision(
            item_id=plan.decision_ref, decision="accepted",
        )]),
    )
    assert not result.failed
    flows = scope._flows()
    instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}
    for instance in (instances[STORY_FLOW_KEY], instances[STORY_FLOW_KEY],
                     instances[film_media_key(1, "motion")]):
        await _advance_complete_film(
            session, actor=actor, project=project, service=flows, instance=instance,
            execute_step=execute_complete_film_step, film_production=FilmProduction(session),
        )
    receipt = (await flows.complete_film_receipts(
        instances[film_media_key(1, "motion")].id,
    ))["generate_media"]
    node = await session.get(NodeRun, UUID(str(receipt["node_run_id"])))
    assert node is not None and node.project_id == project.id and node.status == "queued"
    assert not await session.scalar(select(func.count(ProviderOperation.id)))
    snap = node.input_snapshot
    workbench = WorkbenchExecutionPlan.model_validate(snap["workbench_plan"])
    assert [image.artifact_id for image in workbench.planned_references] == [
        person_image.id, scene_image.id,
    ]
    assert snap["confirmed_compiler_wire_fingerprint"] == facts.wire_fingerprint

    async def unexpected_reference_grant(*args, **kwargs):
        pytest.fail("a private reference may not create a public delivery token")

    monkeypatch.setattr(
        "app.providers.reference_delivery.issue_artifact_reference",
        unexpected_reference_grant,
    )
    store = InMemoryObjectStore()
    for asset, image in ((person, person_image), (scene, scene_image)):
        await store.put_bytes(
            object_key=image.object_key, data=asset.name.encode(), mime_type=image.mime_type,
        )
    proof = await require_node_run_dispatch(session, node)
    assert proof is not None
    await proof.recheck()
    checked = 0
    sent: list[dict[str, object]] = []

    async def capture(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/videos"
        sent.append(json.loads(await request.aread()))
        return httpx.Response(200, json={"id": "offline-film-job", "status": "queued"})

    monkeypatch.setattr(
        "app.providers.egress.guarded_provider_transport", lambda **_: httpx.MockTransport(capture),
    )

    async def verify_once(active_session, candidate):
        nonlocal checked
        checked += 1
        return await require_node_run_dispatch(active_session, candidate)

    async def prepare():
        # Prepare and mark through the real Worker without submitting to any Provider.
        return await prepare_media_submission(
            session, project=project, run=node, node_type="video", snap=snap, obj_store=store,
            prompt=facts.effective_prompt, canonical_image_bytes=None,
            has_canonical_binding=False, canonical_artifact=None, frozen_identity=None,
            workbench_plan=workbench, op=None, now=datetime.now(UTC),
            before_planned_dispatch=verify_once,
        )

    if change is not None:
        if change == "transport":
            monkeypatch.setattr(OpenAICompatibleVideoCompiler, "reference_transport", "public_url")
            monkeypatch.setattr(store, "get_bytes", unexpected_reference_grant)
        elif change == "asset_permission":
            scene.allow_ai = False
            scene.ai_permission_revision += 1
            await session.flush()
        else:
            previous = await session.get(AssetVersion, scene.current_version_id)
            assert previous is not None
            previous.status = "historical"
            await session.flush()
            replacement = AssetVersion(
                project_id=project.id, asset_id=scene.id,
                version_number=previous.version_number + 1, kind="scene",
                name=scene.name, status="formal", created_by=actor.id,
            )
            session.add(replacement)
            await session.flush()
            scene.current_version_id = replacement.id
            session.add(AssetVersionReference(
                project_id=project.id, asset_version_id=replacement.id,
                artifact_id=scene_image.id, reference_role="keyframe",
            ))
            await session.flush()
        with pytest.raises(ValidationAppError) as denied:
            await prepare()
        code = (
            "COMPLETE_FILM_REFERENCE_TRANSPORT_UNSUPPORTED" if change == "transport"
            else "COMPLETE_FILM_REFERENCE_UNAVAILABLE"
        )
        assert denied.value.details["code"] == code
        assert checked == 1
        assert not await session.scalar(select(func.count(ProviderOperation.id)))
        assert not sent
        return

    prepared = await prepare()
    assert checked == 1
    assert isinstance(prepared.compiled, CompiledVideoRequest)
    assert prepared.compiled.wire_request["task"] == "ref2va"
    assert prepared.compiled.wire_request["conditions"] == [
        {"type": "image", "role": "reference",
         "uri": f"data:image/png;base64,{b64encode(asset.name.encode()).decode()}"}
        for asset in (person, scene)
    ]
    assert prepared.compiled.reference_artifact_ids == [person_image.id, scene_image.id]
    assert prepared.operation.node_run_id == node.id
    submitted = await prepared.runtime.submit_video(prepared.compiled)
    assert submitted.remote_task_id == "offline-film-job"
    assert len(sent) == 1 and sent[0] == prepared.compiled.wire_request


@pytest.mark.asyncio
async def test_draft_ref2va_rejects_wrong_purpose_and_catalog_overflow(
    session: AsyncSession, offline_approved_h3_contract: None,
) -> None:
    project, actor, thread = await seed_master_run_project(session, work_type="single_comic")
    turn = await seed_master_run_turn(session, project, actor, thread)
    binding, _, _ = await _h3(session, project=project, actor=actor)
    references = [
        (await _image(session, project=project, actor=actor, kind="character",
                      name=f"Character-{i}", order=i))[2]
        for i in range(10)
    ]
    scope = MasterRunService(
        session, actor=actor, project=project, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    )
    await scope.create_for_origin_turn(turn_id=turn.id, goal="制作短片")
    for values, error_code in (
        (
            [{**references[0], "purpose": "generic_reference"}],
            "COMPLETE_FILM_REFERENCE_UNAVAILABLE",
        ),
        (references, "COMPLETE_FILM_DRAFT_COMPILER_BLOCKED"),
    ):
        with pytest.raises(ValidationAppError) as denied:
            await scope.propose_complete_film(
                turn, film=_film(binding, values), source_basis=AgentSourceBasis(),
            )
        assert denied.value.details["code"] == error_code, denied.value.details
        if error_code == "COMPLETE_FILM_DRAFT_COMPILER_BLOCKED":
            assert denied.value.details["errors"] == ["REFERENCE_SLOT_UNSUPPORTED"]
        assert not await session.scalar(select(func.count(NodeRun.id)))
        assert not await session.scalar(select(func.count(ProviderOperation.id)))

@pytest.mark.asyncio
async def test_catalog_is_not_a_product_approval_for_h3(session: AsyncSession) -> None:
    project, actor, thread = await seed_master_run_project(session, work_type="single_comic")
    turn = await seed_master_run_turn(session, project, actor, thread)
    binding, _, _ = await _h3(session, project=project, actor=actor)
    _, _, source = await _image(
        session, project=project, actor=actor, kind="character", name="Xiaolin", order=0,
    )
    scope = MasterRunService(
        session, actor=actor, project=project, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    )
    await scope.create_for_origin_turn(turn_id=turn.id, goal="制作短片")
    with pytest.raises(ValidationAppError) as denied:
        await scope.propose_complete_film(
            turn, film=_film(binding, [source]), source_basis=AgentSourceBasis(),
        )
    assert denied.value.details["code"] == "DYNAMIC_MODEL_CAPABILITY_UNVERIFIED"
    assert not await session.scalar(select(func.count(NodeRun.id)))
    assert not await session.scalar(select(func.count(ProviderOperation.id)))
