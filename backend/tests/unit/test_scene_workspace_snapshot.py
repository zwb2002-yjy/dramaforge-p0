"""P3-04/P3-06 scene workspace and shot workbench snapshot tests (service level)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.models import Asset, AssetVersion, Episode, Scene, Shot
from app.assets.scene_service import SceneStructureService
from app.director.turn_service import DirectorTurnService
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.application.facts import ProductionFacts
from app.production.models import ProductionGraph, ShotReferenceBinding
from app.production.service import GraphService
from app.shared.base import Base
from app.shared.enums import ProjectStage
from app.shared.errors import ValidationAppError
from app.workbench.scene_service import SceneWorkspaceService, ShotWorkbenchService
from app.workbench.shot_service import ShotDesignService
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


async def _make_env() -> tuple[object, AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory()


async def _seed(session: AsyncSession) -> tuple[User, Project, Episode, Scene, Shot]:
    user = User(email=f"p3-{uuid4().hex}@example.com", display_name="Owner", password_hash="x")
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name="W")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name="P",
        stage=ProjectStage.DRAFT.value,
        aspect_ratio="16:9",
        target_platform="general",
        style_bible={},
        budget_limit=Decimal("0"),
        budget_currency="USD",
        provider_dispatch_frozen=False,
    )
    session.add(project)
    await session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="E1", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Studio",
        time_of_day="day",
        synopsis="intro",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        shot_type="medium",
        camera_move="static",
        visual_description="A turns",
        dialogue="Hi",
        status="draft",
        sort_order=1,
        image_prompt="close up",
        video_prompt="locked",
    )
    session.add(shot)
    await session.flush()
    return user, project, episode, scene, shot


async def _add_node_run(
    session: AsyncSession,
    *,
    project_id,
    shot_id,
    user,
    # ``node_runs.status`` is a database enum: seed only a value it can store.
    status: str = "completed",
    attempt_no: int = 1,
) -> NodeRun:
    existing_graph = (
        await session.execute(
            select(ProductionGraph).where(
                ProductionGraph.project_id == project_id,
                ProductionGraph.scope_type == "shot",
                ProductionGraph.scope_entity_id == shot_id,
            )
        )
    ).scalar_one_or_none()
    if existing_graph is None:
        graph = await GraphService(session).create_graph(
            project_id=project_id,
            scope_type="shot",
            scope_entity_id=shot_id,
            template_key="p3-test",
            created_by=user.id,
            definition={},
        )
        current_version_id = graph.current_version_id
    else:
        current_version_id = existing_graph.current_version_id
    node = (
        await session.execute(
            select(GraphNode).where(
                GraphNode.graph_version_id == current_version_id,
                GraphNode.node_key == "keyframe",
            )
        )
    ).scalar_one_or_none()
    if node is None:
        node = GraphNode(
            graph_version_id=current_version_id,
            node_key="keyframe",
            node_type="keyframe",
            display_name="Keyframe",
            cacheable=True,
        )
        session.add(node)
        await session.flush()
    result_artifact = None
    if status in {"completed", "cached", "completed_after_cancel"}:
        result_artifact = Artifact(
            project_id=project_id,
            artifact_type="image",
            storage_state="available",
            object_key=f"trace/{uuid4().hex}.png",
            content_hash=uuid4().hex * 2,
            mime_type="image/png",
            byte_size=1,
        )
        session.add(result_artifact)
        await session.flush()
    run = NodeRun(
        project_id=project_id,
        graph_version_id=current_version_id,
        graph_node_id=node.id,
        attempt_no=attempt_no,
        idempotency_key=f"run-{uuid4().hex}",
        input_hash=uuid4().hex * 2,
        input_snapshot={"shot_id": str(shot_id), "node_key": "keyframe"},
        status=status,
        result_artifact_id=result_artifact.id if result_artifact is not None else None,
        created_by=user.id,
    )
    session.add(run)
    await session.flush()
    if result_artifact is not None:
        result_artifact.produced_by_run_id = run.id
        await session.flush()
    return run


async def test_shot_workbench_exposes_exact_media_candidates() -> None:
    engine, session = await _make_env()
    try:
        user, project, _episode, _scene, shot = await _seed(session)
        run = await _add_node_run(
            session,
            project_id=project.id,
            shot_id=shot.id,
            user=user,
            status="completed",
        )
        workbench = await ShotWorkbenchService(session).get_workbench(
            project_id=project.id, shot_id=shot.id, actor=user
        )
        rows = [row for row in workbench["candidates"] if row.get("artifact_id") is not None]
        assert len(rows) == 1
        assert rows[0]["artifact_id"] == run.result_artifact_id
        assert rows[0]["stage"] == "image_keyframe"
        assert rows[0]["node_run_id"] == run.id
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]


async def test_scene_copy_is_an_independent_editable_draft(session: AsyncSession) -> None:
    user, project, _, scene, shot = await _seed(session)
    run = await _add_node_run(
        session, project_id=project.id, shot_id=shot.id, user=user, status="completed"
    )
    artifact_id = run.result_artifact_id
    session.add(ShotReferenceBinding(
        project_id=project.id, shot_id=shot.id, stage="both", artifact_id=artifact_id,
        resolution_mode="direct_artifact", purpose="identity", label="Lead", created_by=user.id,
    ))
    scene.design_state = {
        "visual_override": {"palette": ["blue"], "asset_id": str(artifact_id)},
        "continuity_context": {"scene_id": str(scene.id), "story_exit_target": "rain stops"},
        "creative_capabilities": {"snapshot_hash": "original"},
        "blocking_2d": {"lead": {"x": 0.5, "y": 1, "binding_id": "old"}},
    }
    shot.director_state = {
        "camera": {"movement": "pan", "source_run": str(run.id)},
        "generation_settings": {"video": {"mode_id": "old", "native_options": {"seed": 42}}},
        "model_overrides": {"video_model_id": "old-provider/model"},
        "voice": {"voice_id": "old-voice", "rate_percent": 10},
        "video_reference_risk": {"artifact_id": str(artifact_id)},
        "gaze": {"target_type": "asset", "target": str(artifact_id)},
        "workflow_participations": [{"workflow_id": "old"}],
    }
    shot.formal_keyframe_artifact_id = artifact_id
    shot.status = "completed"
    await session.flush()
    copy = await SceneStructureService(
        session, lock_experiment_ids=ProductionFacts(session).lock_experiment_ids_for_shots,
    ).copy(
        project_id=project.id, scene_id=scene.id, actor=user
    )
    duplicate = (await session.scalars(select(Shot).where(Shot.scene_id == copy.id))).one()
    assert copy.id != scene.id and duplicate.id != shot.id
    assert copy.design_state == {
        "visual_override": {"palette": ["blue"]},
        "continuity_context": {"story_exit_target": "rain stops"},
        "blocking_2d": {"lead": {"x": 0.5, "y": 1}},
    }
    assert duplicate.director_state == {
        "camera": {"movement": "pan"}, "voice": {"rate_percent": 10}
    }
    assert duplicate.dialogue == shot.dialogue and duplicate.image_prompt == shot.image_prompt
    assert duplicate.status == "draft" and duplicate.formal_keyframe_artifact_id is None
    new_workspace = await ShotWorkbenchService(session).get_workbench(
        project_id=project.id, shot_id=duplicate.id, actor=user
    )
    assert new_workspace["candidates"] == [] and new_workspace["references"] == []
    copy.design_state = {}
    duplicate.dialogue = "separate draft"
    await session.flush()
    await session.refresh(scene)
    await session.refresh(shot)
    assert scene.design_state["creative_capabilities"] == {"snapshot_hash": "original"}
    assert shot.dialogue == "Hi" and shot.formal_keyframe_artifact_id == artifact_id
    assert "generation_settings" in shot.director_state
    original = await ShotWorkbenchService(session).get_workbench(
        project_id=project.id, shot_id=shot.id, actor=user
    )
    assert original["references"][0]["artifact_id"] == artifact_id


async def test_historical_shot_model_fields_are_hidden_from_editing_and_preserved_on_save(
    session: AsyncSession,
) -> None:
    user, project, _, scene, shot = await _seed(session)
    history = {"model_overrides": {"video_model_id": "old-provider/model"}}
    shot.director_state = {**history, "action": {"description": "before"}}
    await session.flush()
    original_version = shot.version
    workspace = await SceneWorkspaceService(session).get_workspace(
        project_id=project.id, scene_id=scene.id, actor=user
    )
    workbench = await ShotWorkbenchService(session).get_workbench(
        project_id=project.id, shot_id=shot.id, actor=user
    )
    draft = workspace["shots"][0]["director_state"]
    assert draft == {"action": {"description": "before"}}
    assert workbench["shot"]["director_state"] == draft
    assert workbench["prompt"]["director_state"] == draft

    service = ShotDesignService(session, save_effects_factory=DirectorTurnService)
    with pytest.raises(ValidationAppError, match="binding ID"):
        await service.update_shot_design(
            project_id=project.id, shot_id=shot.id, actor=user,
            expected_version=original_version, director_state=history,
        )
    updated = await service.update_shot_design(
        project_id=project.id, shot_id=shot.id, actor=user, expected_version=original_version,
        director_state={**draft, "action": {"description": "after"}},
        video_prompt="an ordinary edit",
    )
    assert updated.version == original_version + 1
    await session.refresh(shot)
    assert shot.director_state == {**history, "action": {"description": "after"}}
    assert shot.video_prompt == "an ordinary edit"

async def test_trace_marks_unknown_provider_submission_for_manual_reconciliation() -> None:
    """A possibly-billed submission must be visible instead of inviting a retry."""
    engine, session = await _make_env()
    try:
        user, project, _episode, scene, shot = await _seed(session)
        unknown_run = await _add_node_run(
            session, project_id=project.id, shot_id=shot.id, user=user, status="failed"
        )
        settled_run = await _add_node_run(
            session,
            project_id=project.id,
            shot_id=shot.id,
            user=user,
            status="completed",
            attempt_no=2,
        )
        session.add_all(
            [
                ProviderOperation(
                    node_run_id=unknown_run.id,
                    attempt_no=1,
                    purpose="primary",
                    operation_kind="video.generate",
                    actual_provider="agnes",
                    actual_model="agnes-video-v2.0",
                    request_fingerprint=uuid4().hex * 2,
                    status="unknown_submission",
                ),
                ProviderOperation(
                    node_run_id=settled_run.id,
                    attempt_no=1,
                    purpose="primary",
                    operation_kind="video.generate",
                    actual_provider="agnes",
                    actual_model="agnes-video-v2.0",
                    request_fingerprint=uuid4().hex * 2,
                    status="succeeded",
                ),
            ]
        )
        await session.flush()

        workspace = await SceneWorkspaceService(session).get_workspace(
            project_id=project.id, scene_id=scene.id, actor=user
        )
        rows = {str(row["node_run_id"]): row for row in workspace["trace"][str(shot.id)]}
        assert rows[str(unknown_run.id)]["operation_outcome_unknown"] is True
        assert rows[str(settled_run.id)]["operation_outcome_unknown"] is False

        workbench = await ShotWorkbenchService(session).get_workbench(
            project_id=project.id, shot_id=shot.id, actor=user
        )
        workbench_rows = {
            str(row["node_run_id"]): row for row in workbench["trace"]
        }
        assert workbench_rows[str(unknown_run.id)]["operation_outcome_unknown"] is True
        assert workbench_rows[str(settled_run.id)]["operation_outcome_unknown"] is False
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]


async def test_scene_workspace_snapshot_is_scene_scoped() -> None:
    engine, session = await _make_env()
    try:
        user, project, episode, scene, shot = await _seed(session)
        await _add_node_run(session, project_id=project.id, shot_id=shot.id, user=user)
        artifact = Artifact(
            project_id=project.id,
            artifact_type="image",
            object_key=f"tmp/{uuid4().hex}.png",
            content_hash=uuid4().hex * 2,
            mime_type="image/png",
        )
        session.add(artifact)
        await session.flush()
        session.add(
            ShotReferenceBinding(
                project_id=project.id,
                shot_id=shot.id,
                stage="both",
                artifact_id=artifact.id,
                resolution_mode="direct_artifact",
                purpose="identity",
                label="@林墨",
                created_by=user.id,
            )
        )
        await session.flush()

        ws = await SceneWorkspaceService(session).get_workspace(
            project_id=project.id, scene_id=scene.id, actor=user
        )
        assert ws["scene"]["location_name"] == "Studio"
        assert len(ws["shots"]) == 1
        assert ws["shots"][0]["image_prompt"] == "close up"
        assert str(shot.id) in ws["trace"]
        assert ws["trace"][str(shot.id)][0]["node_key"] == "keyframe"
        refs = ws["references"][str(shot.id)]
        assert refs[0]["purpose"] == "identity"
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]


async def test_shot_workbench_snapshot_aggregates_and_warns_old_version() -> None:
    engine, session = await _make_env()
    try:
        user, project, episode, scene, shot = await _seed(session)
        artifact = Artifact(
            project_id=project.id,
            artifact_type="image",
            object_key=f"tmp/{uuid4().hex}.png",
            content_hash=uuid4().hex * 2,
            mime_type="image/png",
        )
        session.add(artifact)
        await session.flush()
        shot.formal_keyframe_artifact_id = artifact.id
        # asset with v1 formal, binding pinned to v1, then a v2 becomes current
        asset = Asset(
            project_id=project.id,
            kind="character",
            name="林墨",
            description="",
            status="active",
            version=2,
        )
        session.add(asset)
        await session.flush()
        v1 = AssetVersion(
            project_id=project.id,
            asset_id=asset.id,
            version_number=1,
            kind="character",
            name="林墨",
            description="",
            status="historical",
            created_by=user.id,
        )
        v2 = AssetVersion(
            project_id=project.id,
            asset_id=asset.id,
            version_number=2,
            kind="character",
            name="林墨·成年",
            description="",
            status="formal",
            created_by=user.id,
        )
        session.add_all([v1, v2])
        await session.flush()
        asset.current_version_id = v2.id
        session.add(
            ShotReferenceBinding(
                project_id=project.id,
                shot_id=shot.id,
                stage="both",
                asset_id=asset.id,
                asset_version_id=v1.id,
                resolution_mode="pinned_version",
                purpose="identity",
                label="@林墨",
                created_by=user.id,
            )
        )
        await session.flush()

        wb = await ShotWorkbenchService(session).get_workbench(
            project_id=project.id, shot_id=shot.id, actor=user
        )
        assert wb["scene"]["location_name"] == "Studio"
        assert wb["formal_artifacts"]["keyframe"]["id"] == artifact.id
        assert wb["references"][0]["resolution_mode"] == "pinned_version"
        warnings = wb["old_version_warnings"]
        assert len(warnings) == 1
        assert warnings[0]["asset_name"] == "林墨"
        assert warnings[0]["current_version_number"] == 2
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]

async def test_scene_and_shot_render_the_same_node_run_identically() -> None:
    """B6: one NodeRun must not render differently between the two views."""
    engine, session = await _make_env()
    try:
        user, project, _episode, scene, shot = await _seed(session)
        run = await _add_node_run(
            session, project_id=project.id, shot_id=shot.id, user=user, status="failed"
        )
        run.error_code = "PROVIDER_FAILED"
        run.error_summary = "Agnes video HTTP 503; no task ID: Old private prompt fragment"
        session.add(
            ProviderOperation(
                node_run_id=run.id,
                attempt_no=1,
                purpose="primary",
                operation_kind="video.generate",
                actual_provider="agnes",
                actual_model="agnes-video-v2.0",
                request_fingerprint=uuid4().hex * 2,
                status="unknown_submission",
            )
        )
        await session.flush()

        workspace = await SceneWorkspaceService(session).get_workspace(
            project_id=project.id, scene_id=scene.id, actor=user
        )
        scene_rows = {str(row["node_run_id"]): row for row in workspace["trace"][str(shot.id)]}
        workbench = await ShotWorkbenchService(session).get_workbench(
            project_id=project.id, shot_id=shot.id, actor=user
        )
        shot_rows = {str(row["node_run_id"]): row for row in workbench["trace"]}

        assert scene_rows[str(run.id)] == shot_rows[str(run.id)]
        assert scene_rows[str(run.id)]["error_summary"] == "Agnes video HTTP 503; no task ID"
        assert "Old private prompt fragment" in run.error_summary
        assert scene_rows[str(run.id)]["operation_outcome_unknown"] is True
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]


async def test_scene_and_shot_trace_order_is_creation_then_attempt_not_completion() -> None:
    engine, session = await _make_env()
    try:
        user, project, _episode, scene, shot = await _seed(session)
        runs = [
            await _add_node_run(
                session, project_id=project.id, shot_id=shot.id, user=user,
                status="failed", attempt_no=attempt,
            )
            for attempt in (1, 2, 3)
        ]
        start = datetime(2026, 1, 1, tzinfo=UTC)
        # Insert order, completion order and creation order deliberately differ.
        runs[0].created_at = start + timedelta(seconds=1)
        runs[1].created_at = start
        runs[2].created_at = start + timedelta(seconds=1)
        for index, run in enumerate(runs):
            run.finished_at = start + timedelta(seconds=20 - index)
        await session.flush()
        scene_view = await SceneWorkspaceService(session).get_workspace(
            project_id=project.id, scene_id=scene.id, actor=user,
        )
        shot_view = await ShotWorkbenchService(session).get_workbench(
            project_id=project.id, shot_id=shot.id, actor=user,
        )
        expected = [runs[2].id, runs[0].id, runs[1].id]
        assert [row["node_run_id"] for row in scene_view["trace"][str(shot.id)]] == expected
        assert [row["node_run_id"] for row in shot_view["trace"]] == expected
    finally:
        await session.close()
        await engine.dispose()  # type: ignore[union-attr]
