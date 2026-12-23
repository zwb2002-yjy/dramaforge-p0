"""Both render writers contribute exact episode receipts to the read-only series summary."""

from datetime import UTC, datetime

import pytest
from app.access.guard import select_access_scope
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Episode
from app.assets.source_use import SourceUseService
from app.editing.adapter import EditingAdapter
from app.execution.models import Artifact, GraphNode, NodeRun
from app.production.edit_session_render import (
    create_edit_session_render,
    execute_edit_session_render,
)
from app.production.final_film import execute_final_film_node_run, queue_final_film_render
from app.production.formal_selection import list_formal_candidates
from app.production.models import ProductionGraph
from app.production.series_delivery import series_delivery_summary, verify_delivery_target
from app.production.service import GraphService
from app.production.session_exports import SessionExports
from app.runtime.scheduler import NodeRunScheduler
from app.storage.minio_store import get_object_store
from app.workers.render_context import resolve_manual_render_context
from pg_support import pg_session as pg_session
from pg_support import pytestmark as pytestmark
from sqlalchemy import select

from fixtures.final_film_seed import _fake_enqueue, _seed_renderable_final_film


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
            resolve_context=resolve_manual_render_context,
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
    await select_access_scope(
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
        resolve_context=resolve_manual_render_context,
    )
    assert not (await series_delivery_summary(db, project)).ready
    pending = await verify_delivery_target(
        db, project_id=project.id, episode_id=second.id, edit_session_id=saved.id,
        timeline_version=saved.version, export_id=receipt.id,
    )
    assert pending.blockers == ["DELIVERY_CURRENT_EXPORT_MISSING"]
    await execute_edit_session_render(
        db,
        run=task,
        node=await db.get(GraphNode, task.graph_node_id),
        obj_store=store,
    )
    await db.commit()
    await select_access_scope(
        db, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id
    )
    complete = await series_delivery_summary(db, project)
    assert complete.ready and complete.ready_episodes == 2, complete
    assert complete.episodes[0] == first_package
    episode_two = complete.episodes[1]
    assert episode_two.export_id == receipt.id
    wrong = await verify_delivery_target(
        db, project_id=project.id, episode_id=second.id, edit_session_id=saved.id,
        timeline_version=saved.version, export_id=first_package.export_id,
    )
    assert wrong.blockers == ["DELIVERY_CURRENT_EXPORT_MISSING"]
    assert first_package.srt_artifact_id != episode_two.srt_artifact_id
    for package, expected in ((first_package, "Episode one"), (episode_two, "Episode two")):
        subtitle = await db.get(Artifact, package.srt_artifact_id)
        content = await store.get_bytes(object_key=subtitle.object_key)
        cues = content.decode("utf-8").strip().split("\n\n")
        assert all(cue.splitlines()[2:] == [expected] for cue in cues)
    subtitle = await db.get(Artifact, episode_two.srt_artifact_id)
    subtitle.deleted_at = datetime.now(UTC)
    await db.flush()
    incomplete = await series_delivery_summary(db, project)
    assert not incomplete.ready and incomplete.episodes[1].blockers == ["DELIVERY_SRT_MISSING"]
    assert incomplete.episodes[0] == first_package
    exported_timeline_version = saved.version
    await adapter.save_timeline(
        project_id=project.id,
        session_id=saved.id,
        expected_session_version=saved.version,
        timeline={**saved.timeline, "metadata": {"note": "New approved version"}},
    )
    revised = await series_delivery_summary(db, project)
    assert not revised.ready and revised.episodes[0] == first_package
    assert revised.episodes[1].blockers == ["DELIVERY_CURRENT_EXPORT_MISSING"]
    outdated = await verify_delivery_target(
        db, project_id=project.id, episode_id=second.id, edit_session_id=saved.id,
        timeline_version=exported_timeline_version, export_id=receipt.id,
    )
    assert outdated.blockers == ["DELIVERY_TIMELINE_CHANGED"]


@pytest.mark.parametrize("work_type", ["animation_promo", "single_comic"])
async def test_export_package_checks_exact_work_scope_and_saved_inputs(
    pg_session, monkeypatch, work_type
):
    db = pg_session
    monkeypatch.setattr(NodeRunScheduler, "enqueue_node_run_only", _fake_enqueue)
    project, owner, edit, shots, videos = await _seed_renderable_final_film(db, shot_count=2)
    await attach_video_lineage(db, project, owner, shots, videos)
    candidates = await list_formal_candidates(
        db, project_id=project.id, shot_ids=[shot.id for shot in shots],
    )
    for shot, video in zip(shots, videos, strict=True):
        assert shot.formal_video_artifact_id == video.id
        [candidate] = [
            fact for fact in candidates[shot.id] if fact["artifact_id"] == video.id
        ]
        assert candidate["node_run_id"] == video.produced_by_run_id
        assert candidate["stage"] == "video" and candidate["review_allowed"] is True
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
        resolve_context=resolve_manual_render_context,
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
    package = await verify_delivery_target(
        db, project_id=project.id, episode_id=scoped, edit_session_id=edit.id,
        timeline_version=edit.version, export_id=None,
    )
    assert not package.blockers and package.episode_id == scoped
    assert package.edit_session_id == edit.id and package.render_node_run_id == render.id
    assert len(package.srt_content_hash) == len(package.mp4_content_hash) == 64
