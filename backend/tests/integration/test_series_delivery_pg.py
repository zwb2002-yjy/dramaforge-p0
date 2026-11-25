"""Both render writers contribute exact episode receipts to the read-only series summary."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Episode, Scene, Shot
from app.assets.source_use import SourceUseService
from app.contracts.delivery_verification import DeliveryPlanRef
from app.director.assistant_models import DirectorThread
from app.director.business_flows import BusinessFlowService
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalService
from app.editing.adapter import EditingAdapter
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.application.facts import ProductionFacts
from app.production.edit_session_render import (
    create_edit_session_render,
    execute_edit_session_render,
)
from app.production.final_film import execute_final_film_node_run, queue_final_film_render
from app.production.models import ProductionGraph
from app.production.series_delivery import series_delivery_summary
from app.production.service import GraphService
from app.production.session_exports import SessionExports
from app.production.work_delivery import observe_shot_production
from app.runtime.scheduler import NodeRunScheduler
from app.shared.db import set_rls_context
from app.storage.minio_store import get_object_store
from sqlalchemy import func, select, text
from test_phase5_restart_recovery_pg import pg_session as pg_session
from test_phase5_restart_recovery_pg import pytestmark as pytestmark
from tests.unit.test_master_runs import _plan, _plan_proposal, _turn

from fixtures.final_film_seed import _fake_enqueue, _seed_project, _seed_renderable_final_film


async def attach_video_lineage(db, project, owner, shots, videos):
    """The generic film fixture predates verification of the video's producer."""
    for shot, video in zip(shots, videos, strict=True):
        node = await db.scalar(select(GraphNode).join(
            ProductionGraph, ProductionGraph.current_version_id == GraphNode.graph_version_id,
        ).where(
            ProductionGraph.project_id == project.id,
            ProductionGraph.scope_entity_id == shot.id, GraphNode.node_type == "video",
        ))
        assert node is not None
        run = NodeRun(
            project_id=project.id, graph_version_id=node.graph_version_id, graph_node_id=node.id,
            idempotency_key=f"fixture-video:{shot.id}", input_hash=video.content_hash,
            status="completed", result_artifact_id=video.id, created_by=owner.id,
            input_snapshot={"shot_id": str(shot.id), "stage": "video", "node_key": node.node_key},
        )
        db.add(run)
        await db.flush()
        video.produced_by_run_id = run.id
    await db.flush()


async def observe_delivery(db, service, run):
    scope = DeliveryPlanRef(
        master_run_id=run.id, plan_id=run.current_plan_id, control_epoch=run.control_epoch,
    )
    facts = ProductionFacts(db)
    reader, slot_reader = facts.delivery_verifiers()
    work_production, work_edit, work_references = facts.work_delivery_verifiers()
    return await service.verify_delivery(
        scope=scope, delivery_verifier=reader, slot_verifier=slot_reader,
        work_production=work_production, work_edit=work_edit,
        work_references=work_references,
    )


