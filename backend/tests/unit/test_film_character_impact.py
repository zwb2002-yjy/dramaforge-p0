"""Character impact obeys selected, completed media facts, not draft mentions."""

from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from app.access.models import Project
from app.api.v1.storyboard import read_asset_adoption_eligibility
from app.assets.models import AssetVersion, AssetVersionReference
from app.contracts.delivered_film import (
    DeliveredEpisodeEvidence,
    DeliveredEpisodeSnapshot,
    DeliveredFilmBase,
    DeliveredFilmEvidence,
)
from app.director.agent_sources import AgentSourceBasis
from app.director.business_flow_worker import _advance_complete_film
from app.director.business_flows import BusinessFlowService
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
    film_media_key,
)
from app.director.delivered_film import delivered_film_draft
from app.director.film_character_impact import FilmCharacterImpactReader
from app.director.film_revision import (
    FilmPlanSectionInput,
    FilmRevisionInput,
    read_film_plan_section,
    revise_film_plan,
)
from app.director.master_run_plan_catalog import MasterRunPlanCatalog, pending_film_basis
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.execution.media_submission import prepare_media_submission
from app.execution.models import Artifact, NodeRun
from app.execution.production_source_use import persist_production_artifact
from app.production.application.run_facts import ProductionRunFacts
from app.production.film_port import FilmProduction
from app.production.workbench_execution import WorkbenchExecutionPlan
from app.shared.production_source_evidence import (
    media_completion_grants,
    media_context_completion_evidence,
)
from app.storage.minio_store import InMemoryObjectStore
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_node_run_dispatch
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.director_master_runs import seed_master_run_project, seed_master_run_turn
from tests.unit.test_complete_film_image_references import (
    _film,
    _h3,
    _image,
    offline_approved_h3_contract,  # noqa: F401 - pytest registers imported fixtures
    offline_byok,  # noqa: F401
)


