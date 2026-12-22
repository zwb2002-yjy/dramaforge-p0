"""Reference impact obeys selected, completed media facts, not draft mentions."""

import json
from base64 import b64encode
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.models import Project, User
from app.access.projects import ProjectService
from app.api.schemas.storyboard import AssetAdoptionEligibilityRead
from app.api.v1.storyboard import read_asset_adoption_eligibility
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.public_assets import PublicAssetService
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFilmBase,
    DeliveredFilmEvidence,
)
from app.contracts.film_character_impact import FilmCharacterVersionImpact
from app.director.agent_sources import AgentSourceBasis
from app.director.business_flow_worker import _advance_complete_film
from app.director.business_flows import BusinessFlowService
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
    film_episode_key,
    film_media_key,
)
from app.director.delivered_film import delivered_film_draft
from app.director.film_character_impact import FilmReferenceImpactReader
from app.director.film_materials import (
    FilmMaterialsInput,
    read_film_materials,
    require_film_materials_page,
)
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionDiff,
    FilmRevisionInput,
    read_film_plan_section,
    revise_film_plan,
)
from app.director.master_run_plan_catalog import MasterRunPlanCatalog, pending_film_basis
from app.director.master_run_plan_contract import plan_hash
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash
from app.execution.media_submission import prepare_media_submission
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.production_source_use import persist_production_artifact
from app.main import create_app
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.production.workbench_execution import WorkbenchExecutionPlan
from app.providers.runtime import CompiledVideoRequest
from app.shared.db import get_session
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    media_completion_grants,
    media_context_completion_evidence,
)
from app.shared.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    issue_csrf_token,
    issue_session_token,
)
from app.storage.minio_store import InMemoryObjectStore
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_node_run_dispatch
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.unit.test_complete_film_image_references import (
    _film,
    _h3,
    _image,
    offline_approved_h3_contract,  # noqa: F401 - pytest registers imported fixtures
    offline_byok,  # noqa: F401
)


async def _owner_request(
    session: AsyncSession, project: Project, owner: User, method: str, path: str, **kwargs,
) -> httpx.Response:
    settings = get_settings()
    app = create_app(settings)
    csrf = issue_csrf_token(secret=settings.session_secret)

    async def fixture_session():
        yield session

    app.dependency_overrides[get_session] = fixture_session
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://director.fixture",
        headers={"X-Workspace-Id": str(project.workspace_id), CSRF_HEADER: csrf},
        cookies={
            SESSION_COOKIE: issue_session_token(user_id=owner.id, secret=settings.session_secret),
            CSRF_COOKIE: csrf,
        },
    ) as client:
        return await client.request(method, f"/api/v1/projects/{project.id}/{path}", **kwargs)


async def _outfit(
    session: AsyncSession, *, project: Project, owner: User, asset: Asset,
    label: str, order: int, role: str = "outfit",
    allowed_uses: tuple[str, ...] = ("creation", "external_processing", "export"),
) -> tuple[Artifact, AssetVersionReference]:
    image = Artifact(
        project_id=project.id, artifact_type="image", storage_state="available",
        object_key=f"offline/clothing/{uuid4()}.png",
        content_hash=sha256(label.encode()).hexdigest(),
        byte_size=len(label.encode()), mime_type="image/png",
    )
    session.add(image)
    await session.flush()
    member = AssetVersionReference(
        project_id=project.id, asset_version_id=asset.current_version_id,
        artifact_id=image.id, reference_role=role, label=label, sort_order=order,
    )
    session.add(member)
    await session.flush()
    await SourceUseService(session, actor=owner, project=project).declare(
        artifact_id=image.id, allowed_uses=list(allowed_uses), statement="Synthetic photo.",
        request_key=f"offline-outfit-{uuid4()}",
    )
    return image, member