async def test_current_series_needs_two_complete_matching_packages(pg_session, monkeypatch):
    db = pg_session
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, user, edit, shots, videos = await _seed_renderable_final_film(db)
    await attach_video_lineage(db, project, user, shots, videos)
    project.work_type = "serial_comic"
    project.planned_episode_count = 2
    first = await db.scalar(select(Episode).where(Episode.project_id == project.id))
    edit.episode_id = first.id
    edit.timeline = {
        **edit.timeline,
        "clips": [
            {**clip, "subtitle": "Episode one", "subtitle_enabled": True}
            for clip in edit.timeline["clips"]
        ],
    }
    await EditingAdapter(db).save_timeline(
        project_id=project.id, session_id=edit.id,
        timeline=edit.timeline, expected_session_version=edit.version,
    )
    await db.commit()
    graphs = GraphService(db)
    graph = await graphs.create_graph(
        project_id=project.id,
        scope_type="project",
        scope_entity_id=project.id,
        template_key="final-film-v1",
        created_by=user.id,
        definition={
            "nodes": [{"key": "final_film_assembly", "type": "export", "display_name": "Final"}],
            "edges": [],
        },
    )
    old_version = graph.current_version_id
    legacy = await graphs.materialize_definition(version_id=old_version)
    await graphs.publish(version_id=old_version, published_by=user.id)

    async def old_graph(*args, **kwargs):
        return graph, legacy.nodes["final_film_assembly"], legacy.version.version_number

    async def queue_first():
        return await queue_final_film_render(
            db,
            project_id=project.id,
            edit_session_id=edit.id,
            expected_timeline_version=edit.version,
            actor_id=user.id,
            idempotency_key="episode-1",
            name="Episode one",
        )

    # Seed an authentic queued request in the former one-node graph.
    with monkeypatch.context() as older:
        older.setattr("app.production.final_film._ensure_final_graph", old_graph)
        queued = await queue_first()
    await db.commit()
    # Re-reading a receipt is side-effect free. Advance the graph through its normal
    # integration entry first, then verify that a replay still finds the older run.
    assert (await queue_first()).node_run_id == queued.node_run_id
    assert graph.current_version_id == old_version
    from app.production.delivery_graph import delivery_graph

    await delivery_graph(db, project_id=project.id, actor_id=user.id)
    replay = await queue_first()
    assert replay.node_run_id == queued.node_run_id and graph.current_version_id != old_version
    run = await db.get(NodeRun, queued.node_run_id)
    run.status = "running"
    await db.commit()
    store = get_object_store()
    await execute_final_film_node_run(
        db, run=run, node=await db.get(GraphNode, run.graph_node_id), obj_store=store
    )
    await db.commit()
    first_summary = await series_delivery_summary(db, project)
    assert not first_summary.ready and first_summary.ready_episodes == 1, first_summary
    assert first_summary.missing_episode_ranges == [(2, 2)]
    first_package = first_summary.episodes[0]
    assert (await queue_first()).node_run_id == queued.node_run_id

    second = Episode(project_id=project.id, episode_number=2, title="Second")
    asset = Asset(project_id=project.id, kind="video", name="Shared location", version=1)
    db.add_all([asset, second])
    await db.flush()
    version = AssetVersion(
        project_id=project.id,
        asset_id=asset.id,
        version_number=1,
        kind="video",
        name=asset.name,
        description="",
        status="formal",
        created_by=user.id,
    )
    db.add(version)
    await db.flush()
    asset.current_version_id = version.id
    member = AssetVersionReference(
        project_id=project.id,
        asset_version_id=version.id,
        artifact_id=videos[0].id,
        reference_role="primary",
        label="",
        sort_order=0,
    )
    db.add(member)
    await set_rls_context(
        db, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    await SourceUseService(db, project=project, actor=user).declare(
        artifact_id=videos[0].id,
        allowed_uses=["creation", "export"],
        statement="Local synthetic footage for both episodes",
        request_key="series-private-edit-source",
    )
    await db.flush()
    adapter = EditingAdapter(db)
    cut = await adapter.create_session(
        project_id=project.id,
        user_id=user.id,
        name="Second cut",
        episode_id=second.id,
    )
    saved = await adapter.save_timeline(
        project_id=project.id,
        session_id=cut.id,
        expected_session_version=cut.version,
        timeline={
            "schema_version": 2,
            "clips": [
                {
                    "id": "two",
                    "order": 1,
                    "duration_seconds": 1,
                    "subtitle": "Episode two",
                    "source": {
                        "kind": "asset_version",
                        "asset_id": str(asset.id),
                        "asset_version_id": str(version.id),
                        "asset_version_reference_id": str(member.id),
                    },
                }
            ],
        },
    )
    receipt, _ = await SessionExports(db).create_session_export(
        project_id=project.id,
        session_id=saved.id,
        requested_by=user.id,
        format="mp4",
    )
    task = await create_edit_session_render(
        db,
        project_id=project.id,
        session_id=saved.id,
        export_id=receipt.id,
        actor_id=user.id,
    )
    assert not (await series_delivery_summary(db, project)).ready
    thread = DirectorThread(
        project_id=project.id,
        scope_type="project",
        scope_entity_id=project.id,
        title="Delivery",
        created_by=user.id,
    )
    db.add(thread)
    await db.flush()
    service = MasterRunService(db, project=project, actor=user)

    async def goal_for(targets):
        turn = await _turn(db, project, user, thread)
        goal = await service.create_for_origin_turn(turn_id=turn.id, goal="交付两集 MP4 和字幕")
        proposal = await _plan_proposal(db, project, user, thread)
        plan = await service.append_plan(
            run_id=goal.id,
            proposal_id=proposal.id,
            created_by_turn_id=turn.id,
            plan_data=_plan(
                goal,
                input_versions={f"project:{project.id}": project.version},
                completion=[
                    {
                        "rule_id": "project_delivery_ready_v1",
                        "work_type": "serial_comic",
                        "targets": targets,
                    }
                ],
            ),
        )
        result = await ProposalService(db, actor=user).partial_apply(
            project=project,
            proposal_id=proposal.id,
            apply_input=PartialApplyInput.model_validate(
                {
                    "decisions": [
                        {
                            "item_id": str(plan.decision_ref),
                            "decision": "accepted",
                        }
                    ]
                }
            ),
        )
        assert result.accepted == [plan.decision_ref]
        return goal

    good = [
        {"episode_id": str(first.id)},
        {
            "episode_id": str(second.id),
            "edit_session_id": str(saved.id),
            "timeline_version": saved.version,
        },
    ]
    goal = await goal_for(good)
    incomplete_receipt = await observe_delivery(db, service, goal)
    assert goal.status == "waiting"
    assert incomplete_receipt["source"] == "system"
    evidence = incomplete_receipt["checks"][-1]["evidence_refs"]
    assert evidence[0]["export_id"] == str(first_package.export_id)
    assert evidence[1]["blockers"] == ["DELIVERY_CURRENT_EXPORT_MISSING"]
    await execute_edit_session_render(
        db,
        run=task,
        node=await db.get(GraphNode, task.graph_node_id),
        obj_store=store,
    )
    await db.commit()
    await db.execute(text("SET LOCAL ROLE dramaforge_app"))
    await set_rls_context(
        db, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id
    )
    complete = await series_delivery_summary(db, project)
    assert complete.ready and complete.ready_episodes == 2, complete
    assert complete.episodes[0] == first_package
    episode_two = complete.episodes[1]
    success = await observe_delivery(db, service, goal)
    assert goal.status == "succeeded" and success["satisfied"]
    assert {p["export_id"] for p in success["checks"][-1]["evidence_refs"]} == {
        str(first_package.export_id),
        str(receipt.id),
    }
    stale_goal = await goal_for(good)
    wrong_scope = await goal_for([good[0], {**good[1], "export_id": str(first_package.export_id)}])
    denied = await observe_delivery(db, service, wrong_scope)
    assert wrong_scope.status == "waiting" and not denied["satisfied"]
    from app.director.story_proposal import create_story_proposal

    turn = await _turn(db, project, user, thread)
    story_goal = await service.create_for_origin_turn(turn_id=turn.id, goal="核验已采纳剧集")
    story_plan, story_proposal = await service.propose_delivery_check(turn, story_arrangement=True)
    approvals = ProposalService(db, actor=user)
    await approvals.partial_apply(
        project=project,
        proposal_id=story_proposal,
        apply_input=PartialApplyInput.model_validate(
            {"decisions": [{"item_id": str(story_plan.decision_ref), "decision": "accepted"}]}
        ),
    )
    draft = await create_story_proposal(
        db,
        project_id=project.id,
        actor=user,
        draft_text="\n".join(
            f"# 第 {n} 集 — 确认{n}\n## 场景 1 — 灯会 / 夜间\n### 镜头 1 — 中景\n画面：灯笼"
            for n in (1, 2)
        ),
        brief="Episode arrangement",
        filename="episodes.md",
        idempotency_key="story-verify",
    )
    episode_items = [row for row in draft.items if row.command == "story.upsert_episode"]
    assert len(episode_items) == 2
    decision = await approvals.partial_apply(
        project=project,
        proposal_id=draft.proposal.id,
        arrangement_plan=DeliveryPlanRef(
            master_run_id=story_goal.id,
            plan_id=story_plan.id,
            control_epoch=story_goal.control_epoch,
        ),
        apply_input=PartialApplyInput.model_validate(
            {"decisions": [{"item_id": str(i.id), "decision": "accepted"} for i in episode_items]}
        ),
    )
    assert decision.accepted == [i.id for i in episode_items]
    waiting = await observe_delivery(db, service, story_goal)
    assert story_goal.status == "waiting", waiting
    assert waiting["checks"][-1]["reason_code"] == "WORK_STORY_APPLY_REQUIRED"
    remaining = [row for row in draft.items if row.command != "story.upsert_episode"]
    applied = await approvals.partial_apply(
        project=project,
        proposal_id=draft.proposal.id,
        apply_input=PartialApplyInput.model_validate(
            {"decisions": [{"item_id": str(i.id), "decision": "accepted"} for i in remaining]}
        ),
    )
    assert set(applied.accepted) == {i.id for i in remaining}, applied
    result = await observe_delivery(db, service, story_goal)
    assert story_goal.status == "succeeded", result["checks"][-1]
    proof = result["checks"][-1]
    assert {r["episode_id"] for r in proof["story_receipts"]} == {str(first.id), str(second.id)}
    assert {r["export_id"] for r in proof["evidence_refs"]} == {
        str(first_package.export_id),
        str(receipt.id),
    }
    flows = BusinessFlowService(db, actor=user, project=project)
    instance = await flows.effective_flow(
        run=story_goal, plan=story_plan, flow_key="serial_comic_v1",
    )
    assert instance is not None and instance.status == "succeeded"
    steps = {step.step_key: step for step in await flows.steps(instance.id)}
    assert any(
        ref.get("source", {}).get("kind") == "asset_version"
        for ref in steps["produce_shots"].result_refs
    )
    subtitle = await db.get(Artifact, episode_two.srt_artifact_id)
    assert await store.get_bytes(object_key=subtitle.object_key)
    subtitle.deleted_at = datetime.now(UTC)
    await db.flush()
    incomplete = await series_delivery_summary(db, project)
    assert not incomplete.ready and incomplete.episodes[1].blockers == ["DELIVERY_SRT_MISSING"]
    assert incomplete.episodes[0] == first_package
    await adapter.save_timeline(
        project_id=project.id,
        session_id=saved.id,
        expected_session_version=saved.version,
        timeline={**saved.timeline, "metadata": {"note": "New approved version"}},
    )
    revised = await series_delivery_summary(db, project)
    assert not revised.ready and revised.episodes[0] == first_package
    assert revised.episodes[1].blockers == ["DELIVERY_CURRENT_EXPORT_MISSING"]
    outdated = await observe_delivery(db, service, stale_goal)
    assert stale_goal.status == "waiting"
    assert outdated["checks"][-1]["reason_code"] == "DELIVERY_TIMELINE_CHANGED"
    assert await observe_delivery(db, service, goal) is None
    assert await service.last_verification(goal) == success


@pytest.mark.parametrize("work_type", ["animation_promo", "single_comic"])
async def test_goal_checks_the_exact_work_scope_and_saved_inputs(
    pg_session, monkeypatch, work_type
):
    db = pg_session
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, owner, edit, shots, videos = await _seed_renderable_final_film(db, shot_count=2)
    await attach_video_lineage(db, project, owner, shots, videos)
    proof = await observe_shot_production(
        db, project_id=project.id, selected=None, shot_ids=tuple(shot.id for shot in shots),
    )
    assert set(proof.progress.values()) == {"ready_to_edit"}
    project.work_type = work_type
    episode = await db.scalar(select(Episode).where(Episode.project_id == project.id))
    scoped = episode.id if work_type == "single_comic" else None
    edit.episode_id = scoped
    edit.timeline = {
        **edit.timeline,
        "clips": [
            {**clip, "subtitle": "Closing", "subtitle_enabled": True}
            for clip in edit.timeline["clips"][:1]
        ],
    }
    await EditingAdapter(db).save_timeline(
        project_id=project.id, session_id=edit.id,
        timeline=edit.timeline, expected_session_version=edit.version,
    )
    await db.commit()
    job = await queue_final_film_render(
        db,
        project_id=project.id,
        edit_session_id=edit.id,
        expected_timeline_version=edit.version,
        actor_id=owner.id,
        idempotency_key="work-scope",
        name="Closing",
    )
    render = await db.get(NodeRun, job.node_run_id)
    render.status = "running"
    await db.commit()
    await execute_final_film_node_run(
        db,
        run=render,
        node=await db.get(GraphNode, render.graph_node_id),
        obj_store=get_object_store(),
    )
    thread = DirectorThread(
        project_id=project.id,
        scope_type="project",
        scope_entity_id=project.id,
        title="Work",
        created_by=owner.id,
    )
    db.add(thread)
    await db.flush()
    turn = await _turn(db, project, owner, thread)
    service = MasterRunService(db, project=project, actor=owner)
    goal = await service.create_for_origin_turn(turn_id=turn.id, goal="技术交付")
    plan, proposal_id = await service.propose_delivery_check(turn)
    await ProposalService(db, actor=owner).partial_apply(
        project=project,
        proposal_id=proposal_id,
        apply_input=PartialApplyInput.model_validate(
            {
                "decisions": [
                    {
                        "item_id": str(plan.decision_ref),
                        "decision": "accepted",
                    }
                ]
            }
        ),
    )
    outcome = await observe_delivery(db, service, goal)
    if work_type == "animation_promo":
        assert goal.status == "waiting" and outcome["checks"][-1]["satisfied"]
        review = outcome["culture_review"]
        package = outcome["checks"][-1]["evidence_refs"][0]
        assert review["status"] == "pending" and review["export_id"] == package["export_id"]
        assert (await observe_delivery(db, service, goal))["culture_review"] == review

        revision = await db.begin_nested()
        await EditingAdapter(db).save_timeline(
            project_id=project.id, session_id=edit.id, expected_session_version=edit.version,
            timeline={**edit.timeline, "metadata": {"note": "Edited after the cultural review"}},
        )
        stale = await ProposalService(db, actor=owner).partial_apply(
            project=project, proposal_id=UUID(review["proposal_id"]),
            apply_input=PartialApplyInput.model_validate({
                "decisions": [{"item_id": review["item_id"], "decision": "accepted"}],
            }),
        )
        assert not stale.accepted and stale.failed[0]["code"] == "PROPOSAL_STALE"
        await revision.rollback()
        await db.refresh(edit)
        await db.refresh(goal)
        decision = await ProposalService(db, actor=owner).partial_apply(
            project=project, proposal_id=UUID(review["proposal_id"]),
            apply_input=PartialApplyInput.model_validate({
                "decisions": [{"item_id": review["item_id"], "decision": "accepted"}],
            }),
        )
        assert decision.accepted == [UUID(review["item_id"])], decision
        outcome = await observe_delivery(db, service, goal)
        assert outcome["culture_review"]["status"] == "accepted"
    assert goal.status == "succeeded", outcome["checks"][-1]
    ref = outcome["checks"][-1]["evidence_refs"][0]
    assert ref["episode_id"] == (str(scoped) if scoped else None)
    assert ref["edit_session_id"] == str(edit.id) and ref["render_node_run_id"] == str(render.id)
    assert len(ref["srt_content_hash"]) == len(ref["mp4_content_hash"]) == 64
    flows = BusinessFlowService(db, actor=owner, project=project)
    instance = await flows.effective_flow(run=goal, plan=plan, flow_key=f"{work_type}_v1")
    assert instance is not None and instance.status == "succeeded"
    steps = {step.step_key: step for step in await flows.steps(instance.id)}
    assert {step.status for step in steps.values()} == {"succeeded"}
    assert [ref["shot_id"] for ref in steps["produce_shots"].result_refs] == [str(shots[0].id)]
    story = steps["adopt_story"].result_refs[0]["story_scope"][0]
    assert story["scenes"][0]["shot_ids"] == [str(shot.id) for shot in shots]


@pytest.mark.parametrize(
    ("work_type", "count"), [("animation_promo", 1), ("single_comic", 1), ("serial_comic", 2)],
)
async def test_work_goals_wait_for_an_explicit_story_from_an_empty_project(
    pg_session, work_type, count,
):
    from app.director.story_proposal import create_story_proposal

    db = pg_session
    project, owner = await _seed_project(db)
    project.work_type = work_type
    project.planned_episode_count = count if work_type == "serial_comic" else None
    thread = DirectorThread(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        title="Empty work", created_by=owner.id,
    )
    db.add(thread)
    await db.flush()
    service = MasterRunService(db, project=project, actor=owner)
    turn = await _turn(db, project, owner, thread)
    goal = await service.create_for_origin_turn(turn_id=turn.id, goal="交付一部作品")
    plan, proposal_id = await service.propose_delivery_check(turn)
    approvals = ProposalService(db, actor=owner)
    await approvals.partial_apply(
        project=project, proposal_id=proposal_id,
        apply_input=PartialApplyInput(decisions=[{
            "item_id": plan.decision_ref, "decision": "accepted",
        }]),
    )
    result = await observe_delivery(db, service, goal)
    assert goal.status == "waiting" and not result["satisfied"]
    assert result["checks"][-1]["reason_code"] == "WORK_STORY_APPLY_REQUIRED"

    draft = await create_story_proposal(
        db, project_id=project.id, actor=owner, filename="work.md", brief="工作范围",
        draft_text="\n".join(
            f"# 第 {n} 集 — 核对{n}\n## 场景 1 — 古桥 / 夜间\n### 镜头 1 — 中景\n画面：古桥"
            for n in range(1, count + 1)
        ),
        idempotency_key="work-story",
    )
    assert not (await observe_delivery(db, service, goal))["satisfied"]
    applied = await approvals.partial_apply(
        project=project, proposal_id=draft.proposal.id,
        apply_input=PartialApplyInput.model_validate({
            "decisions": [
                {"item_id": str(item.id), "decision": "accepted"} for item in draft.items
            ],
        }),
    )
    assert set(applied.accepted) == {item.id for item in draft.items}, applied
    result = await observe_delivery(db, service, goal)
    assert not result["satisfied"]
    assert result["checks"][-1]["reason_code"] == "WORK_MEDIA_AUTHORIZATION_REQUIRED"
    flows = BusinessFlowService(db, actor=owner, project=project)
    instance = await flows.effective_flow(run=goal, plan=plan, flow_key=f"{work_type}_v1")
    assert instance is not None and instance.status == "waiting"
    steps = {step.step_key: step for step in await flows.steps(instance.id)}
    assert steps["adopt_story"].status == "succeeded"
    assert len(steps["adopt_story"].result_refs[0]["story_scope"]) == count
    assert steps["export_film"].status != "succeeded"
    [progress] = await flows.attempts(steps["produce_shots"].id)
    assert set(progress.receipt_ref["shot_progress"].values()) == {"authorization_required"}
    assert await db.scalar(select(func.count()).select_from(NodeRun).where(
        NodeRun.project_id == project.id,
    )) == 0
    assert await db.scalar(select(func.count()).select_from(ProviderOperation).join(NodeRun).where(
        NodeRun.project_id == project.id,
    )) == 0
    edited = await db.scalar(select(Shot).join(Scene).join(Episode).where(
        Episode.project_id == project.id, Shot.project_id == project.id,
        Episode.episode_number == count,
    ))
    assert edited is not None
    edited.dialogue = "重新确定台词，镜头 ID 没有变化。"
    await db.flush()
    changed = await observe_delivery(db, service, goal)
    result = changed["checks"][-1]
    assert result["reason_code"] == "WORK_STORY_SCOPE_CHANGED"
    assert result["affected_episode_numbers"] == [count]
