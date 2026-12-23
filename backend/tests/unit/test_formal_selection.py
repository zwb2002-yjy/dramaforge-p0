"""P4-08 Keyframe formal selection tests (03 §38)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Shot
from app.execution.models import Artifact, NodeRun
from app.execution.shot_pipeline import (
    SHOT_PIPELINE_TEMPLATE_KEY,
    shot_pipeline_definition,
)
from app.production.formal_selection import (
    list_formal_candidates,
    require_formal_keyframe,
    set_formal_keyframe,
    set_formal_video,
)
from app.production.models import ProductionGraph
from app.production.service import GraphService
from app.shared.errors import ValidationAppError
from app.shared.security import hash_password
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.formal_fixture import approve_candidate


async def _seed(session: AsyncSession) -> tuple[Project, Shot, User]:
    user = User(
        email=f"formal-{uuid4().hex}@example.com",
        display_name="Formal",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = await ProjectService(session).create_project(
        work_type="serial_comic",
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        actor=user,
    )
    shot = Shot(
        project_id=project.id,
        scene_id=uuid4(),
        shot_number=1,
        version=1,
        visual_description="A test shot",
    )
    session.add(shot)
    await session.flush()
    return project, shot, user


async def _make_keyframe_artifact(
    session: AsyncSession,
    *,
    project: Project,
    shot_id,
    user: User,
    node_type: str = "keyframe",
    shot_scope: bool = True,
    run_status: str = "completed",
    artifact_type: str | None = None,
    snapshot_stage: str | None = None,
    attempt_no: int = 1,
) -> Artifact:
    graphs = GraphService(session)
    scope_type = "shot" if shot_scope else "episode"
    scope_entity_id = shot_id if shot_scope else uuid4()
    graph = await session.scalar(
        select(ProductionGraph).where(
            ProductionGraph.project_id == project.id,
            ProductionGraph.scope_type == scope_type,
            ProductionGraph.scope_entity_id == scope_entity_id,
        )
    )
    if graph is None:
        graph = await graphs.create_graph(
            project_id=project.id,
            scope_type=scope_type,
            scope_entity_id=scope_entity_id,
            template_key=SHOT_PIPELINE_TEMPLATE_KEY,
            created_by=user.id,
            definition=shot_pipeline_definition(shot_id=str(shot_id)),
        )
    assert graph.current_version_id is not None
    materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
    version = materialized.version
    if version.status == "draft":
        version = await graphs.publish(version_id=version.id, published_by=user.id)
    node = (
        materialized.nodes["keyframe"] if node_type == "keyframe" else materialized.nodes["video"]
    )
    initial_run_status = (
        "queued" if run_status in {"completed", "cached", "completed_after_cancel"} else run_status
    )
    run = NodeRun(
        project_id=project.id,
        graph_version_id=version.id,
        graph_node_id=node.id,
        idempotency_key=f"keyframe:{uuid4().hex}",
        input_hash="a" * 64,
        attempt_no=attempt_no,
        status=initial_run_status,
        input_snapshot={
            "shot_id": str(shot_id),
            "stage": snapshot_stage or ("image_keyframe" if node_type == "keyframe" else "video"),
        },
        created_by=user.id,
    )
    session.add(run)
    await session.flush()
    artifact = Artifact(
        project_id=project.id,
        artifact_type=artifact_type or ("video" if node_type == "video" else "image"),
        storage_state="available",
        object_key=f"obj/{uuid4().hex}",
        content_hash=uuid4().hex * 2,
        mime_type="image/png",
        byte_size=1,
        produced_by_run_id=run.id,
    )
    session.add(artifact)
    await session.flush()
    run.result_artifact_id = artifact.id
    run.status = run_status
    await session.flush()
    return artifact


@pytest.mark.asyncio
@pytest.mark.parametrize("video", [False, True])
async def test_archived_artifact_needs_its_exact_formal_promotion_receipt(session, video):
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(
        session, project=project, shot_id=shot.id, user=user,
        node_type="video" if video else "keyframe",
    )
    await approve_candidate(session, shot=shot, artifact=artifact, actor_id=user.id, video=video)
    producer = await session.get(NodeRun, artifact.produced_by_run_id)
    branch_id = str(uuid4())
    original = dict(producer.input_snapshot)
    producer.input_snapshot = {
        **original, "execution_branch": "experiment", "experiment_id": branch_id,
    }
    await session.flush()
    formal = set_formal_video if video else set_formal_keyframe

    async def assert_rejected() -> None:
        candidates = await list_formal_candidates(
            session, project_id=project.id, shot_ids=[shot.id],
        )
        assert candidates == {shot.id: []}
        with pytest.raises(ValidationAppError, match="not a (keyframe|video) result"):
            await formal(session, project_id=project.id, shot_id=shot.id, artifact_id=artifact.id)
        assert shot.version == 1

    await assert_rejected()
    if not video:
        # An existing Formal pointer remains a production fact during the cutover.
        shot.formal_keyframe_artifact_id = artifact.id
        existing = await require_formal_keyframe(session, project_id=project.id, shot_id=shot.id)
        assert existing == artifact
        shot.formal_keyframe_artifact_id = None

    promotion = NodeRun(
        project_id=project.id, graph_version_id=producer.graph_version_id,
        graph_node_id=producer.graph_node_id, attempt_no=producer.attempt_no + 1,
        idempotency_key=f"historical-promotion-{uuid4()}", input_hash="a" * 64,
        status="completed", result_artifact_id=artifact.id, reused_from_run_id=producer.id,
        created_by=user.id, input_snapshot={
            **original, "execution_branch": "formal", "adopted_from_experiment_id": branch_id,
            "adopted_candidate_run_id": str(uuid4()),
        },
    )
    session.add(promotion)
    await session.flush()
    await assert_rejected()
    promotion.input_snapshot = {
        **promotion.input_snapshot, "adopted_candidate_run_id": str(producer.id),
    }
    await session.flush()
    [candidate] = (await list_formal_candidates(
        session, project_id=project.id, shot_ids=[shot.id],
    ))[shot.id]
    assert candidate["artifact_id"] == artifact.id and candidate["node_run_id"] == promotion.id
    await formal(session, project_id=project.id, shot_id=shot.id, artifact_id=artifact.id)
    assert shot.version == 2 and artifact.produced_by_run_id == producer.id


@pytest.mark.asyncio
async def test_set_formal_keyframe_accepts_keyframe_artifact(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(session, project=project, shot_id=shot.id, user=user)
    await approve_candidate(session, shot=shot, artifact=artifact, actor_id=user.id)
    updated = await set_formal_keyframe(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        expected_shot_version=1,
    )
    assert updated.formal_keyframe_artifact_id == artifact.id
    assert updated.version == 2
    required = await require_formal_keyframe(
        session,
        project_id=project.id,
        shot_id=shot.id,
    )
    assert required.id == artifact.id


@pytest.mark.parametrize("video", [False, True])
@pytest.mark.parametrize(
    "verdict", [None, "demo_confirmed", "rejected", "stale", "deleted_evidence"]
)
async def test_internal_formal_writer_has_no_ungated_default(session, video, verdict):
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        node_type="video" if video else "keyframe",
    )
    if verdict is not None:
        decision = await approve_candidate(
            session,
            shot=shot,
            artifact=artifact,
            actor_id=user.id,
            video=video,
            verdict=("rejected" if verdict == "demo_confirmed" else
                     "approved" if verdict in {"stale", "deleted_evidence"} else verdict),
        )
        if verdict == "demo_confirmed":
            # This value exists only in historical evidence.
            decision.decision = "demo_confirmed"
            await session.flush()
        if verdict == "deleted_evidence":
            from datetime import UTC, datetime

            evidence = await session.get(Artifact, decision.review_artifact_id)
            evidence.deleted_at = datetime.now(UTC)
            await session.flush()
    if verdict == "stale":
        artifact.content_hash = "f" * 64
        await session.flush()
    writer = set_formal_video if video else set_formal_keyframe
    with pytest.raises(ValidationAppError) as blocked:
        await writer(session, project_id=project.id, shot_id=shot.id, artifact_id=artifact.id)
    assert blocked.value.details["code"] == "REVIEW_APPROVAL_REQUIRED"
    assert shot.version == 1
    assert shot.formal_video_artifact_id is None
    assert shot.formal_keyframe_artifact_id is None


@pytest.mark.asyncio
async def test_set_formal_keyframe_rejects_non_keyframe_artifact(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(
        session, project=project, shot_id=shot.id, user=user, node_type="video"
    )
    with pytest.raises(ValidationAppError, match="keyframe"):
        await set_formal_keyframe(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact.id,
        )


@pytest.mark.asyncio
async def test_require_formal_keyframe_fails_closed_without_one(session: AsyncSession) -> None:
    project, shot, _user = await _seed(session)
    with pytest.raises(ValidationAppError, match="formal keyframe"):
        await require_formal_keyframe(
            session,
            project_id=project.id,
            shot_id=shot.id,
        )


@pytest.mark.asyncio
async def test_set_formal_keyframe_rejects_stale_expected_version(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(session, project=project, shot_id=shot.id, user=user)
    with pytest.raises(ValidationAppError, match="concurrently") as caught:
        await set_formal_keyframe(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact.id,
            expected_shot_version=99,
        )
    assert caught.value.status_code == 409
    assert caught.value.code == "CONFLICT"


@pytest.mark.asyncio
async def test_set_formal_video_accepts_video_artifact(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(
        session, project=project, shot_id=shot.id, user=user, node_type="video"
    )
    await approve_candidate(session, shot=shot, artifact=artifact, actor_id=user.id, video=True)
    updated = await set_formal_video(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        expected_shot_version=1,
    )
    assert updated.formal_video_artifact_id == artifact.id
    assert updated.version == 2


@pytest.mark.asyncio
async def test_set_formal_video_rejects_keyframe_artifact(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    artifact = await _make_keyframe_artifact(
        session, project=project, shot_id=shot.id, user=user, node_type="keyframe"
    )
    with pytest.raises(ValidationAppError, match="video"):
        await set_formal_video(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact.id,
        )


@pytest.mark.asyncio
async def test_formal_selection_rejects_failed_running_wrong_type_and_stage(
    session: AsyncSession,
) -> None:
    project, shot, user = await _seed(session)
    failed = await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        run_status="failed",
    )
    running = await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        run_status="running",
        attempt_no=2,
    )
    wrong_type = await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        artifact_type="video",
        attempt_no=3,
    )
    wrong_stage = await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        snapshot_stage="video",
        attempt_no=4,
    )
    for artifact in (failed, running, wrong_type, wrong_stage):
        with pytest.raises(ValidationAppError, match="keyframe"):
            await set_formal_keyframe(
                session,
                project_id=project.id,
                shot_id=shot.id,
                artifact_id=artifact.id,
            )


@pytest.mark.asyncio
async def test_list_formal_candidates_returns_only_successful_real_artifacts(
    session: AsyncSession,
) -> None:
    project, shot, user = await _seed(session)
    accepted = await _make_keyframe_artifact(session, project=project, shot_id=shot.id, user=user)
    await _make_keyframe_artifact(
        session,
        project=project,
        shot_id=shot.id,
        user=user,
        run_status="failed",
        attempt_no=2,
    )
    candidates = await list_formal_candidates(
        session,
        project_id=project.id,
        shot_ids=[shot.id],
    )
    assert [row["artifact_id"] for row in candidates[shot.id]] == [accepted.id]
    assert candidates[shot.id][0]["stage"] == "image_keyframe"