async def _finish_video(
    session: AsyncSession, *, project: Project, node: NodeRun,
    sources: tuple[Artifact, ...], store: InMemoryObjectStore,
) -> None:
    """Supply synthetic result bytes to the actual compiler and provenance persistence."""
    snap = node.input_snapshot
    workbench = WorkbenchExecutionPlan.model_validate(snap["workbench_plan"])
    prepared = await prepare_media_submission(
        session, project=project, run=node, node_type="video", snap=snap, obj_store=store,
        prompt=workbench.prompt, canonical_image_bytes=None,
        has_canonical_binding=False, canonical_artifact=None, frozen_identity=None,
        workbench_plan=workbench, op=None, now=datetime.now(UTC),
        before_planned_dispatch=require_node_run_dispatch,
    )
    operation = prepared.operation
    assert prepared.compiled.reference_artifact_ids == [source.id for source in sources]
    assert isinstance(prepared.compiled, CompiledVideoRequest)
    sent = await prepared.runtime.submit_video(prepared.compiled)
    assert sent.remote_task_id == "offline-job"
    output = await store.put_bytes(
        object_key=f"offline/{node.id}.mp4", data=f"synthetic {node.id}".encode(),
        mime_type="video/mp4",
    )
    result = await persist_production_artifact(
        session, run=node, artifact_type="video", stored=output,
        grants=media_completion_grants(node.input_snapshot, operation.request_summary),
        context=media_context_completion_evidence(
            node.input_snapshot, operation.request_summary, node_run_id=node.id,
        ),
    )
    result.width, result.height = 576, 1024
    result.duration_seconds = Decimal("5")
    now = datetime.now(UTC)
    node.status = "completed"
    node.finished_at = now
    node.result_artifact_id = result.id
    node.output_summary = {"artifact_id": str(result.id), "content_hash": result.content_hash}
    operation.status = "succeeded"
    operation.completed_at = now
    operation.provider_operation_id = f"synthetic-{node.id}"
    review = await session.scalar(select(NodeRun).where(
        NodeRun.project_id == project.id,
        NodeRun.input_snapshot["upstream_node_run_id"].as_string() == str(node.id),
    ))
    assert review is not None
    proof = Artifact(
        project_id=project.id, artifact_type="document", storage_state="available",
        object_key=f"offline/{review.id}.json", content_hash=sha256(review.id.bytes).hexdigest(),
        mime_type="application/json", byte_size=5, produced_by_run_id=review.id,
    )
    session.add(proof)
    await session.flush()
    review.input_snapshot = {**review.input_snapshot, "upstream_artifact_id": str(result.id)}
    review.status = "completed"
    review.result_artifact_id = proof.id
    review.output_summary = {"status": "passed", "human_review_required": False}
    await session.flush()


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_approved_h3_contract")
@pytest.mark.parametrize("subject", ["character", "outfit", "scene"])
async def test_actual_revision_and_asset_preview_reverse_read_only_selected_versions(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, subject: str,
) -> None:
    clothing, scenery = subject == "outfit", subject == "scene"
    asset_kind = "scene" if scenery else "character"
    project, owner, thread = await seed_master_run_project(session, work_type="serial_comic")
    turn = await seed_master_run_turn(session, project, owner, thread)
    binding, _, _ = await _h3(session, project=project, actor=owner)
    asset, image, reference = await _image(
        session, project=project, actor=owner, kind=asset_kind,
        name="Riverside" if scenery else "Xiaolin", order=0,
    )
    unrelated_bytes = b"A different location with the same reference picture label"
    unrelated, unrelated_image, other_scene = await _image(
        session, project=project, actor=owner, kind="scene", name="Other Shore", order=0,
        data=unrelated_bytes,
    )
    assert unrelated.id != asset.id
    if scenery:
        # The project prohibits two scene assets with the same name, but reference labels
        # can legitimately match. A completed clip for that different asset is not a hit.
        other_member = await session.get(
            AssetVersionReference, other_scene["asset_version_reference_id"],
        )
        other_member.label = asset.name
        await session.flush()
    source_data = [(image, asset.name.encode())]
    initial_refs = [reference]
    revised_outfit = None
    outfit_variants: dict[str, dict[str, object]] = {}
    if clothing:
        first_image, _ = await _outfit(
            session, project=project, owner=owner, asset=asset, label="Travel coat", order=1,
        )
        second_image, _ = await _outfit(
            session, project=project, owner=owner, asset=asset, label="Ceremony coat", order=2,
        )
        source_data.append((first_image, b"Travel coat"))
        outfits = await read_film_materials(
            session, project=project, actor_id=owner.id, scope="film-outfits",
            request=FilmMaterialsInput(outfits_for_asset_id=asset.id), fits=lambda _: True,
        )
        assert outfits.outfits_for_asset_id == asset.id
        assert all(row["reference_role"] == "outfit" for row in outfits.items)
        for row in outfits.items:
            source = row["source"]
            assert isinstance(source, dict)
            outfit_variants[str(row["member_label"])] = {**source, "purpose": "clothing"}
        assert set(outfit_variants) == {"Travel coat", "Ceremony coat"}
        initial_refs.append(outfit_variants["Travel coat"])
        revised_outfit = second_image
        await require_film_materials_page(
            session, project=project, actor_id=owner.id, data=outfits.model_dump(mode="json"),
        )
        normal = await read_film_materials(
            session, project=project, actor_id=owner.id, scope="film-outfits",
            request=FilmMaterialsInput(), fits=lambda _: True,
        )
        assert "outfits_for_asset_id" not in normal.model_dump(mode="json")
        assert all("reference_role" not in item for item in normal.items)

    sent_requests = []

    async def stub(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/videos"
        sent_requests.append(await request.aread())
        return httpx.Response(200, json={"id": "offline-job", "status": "queued"})

    monkeypatch.setattr(
        "app.providers.egress.guarded_provider_transport", lambda **_: httpx.MockTransport(stub),
    )
    starting = _film(binding, initial_refs).episodes[0].model_dump(mode="json")
    episode_numbers = (1, 2, 3, 4) if scenery else (1, 2, 3)
    review_episodes = (3, 4) if scenery else (3,)
    episodes = [
        {**starting, "episode_number": number,
         "story_markdown": str(starting["story_markdown"]).replace("# 第1集", f"# 第{number}集")}
        for number in episode_numbers
    ]
    episodes[2]["generations"] = []
    episodes[2]["clips"] = [{"source": {k: v for k, v in other_scene.items() if k != "purpose"},
                             "duration_seconds": 5}]
    if scenery:
        # A selected, worked-on different asset deliberately has the same reference label.
        episodes[3]["generations"] = [
            {**starting["generations"][0], "image_references": [other_scene]},
        ]
    film = CompleteFilmPlanInput.model_validate({"title": "Riverside series", "episodes": episodes})
    production = FilmProduction(session)
    scope = MasterRunService(
        session, actor=owner, project=project, film_production=production,
        run_production=ProductionRunFacts(session),
    )
    run = await scope.create_for_origin_turn(turn_id=turn.id, goal="Verify actual film use")
    plan, proposal = await scope.propose_complete_film(
        turn, film=film, source_basis=AgentSourceBasis(),
    )
    if scenery:
        all_facts = plan.plan_data["generation_facts"]
        first_pin, unrelated_pin = (
            all_facts[film_media_key(number, "motion")]["pinned_image_references"][0]
            for number in (1, 4)
        )
        assert first_pin["member_label"] == unrelated_pin["member_label"]
        assert first_pin["source"]["asset_id"] != unrelated_pin["source"]["asset_id"]
    accepted = await ProposalService(
        session, actor=owner, film_production=production,
        run_production=ProductionRunFacts(session),
    ).partial_apply(
        project=project, proposal_id=proposal, apply_input=PartialApplyInput(
            decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
        ),
    )
    assert not accepted.failed
    flows = scope._flows()
    instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}

    async def advance(flow: str) -> None:
        await _advance_complete_film(
            session, actor=owner, project=project, service=flows, instance=instances[flow],
            execute_step=execute_complete_film_step, film_production=production,
        )

    await advance(STORY_FLOW_KEY)
    await advance(STORY_FLOW_KEY)
    store = InMemoryObjectStore()
    for source, data in source_data:
        await store.put_bytes(object_key=source.object_key, data=data, mime_type=source.mime_type)
    if scenery:
        await store.put_bytes(
            object_key=unrelated_image.object_key, data=unrelated_bytes,
            mime_type=unrelated_image.mime_type,
        )
    nodes = []
    selections = {}
    for number in ((1, 2, 4) if scenery else (1, 2)):
        key = film_media_key(number, "motion")
        await advance(key)
        receipts = await flows.complete_film_receipts(instances[key].id)
        node = await session.get(NodeRun, UUID(str(receipts["generate_media"]["node_run_id"])))
        assert node is not None
        await _finish_video(
            session, project=project, node=node, store=store,
            sources=((unrelated_image,) if number == 4
                     else tuple(source for source, _ in source_data)),
        )
        await advance(key)
        selected = (await flows.complete_film_receipts(instances[key].id))["adopt_media"]
        assert selected["node_run_id"] == str(node.id)
        selections[number] = selected["technical_selection"]
        nodes.append(node)
    original_calls = 3 if scenery else 2
    assert len(sent_requests) == original_calls
    second_media = await session.get(Artifact, nodes[1].result_artifact_id)
    assert second_media is not None
    preserved_file = (second_media.id, second_media.object_key, second_media.content_hash)
    preserved_bytes = await store.get_bytes(object_key=second_media.object_key)
    saved_edit = None
    if clothing or scenery:
        second_episode = film_episode_key(2)
        await advance(second_episode)
        episode_receipts = await flows.complete_film_receipts(instances[second_episode].id)
        saved_edit = episode_receipts["save_edit"]
    if clothing:
        assert all(b64encode(b"Travel coat") in body for body in sent_requests)
        assert all(b64encode(b"Ceremony coat") not in body for body in sent_requests)

    previous = await session.get(AssetVersion, asset.current_version_id)
    assert previous is not None
    replacement = AssetVersion(
        project_id=project.id, asset_id=asset.id, version_number=2, kind=asset_kind,
        name=asset.name, status="candidate", created_by=owner.id,
    )
    session.add(replacement)
    await session.flush()
    replacement_image = image
    replacement_bytes = b"Riverside, approved new scene reference"
    if scenery:
        replacement_image = Artifact(
            project_id=project.id, artifact_type="image", storage_state="available",
            object_key=f"offline/scene/{uuid4()}.png", mime_type="image/png",
            content_hash=sha256(replacement_bytes).hexdigest(), byte_size=len(replacement_bytes),
        )
        session.add(replacement_image)
        await session.flush()
        await SourceUseService(session, actor=owner, project=project).declare(
            artifact_id=replacement_image.id,
            allowed_uses=["creation", "external_processing", "export"],
            statement="Synthetic scene image", request_key="offline-replacement-scene",
        )
    member = AssetVersionReference(
        project_id=project.id, asset_version_id=replacement.id, artifact_id=replacement_image.id,
        reference_role="keyframe", label="Current reference picture",
    )
    session.add(member)
    await session.flush()
    def no_model_admission(*args, **kwargs):
        pytest.fail("An adoption impact preview does not check or open model access.")

    with monkeypatch.context() as preview_only:
        preview_only.setattr(
            "app.providers.catalog_publication.catalog_new_create_blocker", no_model_admission,
        )
        if scenery:
            reply = await _owner_request(
                session, project, owner, "GET", "assets/adoption-eligibility",
                params={"asset_version_id": str(replacement.id)},
            )
            assert reply.status_code == 200, reply.text
            preview = AssetAdoptionEligibilityRead.model_validate(reply.json())
        else:
            preview = await read_asset_adoption_eligibility(
                project.id, owner, session, asset_version_id=replacement.id,
            )
    impact = preview.scene_version_impact if scenery else preview.character_version_impact
    assert (preview.character_version_impact is None) is scenery
    assert (preview.scene_version_impact is not None) is scenery
    assert impact is not None and impact.previous_version_id == previous.id
    assert impact.next_version_id == replacement.id
    if scenery:
        previous_eligibility = await PublicAssetService(
            session, actor=owner,
        ).adoption_eligibility(project.id, asset_version_id=replacement.id)
        assert preview.eligibility_fingerprint == previous_eligibility.eligibility_fingerprint
        assert previous_eligibility.generated_member_count == preview.generated_member_count
        foreign = await ProjectService(session).create_project(
            workspace_id=project.workspace_id, actor=owner, name="Other owned project",
            work_type="serial_comic", aspect_ratio="9:16",
        )
        same_name, _, _ = await _image(
            session, project=foreign, actor=owner, kind="scene", name=asset.name, order=0,
        )
        assert same_name.name == asset.name and same_name.id != asset.id
        denied = await _owner_request(
            session, foreign, owner, "GET", "assets/adoption-eligibility",
            params={"asset_version_id": str(replacement.id)},
        )
        assert denied.status_code == 404 and "scene_version_impact" not in denied.json()
    [work] = impact.works
    assert [(use.episode_number, use.clip_ordinals) for use in work.proven_uses] == [
        (1, (1,)), (2, (1,)),
    ]
    assert work.review_episode_numbers == review_episodes
    assert asset.current_version_id == previous.id
    assert len(sent_requests) == original_calls

    # A result ID from another NodeRun cannot replace the exact selection.
    original_result = nodes[1].result_artifact_id
    nodes[1].result_artifact_id = nodes[0].result_artifact_id
    await session.flush()
    ambiguous = await read_asset_adoption_eligibility(
        project.id, owner, session, asset_version_id=replacement.id,
    )
    ambiguous_impact = (
        ambiguous.scene_version_impact if scenery else ambiguous.character_version_impact
    )
    assert ambiguous_impact is not None
    [changed] = ambiguous_impact.works
    assert [use.episode_number for use in changed.proven_uses] == [1]
    assert changed.review_episode_numbers == (2, *review_episodes)
    nodes[1].result_artifact_id = original_result
    await session.flush()

    # Make the specifically chosen edition current, then use the ordinary confirmed-plan revision.
    if scenery:
        adoption = await _owner_request(
            session, project, owner, "POST", f"assets/{asset.id}/versions/{replacement.id}/promote",
            json={
                "expected_asset_version": asset.version, "request_key": "adopt-offline-scene-v2",
                "eligibility_fingerprint": preview.eligibility_fingerprint,
            },
        )
        assert adoption.status_code == 201, adoption.text
        assert adoption.json()["publication_id"] is None
        assert adoption.json()["asset_version_id"] == str(replacement.id)
        assert asset.current_version_id == replacement.id
        assert previous.status == "historical"
        assert len(sent_requests) == original_calls
    elif not clothing:
        previous.status = "historical"
        await session.flush()
        replacement.status = "formal"
        asset.current_version_id = replacement.id
        await session.flush()
    await scope.control(run_id=run.id, operation="pause", expected_revision=run.revision)
    [base] = await scope.film_revision_bases(run)
    old = await scope.read_confirmed_film_plan_section(
        run.id, thread_id=thread.id, model_resolution={},
        request=FilmPlanSectionInput(base=base, section="generations", episode_number=1),
    )
    revise_turn = await seed_master_run_turn(session, project, owner, thread)
    revise_turn.master_run_id = run.id
    revise_turn.plan_revision = plan.revision
    revise_turn.intent_snapshot = {
        "intent": "revise_goal", "film_revision_bases": [base.model_dump(mode="json")],
        "pending_film_basis": pending_film_basis(run, None),
    }
    old_generation = film.episodes[0].generations[0].model_dump(mode="json")
    current_refs = (
        [reference, outfit_variants["Ceremony coat"]] if clothing else
        [{**reference, "asset_version_id": replacement.id, "asset_version_reference_id": member.id}]
    )
    revision = FilmRevisionInput.model_validate({
        "base": base, "max_total_provider_calls": original_calls + 1,
        "changes": [{
            "kind": "replace_generation", "episode_number": 1, "generation_key": "motion",
            "expected_hash": old.page.items[0].item_hash,
            "generation": {**old_generation, "image_references": current_refs},
        }],
    })
    revised, revised_proposal = await scope.propose_complete_film(
        revise_turn, revision=revision, max_provider_calls=1, source_basis=AgentSourceBasis(),
    )
    diff = revised.plan_data["film_revision"]
    assert ("scene_version_impacts" in diff) is scenery
    assert ("character_version_impacts" in diff) is not scenery
    [found] = diff["scene_version_impacts" if scenery else "character_version_impacts"]
    if not scenery:
        # The old role and clothing wire fields still round-trip into the same frozen hash.
        round_trip = FilmRevisionDiff.model_validate(diff).model_dump(mode="json")
        assert round_trip == diff
        assert plan_hash(revised.schema_version, {
            **revised.plan_data, "film_revision": round_trip,
        }) == revised.plan_hash
    if scenery:
        visible = await _owner_request(
            session, project, owner, "GET", f"director/master-runs/{run.id}/plans/{revised.id}",
        )
        assert visible.status_code == 200, visible.text
        assert visible.json()["decision_status"] == "pending"
        assert visible.json()["film_revision"]["scene_version_impacts"] == [found]
    assert found["previous_version_number"] == 1
    assert found["next_version_number"] == (1 if clothing else 2)
    if clothing:
        assert found["clothing_change"] == {
            "previous_member_id": outfit_variants["Travel coat"]["asset_version_reference_id"],
            "previous_member_label": "Travel coat",
            "next_member_id": outfit_variants["Ceremony coat"]["asset_version_reference_id"],
            "next_member_label": "Ceremony coat",
        }
        assert asset.current_version_id == previous.id
        assert revised_outfit is not None
        next_facts = revised.plan_data["generation_facts"][film_media_key(1, "motion")]
        assert [
            ref["artifact_id"] for ref in next_facts["pinned_image_references"]
            if ref["source"]["purpose"] == "clothing"
        ] == [str(revised_outfit.id)]
    else:
        assert "clothing_change" not in found
    if scenery:
        new_pin = revised.plan_data["generation_facts"][film_media_key(1, "motion")][
            "pinned_image_references"
        ][0]
        assert new_pin["artifact_id"] == str(replacement_image.id)
        assert new_pin["source"]["purpose"] == "generic_reference"
        assert new_pin["source"]["asset_version_reference_id"] == str(member.id)
    [scope_summary] = found["works"]
    assert scope_summary["changed_episode_numbers"] == [1]
    assert [row["episode_number"] for row in scope_summary["proven_uses"]] == [1, 2]
    assert scope_summary["review_episode_numbers"] == list(review_episodes)
    assert revised.plan_data["new_provider_calls"] == 1
    assert len(sent_requests) == original_calls
    carried = revised.plan_data["carried_receipts"][film_media_key(2, "motion")]
    assert carried["generate_media"]["node_run_id"] == str(nodes[1].id)
    assert carried["adopt_media"]["technical_selection"] == selections[2]
    if saved_edit is not None:
        assert revised.plan_data["carried_receipts"][film_episode_key(2)]["save_edit"] == saved_edit
    assert (
        revised.plan_data["complete_film"]["episodes"][1]
        == plan.plan_data["complete_film"]["episodes"][1]
    )

    # Archived deliveries replace a delivered clip and insert a new generation; the
    # editable view deliberately no longer contains the original generation objects.
    # Only the immutable delivered-archive read is a fixture here. Selected origin
    # executions, accepted plan hashes, receipts and consumption are still real.
    snapshots = {}
    for number in episode_numbers:
        evidence = DeliveredEpisodeEvidence(
            episode_number=number, episode_id=uuid4(), edit_session_id=uuid4(),
            timeline_version=1, timeline_hash="a" * 64, export_id=uuid4(),
            render_node_run_id=uuid4(), mp4_artifact_id=uuid4(), mp4_content_hash="b" * 64,
        )
        chosen = selections.get(number)
        rows = [{
            "id": "film-clip-1",
            "source": {"kind": "shot_formal", "artifact_id": chosen["artifact_id"],
                       "shot_id": chosen["shot_id"]},
            "selection_snapshot": {"artifact_hash": chosen["artifact_hash"]},
        }] if chosen is not None else []
        snapshots[number] = DeliveredEpisodeSnapshot(
            evidence=evidence, timeline={"clips": rows},
            technical_selections=[chosen] if chosen is not None else [],
        )

    async def original_delivery(*, project_id, evidence):
        assert project_id == project.id
        return snapshots[evidence.episode_number]

    monkeypatch.setattr(production, "original_delivery", original_delivery)
    original_delivered, _, _ = delivered_film_draft(film, snapshots)
    assert not original_delivered.episodes[0].generations
    archive = DeliveredFilmEvidence(
        base=DeliveredFilmBase(
            master_run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
            plan_hash=plan.plan_hash,
        ),
        run_revision=run.revision, story={},
        episodes=tuple(snapshot.evidence for snapshot in snapshots.values()),
    )
    archived_base = base.model_copy(update={"kind": "delivered"})
    original_clips = read_film_plan_section(original_delivered, request=FilmPlanSectionInput(
        base=archived_base, section="clips", episode_number=1, clip_ordinal=0,
    ))
    original_generations = read_film_plan_section(
        original_delivered, request=FilmPlanSectionInput(
            base=archived_base, section="generations", episode_number=1,
        ),
    )
    new_clip = original_delivered.episodes[0].clips[0].model_dump(mode="json")
    new_clip["source"] = {"kind": "generated_media", "generation_key": "motion"}
    archived_revision = FilmRevisionInput.model_validate({
        "base": archived_base,
        "changes": [
            {"kind": "insert_generation", "episode_number": 1,
             "expected_section_hash": original_generations.section_hash,
             "generation": {**old_generation, "image_references": current_refs}},
            {"kind": "replace_clip", "episode_number": 1, "clip_ordinal": 0,
             "expected_hash": original_clips.items[0].item_hash, "clip": new_clip},
        ],
    })
    edited_archive, *_ = revise_film_plan(original_delivered, archived_revision)
    archive_flows = BusinessFlowService(session, project=project, actor=owner)
    archive_catalog = MasterRunPlanCatalog(
        session, project=project, actor=owner, flows=archive_flows, film_production=production,
    )
    reader = FilmReferenceImpactReader(
        session, project=project, actor=owner, catalog=archive_catalog,
        flows=archive_flows, production=production,
    )
    [archived_impact] = await reader.revision(
        plan, revision=archived_revision, before=original_delivered,
        after=edited_archive, delivered=archive,
    )
    [archived_work] = archived_impact.works
    assert archived_work.changed_episode_numbers == (1,)
    assert (
        isinstance(archived_impact, FilmCharacterVersionImpact)
        and bool(archived_impact.clothing_change)
    ) is clothing
    assert [item.episode_number for item in archived_work.proven_uses] == [1, 2]
    assert archived_work.review_episode_numbers == review_episodes

    # Equal selected artifact/hash is ambiguous when its actual selection identity differs.
    snapshots[2].technical_selections.append({
        **selections[2], "candidate_node_run_id": str(nodes[0].id),
    })
    [uncertain] = await reader.revision(
        plan, revision=archived_revision, before=original_delivered,
        after=edited_archive, delivered=archive,
    )
    [uncertain_work] = uncertain.works
    assert [item.episode_number for item in uncertain_work.proven_uses] == [1]
    assert uncertain_work.review_episode_numbers == (2, *review_episodes)

    if clothing or scenery:
        if scenery:
            decision = await _owner_request(
                session, project, owner, "POST", f"director/proposals/{revised_proposal}/apply",
                json={
                    "decisions": [{"item_id": str(revised.decision_ref), "decision": "accepted"}],
                },
            )
            assert decision.status_code == 200, decision.text
            assert decision.json()["accepted"] == [str(revised.decision_ref)], decision.text
        else:
            next_decision = await ProposalService(
                session, actor=owner, film_production=production,
                run_production=ProductionRunFacts(session),
            ).partial_apply(
                project=project, proposal_id=revised_proposal, apply_input=PartialApplyInput(
                    decisions=[ProposalDecision(item_id=revised.decision_ref, decision="accepted")],
                ),
            )
            assert not next_decision.failed
        await session.refresh(run)
        if run.status == "paused":
            await scope.control(run_id=run.id, operation="resume", expected_revision=run.revision)
        instances = {
            row.flow_key: row
            for row in await flows.list_for_run(run.id) if row.plan_id == revised.id
        }
        await advance(STORY_FLOW_KEY)
        await advance(STORY_FLOW_KEY)
        first_key = film_media_key(1, "motion")
        await advance(first_key)
        first_media = await flows.complete_film_receipts(instances[first_key].id)
        execution = first_media["generate_media"]
        new_video = await session.get(NodeRun, UUID(str(execution["node_run_id"])))
        assert new_video is not None and new_video.id != nodes[0].id
        changed_image = replacement_image if scenery else revised_outfit
        chosen_bytes = replacement_bytes if scenery else b"Ceremony coat"
        assert changed_image is not None
        await store.put_bytes(
            object_key=changed_image.object_key, data=chosen_bytes,
            mime_type=changed_image.mime_type,
        )
        await _finish_video(
            session, project=project, node=new_video, store=store,
            sources=(changed_image,) if scenery else (image, changed_image),
        )
        assert len(sent_requests) == original_calls + 1
        if scenery:
            conditions = json.loads(sent_requests[-1])["conditions"]
            assert conditions == [{
                "type": "image", "role": "reference",
                "uri": "data:image/png;base64," + b64encode(replacement_bytes).decode(),
            }]
        else:
            assert b64encode(chosen_bytes) in sent_requests[-1]
            assert b64encode(b"Travel coat") not in sent_requests[-1]
        # The one confirmed change did not stage or send a replacement for episode 2.
        await session.refresh(nodes[1])
        assert nodes[1].result_artifact_id == original_result
        old_file = await session.get(Artifact, nodes[1].result_artifact_id, populate_existing=True)
        assert old_file is not None
        assert (old_file.id, old_file.object_key, old_file.content_hash) == preserved_file
        assert await store.get_bytes(object_key=old_file.object_key) == preserved_bytes
        assert sha256(preserved_bytes).hexdigest() == old_file.content_hash
        assert saved_edit is not None
        edit_session = await session.get(EditSession, UUID(str(saved_edit["edit_session_id"])))
        assert edit_session is not None
        assert timeline_hash(edit_session.timeline) == saved_edit["timeline_hash"]
        assert await session.scalar(select(func.count(ProviderOperation.id))) == original_calls + 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("offline_approved_h3_contract")
