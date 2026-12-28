"""The video stage runs from the shot's approved formal keyframe to a formal video (I8b)."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app.access.models import Workspace
from app.api.v1.projects import create_execution, create_execution_plan
from app.assets.source_use import SourceUseService
from app.config import clear_settings_cache
from app.contracts.production_commands import ExecutionBody, ExecutionPlanBody
from app.contracts.shot_reference import ShotReferenceIntent
from app.delivery.models import HumanReviewDecision
from app.director.story_media_sources import recheck_workbench_story_media_sources
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.product_path import execute_media_node_run
from app.production.formal_selection import set_formal_keyframe, set_formal_video
from app.production.models import ShotReferenceBinding
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.models import ProviderConnection
from app.shared.errors import ProviderTaskPendingError, ValidationAppError
from app.storage.minio_store import reset_object_store_for_tests
from cryptography.fernet import Fernet
from production_harness import (
    VIDEO_MODEL_ID,
    agnes_image_binding,
    agnes_video_binding,
    dispatch_keyframe,
    dispatch_stage,
    install_fake_agnes,
    seed_project,
    shared_asset_reference,
)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.project_media import select_project_media
from tests.formal_fixture import approve_candidate


@dataclass
class ReadyShot:
    project: object
    owner: object
    shot: object
    keyframe: Artifact
    store: object
    image_binding: object
    video_binding: object
    video_destination_id: UUID
    video_requests: list


async def _shot_with_formal_keyframe(
    session: AsyncSession, monkeypatch, *, video_states: list[dict] | None = None
) -> ReadyShot:
    """Produce one approved formal keyframe through the real production chain."""
    monkeypatch.setenv("BYOK_PRIMARY_KEY_VERSION", "v1")
    monkeypatch.setenv("BYOK_KEYRING", "v1:" + Fernet.generate_key().decode())
    # The 2.5 frame contract delivers references as short-lived public URLs.
    monkeypatch.setenv("REFERENCE_PUBLIC_BASE_URL", "https://media.example")
    clear_settings_cache()

    store = reset_object_store_for_tests()
    video_requests: list = []
    install_fake_agnes(
        monkeypatch,
        colors=["green"],
        video_requests=video_requests,
        video_states=video_states,
    )
    project, owner, shots = await seed_project(session, work_type="single_comic")
    shot = shots[0]
    image_binding = await agnes_image_binding(session, project=project, owner=owner)
    video_binding = await agnes_video_binding(
        session, project=project, owner=owner, connection_id=image_binding.connection_id
    )
    workspace = await session.get(Workspace, project.workspace_id)
    connection = await session.get(ProviderConnection, video_binding.connection_id)
    assert workspace is not None and connection is not None
    destination = await DestinationService(session, actor=owner, workspace=workspace).declare(
        binding_ref=str(video_binding.id),
        expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(video_binding, connection),
        processing_location="external",
        purposes=["video_generation", "reference_delivery"],
    )
    await select_project_media(session, project.id, image_binding)
    await select_project_media(session, project.id, video_binding)
    _, version, artifact, _shared_png = await shared_asset_reference(
        session, project=project, owner=owner, shots=[shot], store=store
    )
    await SourceUseService(session, actor=owner, project=project).declare(
        artifact_id=artifact.id,
        allowed_uses=["creation", "external_processing"],
        statement="Synthetic input for the keyframe and video fixture",
        request_key="shot-video-synthetic-source-use",
    )
    await session.commit()

    shot_binding = (
        await session.scalars(
            select(ShotReferenceBinding).where(ShotReferenceBinding.shot_id == shot.id)
        )
    ).one()
    _, keyframe_run = await dispatch_keyframe(
        session,
        project=project,
        shot=shot,
        binding_id=image_binding.id,
        user_id=owner.id,
        reference=ShotReferenceIntent(
            binding_id=shot_binding.id,
            purpose="identity",
            asset_version_id=version.id,
            artifact_id=artifact.id,
            mime_type="image/png",
        ),
    )
    await session.commit()
    keyframe_result = await execute_media_node_run(
        session, node_run_id=keyframe_run.id, store=store,
        check_workbench_story_sources=recheck_workbench_story_media_sources,
    )
    keyframe = await session.get(Artifact, keyframe_result.artifact_id)
    assert keyframe is not None
    await approve_candidate(session, shot=shot, artifact=keyframe, actor_id=owner.id)
    await set_formal_keyframe(
        session, project_id=project.id, shot_id=shot.id, artifact_id=keyframe.id
    )
    await session.commit()
    return ReadyShot(
        project=project,
        owner=owner,
        shot=shot,
        keyframe=keyframe,
        store=store,
        image_binding=image_binding,
        video_binding=video_binding,
        video_destination_id=destination.id,
        video_requests=video_requests,
    )


async def _dispatch_video(session: AsyncSession, ready: ReadyShot):
    plan, run = await dispatch_stage(
        session,
        project=ready.project,
        shot=ready.shot,
        binding_id=ready.video_binding.id,
        user_id=ready.owner.id,
        stage="video",
        # The frame contract needs the approved formal keyframe as first_frame.
        reference=ShotReferenceIntent(
            purpose="first_frame",
            artifact_id=ready.keyframe.id,
            mime_type="image/png",
        ),
    )
    await session.commit()
    return plan, run


def _creates(requests: list) -> list:
    return [
        request
        for request in requests
        if request.method == "POST" and request.url.path == "/v1/videos"
    ]


@pytest.mark.asyncio
async def test_new_workbench_send_fails_closed_without_story_source_authority(
    session: AsyncSession, monkeypatch,
) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    plan, run = await _dispatch_video(session, ready)
    assert plan.semantic_intent["scene_version"]
    with pytest.raises(ValidationAppError) as denied:
        await execute_media_node_run(session, node_run_id=run.id, store=ready.store)
    assert denied.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"
    assert not _creates(ready.video_requests)
    assert not await session.scalar(
        select(ProviderOperation.id).where(ProviderOperation.node_run_id == run.id)
    )


@pytest.mark.asyncio
async def test_video_stage_submits_the_formal_keyframe(session: AsyncSession, monkeypatch) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    plan, run = await _dispatch_video(session, ready)
    assert plan.stage == "video"
    assert plan.input_contract_id == "frame"
    assert plan.egress is not None
    assert not plan.egress.blockers, plan.egress.blockers
    assert plan.egress.destination_revision_id == ready.video_destination_id

    with pytest.raises(ProviderTaskPendingError):
        await execute_media_node_run(
            session, node_run_id=run.id, store=ready.store,
            check_workbench_story_sources=recheck_workbench_story_media_sources,
        )
    await session.commit()

    # Exactly one paid create, and it carries a signed reference to the keyframe.
    creates = _creates(ready.video_requests)
    assert len(creates) == 1
    payload = json.loads(creates[0].content)
    assert payload["model"] == VIDEO_MODEL_ID
    serialized = json.dumps(payload)
    assert "https://media.example/" in serialized
    keyframe_bytes = await ready.store.get_bytes(object_key=ready.keyframe.object_key)
    assert base64.b64encode(keyframe_bytes).decode() not in serialized

    # The remote task is observed, not re-created, and nothing is final yet.
    operations = list(
        await session.scalars(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
        )
    )
    assert len(operations) == 1
    assert operations[0].operation_kind == "video.generate"
    assert operations[0].provider_operation_id == "vid-1"
    await session.refresh(ready.shot)
    assert ready.shot.formal_video_artifact_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_after_submission", [False, True])
async def test_video_stage_completes_to_a_formal_video(
    session: AsyncSession, monkeypatch, rejected_after_submission: bool,
) -> None:
    ready = await _shot_with_formal_keyframe(
        session,
        monkeypatch,
        # The first attempt only defers; the first observation happens next call.
        video_states=[
            {"status": "succeeded", "url": "https://media.example/v.mp4", "progress": 1.0}
        ],
    )
    _, run = await _dispatch_video(session, ready)

    with pytest.raises(ProviderTaskPendingError):
        await execute_media_node_run(
            session, node_run_id=run.id, store=ready.store,
            check_workbench_story_sources=recheck_workbench_story_media_sources,
        )
    await session.commit()

    if rejected_after_submission:
        # An already submitted task is still the same task. A late decision
        # affects future creation, not readback of the original remote identity.
        await approve_candidate(
            session, shot=ready.shot, artifact=ready.keyframe, actor_id=ready.owner.id,
            verdict="rejected",
        )
        await session.commit()

    # The next observation is allowed once the deferred poll becomes due.
    stored_run = await session.get(NodeRun, run.id)
    assert stored_run is not None
    stored_run.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.commit()

    result = await execute_media_node_run(session, node_run_id=run.id, store=ready.store)
    await session.commit()
    assert result.artifact_id is not None
    video = await session.get(Artifact, result.artifact_id)
    assert video is not None
    assert video.mime_type == "video/mp4"
    assert video.produced_by_run_id == run.id

    # One create for the whole task; the completion came from polling.
    assert len(_creates(ready.video_requests)) == 1
    polls = [
        request
        for request in ready.video_requests
        if request.method == "GET" and request.url.path == "/agnesapi"
    ]
    assert len(polls) == 1

    await approve_candidate(
        session, shot=ready.shot, artifact=video, actor_id=ready.owner.id, video=True
    )
    await set_formal_video(
        session, project_id=ready.project.id, shot_id=ready.shot.id, artifact_id=video.id
    )
    await session.commit()

    await session.refresh(ready.shot)
    assert ready.shot.formal_video_artifact_id == video.id


@pytest.mark.parametrize("reference_origin", ["", "http://localhost:8091", "https://[malformed"])
async def test_missing_public_reference_origin_blocks_only_reference_video_before_queueing(
    session: AsyncSession, monkeypatch, reference_origin: str,
) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    body = ExecutionPlanBody(
        stage="video", mode_id="first_frame", prompt=ready.shot.video_prompt,
        requested_binding_id=ready.video_binding.id, expected_shot_version=ready.shot.version,
    )
    args = (ready.project.id, ready.shot.id)
    actor = (ready.owner, session, None)
    initial = await create_execution_plan(*args, body, *actor)
    proof = initial.compiler_contract_preview
    assert proof is not None and proof.wire_fingerprint is not None
    monkeypatch.setenv("REFERENCE_PUBLIC_BASE_URL", reference_origin)
    clear_settings_cache()

    preview = await create_execution_plan(*args, body, *actor)
    blocked = preview.compiler_contract_preview
    assert blocked is not None and blocked.readiness == "blocked"
    assert blocked.errors == ["REFERENCE_DELIVERY_NOT_CONFIGURED"]
    assert blocked.wire_fingerprint is None

    command = ExecutionBody(**body.model_dump(), plan_fingerprint=initial.plan_fingerprint,
                            compiler_wire_fingerprint=proof.wire_fingerprint)
    with pytest.raises(ValidationAppError):
        await create_execution(*args, command, *actor, idempotency_key="missing-reference-origin")
    assert not await session.scalar(
        select(NodeRun.id).where(NodeRun.idempotency_key == "missing-reference-origin")
    )
    assert not _creates(ready.video_requests)

    text_body = body.model_copy(update={"mode_id": "text_to_video"})
    text = await create_execution_plan(*args, text_body, *actor)
    assert text.compiler_contract_preview is not None
    assert text.compiler_contract_preview.readiness == "contract_validated"


@pytest.mark.parametrize("boundary", ["preview", "confirm", "first_worker_send"])
async def test_latest_rejection_blocks_only_new_consumption_of_a_formal_first_frame(
    session: AsyncSession, monkeypatch, boundary: str,
) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    project_id, shot_id = ready.project.id, ready.shot.id
    plan_body = ExecutionPlanBody(
        stage="video", mode_id="image_to_video", prompt=ready.shot.video_prompt,
        semantic_intent={"intent": "shot_keyframe"}, requested_binding_id=ready.video_binding.id,
        expected_shot_version=ready.shot.version,
        references=[ShotReferenceIntent(
            purpose="first_frame", artifact_id=ready.keyframe.id, mime_type="image/png",
        )],
    )
    # The same ordinary HTTP contract works before the owner records a rejection.
    preview = await create_execution_plan(
        project_id, shot_id, plan_body, ready.owner, session, None,
    )
    proof = preview.compiler_contract_preview
    assert proof is not None and proof.readiness == "contract_validated"
    assert preview.plan.egress and not preview.plan.egress.blockers
    request = ExecutionBody(
        **plan_body.model_dump(), plan_fingerprint=preview.plan_fingerprint,
        compiler_wire_fingerprint=proof.wire_fingerprint,
    )
    queued = (
        await create_execution(
            project_id, shot_id, request, ready.owner, session, None, "old-video",
        )
        if boundary == "first_worker_send" else None
    )

    await approve_candidate(
        session, shot=ready.shot, artifact=ready.keyframe, actor_id=ready.owner.id,
        verdict="rejected",
    )
    await session.commit()
    before_runs = set(await session.scalars(select(NodeRun.id)))
    before_ops = set(await session.scalars(select(ProviderOperation.id)))
    if queued is not None:
        # Only the new send is blocked. The original accepted receipt still reads back.
        renewed = await create_execution(
            project_id, shot_id, request, ready.owner, session, None, "old-video",
        )
        assert renewed == queued
    assert not ready.video_requests

    with pytest.raises(ValidationAppError) as blocked:
        if boundary == "preview":
            await create_execution_plan(project_id, shot_id, plan_body, ready.owner, session, None)
        elif boundary == "confirm":
            await create_execution(project_id, shot_id, request, ready.owner, session, None, "new")
        else:
            assert queued is not None
            await execute_media_node_run(
                session, node_run_id=queued.node_run_id, store=ready.store,
                check_workbench_story_sources=recheck_workbench_story_media_sources,
            )
    assert blocked.value.details["reason"] == "REVIEW_DECISION_REJECTED"
    assert not _creates(ready.video_requests)
    assert set(await session.scalars(select(NodeRun.id))) == before_runs
    assert set(await session.scalars(select(ProviderOperation.id))) == before_ops
    await session.refresh(ready.shot)
    assert ready.shot.formal_keyframe_artifact_id == ready.keyframe.id


async def test_historical_formal_without_a_recorded_rejection_keeps_existing_compatibility(
    session: AsyncSession, monkeypatch,
) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    # Synthetic legacy data predating the human review rows, not a production mutation.
    await session.execute(
        delete(HumanReviewDecision).where(HumanReviewDecision.artifact_id == ready.keyframe.id)
    )
    await session.commit()
    _, queued = await _dispatch_video(session, ready)
    with pytest.raises(ProviderTaskPendingError):
        await execute_media_node_run(
            session, node_run_id=queued.id, store=ready.store,
            check_workbench_story_sources=recheck_workbench_story_media_sources,
        )
    assert len(_creates(ready.video_requests)) == 1


async def test_a_new_explicit_approval_supersedes_the_rejection_for_future_use(
    session: AsyncSession, monkeypatch,
) -> None:
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    rejected = await approve_candidate(
        session, shot=ready.shot, artifact=ready.keyframe, actor_id=ready.owner.id,
        verdict="rejected",
    )
    await session.commit()
    approved = await approve_candidate(
        session, shot=ready.shot, artifact=ready.keyframe, actor_id=ready.owner.id,
    )
    assert approved.supersedes_id == rejected.id
    await session.commit()

    _, queued = await _dispatch_video(session, ready)
    with pytest.raises(ProviderTaskPendingError):
        await execute_media_node_run(
            session, node_run_id=queued.id, store=ready.store,
            check_workbench_story_sources=recheck_workbench_story_media_sources,
        )
    assert len(_creates(ready.video_requests)) == 1