async def _finish_video(
    session: AsyncSession, *, project: Project, node: NodeRun,
    source: Artifact, store: InMemoryObjectStore,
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
    assert prepared.compiled.reference_artifact_ids == [source.id]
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
async def test_actual_revision_and_asset_preview_reverse_read_only_selected_versions(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, owner, thread = await seed_master_run_project(session, work_type="serial_comic")
    turn = await seed_master_run_turn(session, project, owner, thread)
    binding, _, _ = await _h3(session, project=project, actor=owner)
    asset, image, character = await _image(
        session, project=project, actor=owner, kind="character", name="Xiaolin", order=0,
    )
    _, _, scene = await _image(
        session, project=project, actor=owner, kind="scene", name="Riverside", order=0,
    )
    starting = _film(binding, [character]).episodes[0].model_dump(mode="json")
    episodes = [
        {**starting, "episode_number": number,
         "story_markdown": str(starting["story_markdown"]).replace("# 第1集", f"# 第{number}集")}
        for number in (1, 2, 3)
    ]
    episodes[2]["generations"] = []
    episodes[2]["clips"] = [{"source": {k: v for k, v in scene.items() if k != "purpose"},
                             "duration_seconds": 5}]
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
    await store.put_bytes(
        object_key=image.object_key, data=asset.name.encode(), mime_type=image.mime_type,
    )
    nodes = []
    selections = {}
    for number in (1, 2):
        key = film_media_key(number, "motion")
        await advance(key)
        receipts = await flows.complete_film_receipts(instances[key].id)
        node = await session.get(NodeRun, UUID(str(receipts["generate_media"]["node_run_id"])))
        assert node is not None
        await _finish_video(session, project=project, node=node, source=image, store=store)
        await advance(key)
        selected = (await flows.complete_film_receipts(instances[key].id))["adopt_media"]
        assert selected["node_run_id"] == str(node.id)
        selections[number] = selected["technical_selection"]
        nodes.append(node)

    previous = await session.get(AssetVersion, asset.current_version_id)
    assert previous is not None
    replacement = AssetVersion(
        project_id=project.id, asset_id=asset.id, version_number=2, kind="character",
        name=asset.name, status="candidate", created_by=owner.id,
    )
    session.add(replacement)
    await session.flush()
    member = AssetVersionReference(
        project_id=project.id, asset_version_id=replacement.id, artifact_id=image.id,
        reference_role="keyframe", label="Current portrait",
    )
    session.add(member)
    await session.flush()
    def no_model_admission(*args, **kwargs):
        pytest.fail("An adoption impact preview does not check or open model access.")

    with monkeypatch.context() as preview_only:
        preview_only.setattr(
            "app.providers.catalog_publication.catalog_new_create_blocker", no_model_admission,
        )
        preview = await read_asset_adoption_eligibility(
            project.id, owner, session, asset_version_id=replacement.id,
        )
    impact = preview.character_version_impact
    assert impact is not None and impact.previous_version_id == previous.id
    [work] = impact.works
    assert [(use.episode_number, use.clip_ordinals) for use in work.proven_uses] == [
        (1, (1,)), (2, (1,)),
    ]
    assert work.review_episode_numbers == (3,)
    assert asset.current_version_id == previous.id

    # A result ID from another NodeRun cannot replace the exact selection.
    original_result = nodes[1].result_artifact_id
    nodes[1].result_artifact_id = nodes[0].result_artifact_id
    await session.flush()
    ambiguous = await read_asset_adoption_eligibility(
        project.id, owner, session, asset_version_id=replacement.id,
    )
    assert ambiguous.character_version_impact is not None
    [changed] = ambiguous.character_version_impact.works
    assert [use.episode_number for use in changed.proven_uses] == [1]
    assert changed.review_episode_numbers == (2, 3)
    nodes[1].result_artifact_id = original_result
    await session.flush()

    # Make the specifically chosen edition current, then use the ordinary confirmed-plan revision.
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
    current = {**character, "asset_version_id": replacement.id,
               "asset_version_reference_id": member.id}
    revision = FilmRevisionInput.model_validate({
        "base": base, "max_total_provider_calls": 3,
        "changes": [{
            "kind": "replace_generation", "episode_number": 1, "generation_key": "motion",
            "expected_hash": old.page.items[0].item_hash,
            "generation": {**old_generation, "image_references": [current]},
        }],
    })
    revised, _ = await scope.propose_complete_film(
        revise_turn, revision=revision, max_provider_calls=1, source_basis=AgentSourceBasis(),
    )
    diff = revised.plan_data["film_revision"]
    [found] = diff["character_version_impacts"]
    assert found["previous_version_number"] == 1 and found["next_version_number"] == 2
    [scope_summary] = found["works"]
    assert scope_summary["changed_episode_numbers"] == [1]
    assert [row["episode_number"] for row in scope_summary["proven_uses"]] == [1, 2]
    assert scope_summary["review_episode_numbers"] == [3]
    assert revised.plan_data["new_provider_calls"] == 1
    assert (
        revised.plan_data["complete_film"]["episodes"][1]
        == plan.plan_data["complete_film"]["episodes"][1]
    )

    # Archived deliveries replace a delivered clip and insert a new generation; the
    # editable view deliberately no longer contains the original generation objects.
    # Only the immutable delivered-archive read is a fixture here. Selected origin
    # executions, accepted plan hashes, receipts and consumption are still real.
    snapshots = {}
    for number in (1, 2, 3):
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
             "generation": {**old_generation, "image_references": [current]}},
            {"kind": "replace_clip", "episode_number": 1, "clip_ordinal": 0,
             "expected_hash": original_clips.items[0].item_hash, "clip": new_clip},
        ],
    })
    edited_archive, *_ = revise_film_plan(original_delivered, archived_revision)
    archive_flows = BusinessFlowService(session, project=project, actor=owner)
    archive_catalog = MasterRunPlanCatalog(
        session, project=project, actor=owner, flows=archive_flows, film_production=production,
    )
    reader = FilmCharacterImpactReader(
        session, project=project, actor=owner, catalog=archive_catalog,
        flows=archive_flows, production=production,
    )
    [archived_impact] = await reader.revision(
        plan, revision=archived_revision, before=original_delivered,
        after=edited_archive, delivered=archive,
    )
    [archived_work] = archived_impact.works
    assert archived_work.changed_episode_numbers == (1,)
    assert [item.episode_number for item in archived_work.proven_uses] == [1, 2]
    assert archived_work.review_episode_numbers == (3,)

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
    assert uncertain_work.review_episode_numbers == (2, 3)