async def test_clothing_requires_one_exact_outfit_and_same_character_identity(
    session: AsyncSession,
) -> None:
    project, owner, thread = await seed_master_run_project(session, work_type="single_comic")
    turn = await seed_master_run_turn(session, project, owner, thread)
    binding, _, _ = await _h3(session, project=project, actor=owner)
    asset, _, identity = await _image(
        session, project=project, actor=owner, kind="character", name="Character A", order=0,
    )
    _, _, other = await _image(
        session, project=project, actor=owner, kind="character", name="Character B", order=0,
    )

    async def reference(label: str, order: int, **options):
        _, member = await _outfit(
            session, project=project, owner=owner, asset=asset, label=label, order=order, **options,
        )
        return {**identity, "asset_version_reference_id": member.id, "purpose": "clothing"}

    outfit = await reference("Coat A", 1)
    other_outfit = await reference("Coat B", 2)
    not_outfit = await reference("Unrelated portrait", 3, role="full_body")
    local_only = await reference("No external consent", 4, allowed_uses=("creation", "export"))
    scope = MasterRunService(
        session, actor=owner, project=project, film_production=FilmProduction(session),
        run_production=ProductionRunFacts(session),
    )
    await scope.create_for_origin_turn(turn_id=turn.id, goal="Select clothing")
    invalid = "COMPLETE_FILM_CLOTHING_REFERENCE_INVALID"
    for references, code in (
        ([outfit], invalid),
        ([other, outfit], invalid),
        ([identity, not_outfit], invalid),
        ([identity, outfit, other_outfit], invalid),
        ([identity, {**other_outfit, "purpose": "identity"}, outfit], invalid),
        ([identity, local_only], "SOURCE_USE_BLOCKED"),
    ):
        with pytest.raises(ValidationAppError) as denied:
            await scope.propose_complete_film(
                turn, film=_film(binding, references), source_basis=AgentSourceBasis(),
            )
        assert denied.value.details["code"] == code, denied.value.details
        assert not await session.scalar(select(func.count(NodeRun.id)))
        assert not await session.scalar(select(func.count(ProviderOperation.id)))
