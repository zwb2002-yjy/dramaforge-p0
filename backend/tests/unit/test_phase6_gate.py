"""Phase 6 Gate tests (03 §59): drift annotation -> repair -> new formal, old in history."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Episode, Scene, Shot
from app.delivery.models import ReviewAnnotation
from app.execution.models import Artifact
from app.production.repair_service import RepairService
from app.shared.security import hash_password
from model_infra_fixture import seed_model_infra
from sqlalchemy.ext.asyncio import AsyncSession

from repair_fixture import approve_and_adopt


async def _seed(session: AsyncSession) -> tuple[Project, Shot, User]:
    user = User(
        email=f"gate6-{uuid4().hex}@example.com",
        display_name="Gate6",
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
    old_keyframe = Artifact(
        project_id=project.id,
        artifact_type="image",
        storage_state="stored",
        object_key=f"obj/{uuid4().hex}",
        content_hash="a" * 64,
        mime_type="image/png",
        byte_size=1,
    )
    old_video = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="stored",
        object_key=f"obj/{uuid4().hex}",
        content_hash="b" * 64,
        mime_type="video/mp4",
        byte_size=2,
    )
    session.add_all([old_keyframe, old_video])
    await session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="E1", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Gate 6 studio",
        time_of_day="day",
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        version=1,
        visual_description="Gate6 shot",
        image_prompt="keyframe prompt",
        video_prompt="video prompt",
        formal_keyframe_artifact_id=old_keyframe.id,
        formal_video_artifact_id=old_video.id,
    )
    session.add(shot)
    await session.flush()
    return project, shot, user


@pytest.mark.asyncio
async def test_phase6_gate_drift_repair_keeps_old_formal_in_history(session: AsyncSession) -> None:
    project, shot, user = await _seed(session)
    await seed_model_infra(session, project=project, user=user)
    old_keyframe_id = shot.formal_keyframe_artifact_id
    old_video_id = shot.formal_video_artifact_id

    # 1) mark 2.3-3.1s drift
    session.add(
        ReviewAnnotation(
            project_id=project.id,
            shot_id=shot.id,
            created_by=user.id,
            time_start=2.3,
            time_end=3.1,
            note="人物漂移",
            severity="warning",
            status="open",
        )
    )
    await session.flush()

    # 2) repair plan
    repair = RepairService(session)
    plan = await repair.build_repair_plan(project=project, shot_id=shot.id)
    assert plan.suggested_option == "regenerate_keyframe_then_video"
    assert plan.affected_nodes == ["keyframe", "video"]

    # 3) regenerate keyframe candidate (new keyframe NodeRun queued)
    request = await repair.create_repair(
        project=project,
        user=user,
        shot_id=shot.id,
        option="regenerate_keyframe_then_video",
        plan_hash=plan.plan_hash,
        request_key="gate6-repair",
    )
    preview = await repair.build_step_plan(
        project=project,
        user=user,
        shot_id=shot.id,
        repair_id=request.id,
    )
    assert preview.step_ordinal == 1
    _, _, keyframe_run = await repair.execute_step(
        project=project,
        user=user,
        shot_id=shot.id,
        repair_id=request.id,
        expected_step_ordinal=preview.step_ordinal,
        expected_plan_fingerprint=preview.plan.plan_fingerprint,
        expected_compiler_wire_fingerprint=(
            preview.compiler_contract_preview.wire_fingerprint
            if preview.compiler_contract_preview
            else None
        ),
        idempotency_key="gate6-kf",
    )
    assert keyframe_run.status == "queued"
    assert keyframe_run.input_snapshot["workbench_plan"]["stage"] == "image_keyframe"

    # 4) the exact generated candidate is reviewed and explicitly selected Formal.
    new_keyframe, _decision = await approve_and_adopt(
        session,
        project=project,
        shot=shot,
        user=user,
        run=keyframe_run,
    )
    repair_id = request.id
    assert keyframe_run.input_snapshot["workbench_plan"]["semantic_intent"][
        "repair_request_id"
    ] == str(repair_id)
    # 5) continue the same repair, not a second workflow bypassing its review gate.
    preview = await repair.build_step_plan(
        project=project,
        user=user,
        shot_id=shot.id,
        repair_id=repair_id,
    )
    assert preview.step_ordinal == 3
    _, _, video_run = await repair.execute_step(
        project=project,
        user=user,
        shot_id=shot.id,
        repair_id=repair_id,
        expected_step_ordinal=preview.step_ordinal,
        expected_plan_fingerprint=preview.plan.plan_fingerprint,
        expected_compiler_wire_fingerprint=(
            preview.compiler_contract_preview.wire_fingerprint
            if preview.compiler_contract_preview
            else None
        ),
        idempotency_key="gate6-video",
    )
    assert video_run.status == "queued"
    assert video_run.input_snapshot["workbench_plan"]["stage"] == "video"

    # 6) old formal results remain in history (artifacts still referenced)
    old_kf_row = await session.get(Artifact, old_keyframe_id)
    old_video_row = await session.get(Artifact, old_video_id)
    assert old_kf_row is not None
    assert old_video_row is not None
    # the shot advanced to the new keyframe while the old video artifact persists
    assert shot.formal_keyframe_artifact_id == new_keyframe.id
    assert shot.version >= 2
