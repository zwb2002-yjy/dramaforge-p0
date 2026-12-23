"""Human review decisions and the production admission they authorize."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Literal, cast
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.contracts.egress_preview import EgressPreview, PayloadSummary, SourceEligibility
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_film import CompleteFilmGenerationFacts
from app.delivery.models import HumanReviewDecision
from app.director.agent_sources import AgentSourceBasis
from app.director.assistant_models import DirectorThread
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmPlanInput,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_media_sources import recheck_workbench_story_media_sources
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.film_port import FilmProduction, require_film_first_frame
from app.production.final_film import _assert_planned_formal_selections
from app.production.formal_selection import set_formal_keyframe, set_formal_video
from app.production.models import ProductionGraph
from app.production.planned_selection import PlannedTechnicalSelection, observe_planned_selection
from app.production.review_gate import (
    evaluate_artifact_admission,
    record_human_decision,
    subject_fingerprint,
)
from app.production.service import GraphService
from app.shared.enums import ProjectStage
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.security import hash_password
from app.workbench.shot_service import ShotDesignService
from app.workers.complete_film import execute_complete_film_step
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _env(session: AsyncSession) -> tuple[User, Project, Shot]:
    user = User(
        email=f"review-{uuid4().hex[:8]}@example.com",
        display_name="Reviewer",
        password_hash=hash_password("password123"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:6]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:6]}",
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
    episode = Episode(project_id=project.id, episode_number=1, title="E", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Room",
        time_of_day="day",
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        shot_type="medium",
        camera_move="static",
        visual_description="A waits",
        dialogue="",
        status="draft",
        sort_order=1,
    )
    session.add(shot)
    await session.flush()
    return user, project, shot


async def _artifact(
    session: AsyncSession, *, project_id: UUID, artifact_type: str = "image", hash_seed: str = "a"
) -> Artifact:
    artifact = Artifact(
        project_id=project_id,
        artifact_type=artifact_type,
        storage_state="available",
        object_key=f"obj/{uuid4().hex}.bin",
        content_hash=(hash_seed * 64)[:64],
        mime_type="image/png" if artifact_type == "image" else "video/mp4",
        byte_size=8,
    )
    session.add(artifact)
    await session.flush()
    return artifact


async def _review_run(
    session: AsyncSession,
    *,
    project_id: UUID,
    shot_id: UUID,
    created_by: UUID,
    node_key: str = "identity_review",
    status: str = "needs_human",
    upstream_artifact_id: UUID | None = None,
    review_artifact_id: UUID | None = None,
) -> NodeRun:
    # One graph per (project, shot) scope, and one node per key inside a version,
    # are real constraints: reuse the shot's graph and node when they exist.
    graph = await session.scalar(
        select(ProductionGraph).where(
            ProductionGraph.project_id == project_id,
            ProductionGraph.scope_type == "shot",
            ProductionGraph.scope_entity_id == shot_id,
        )
    )
    if graph is None:
        graph = await GraphService(session).create_graph(
            project_id=project_id,
            scope_type="shot",
            scope_entity_id=shot_id,
            template_key=f"review-{uuid4().hex[:8]}",
            created_by=created_by,
            definition={},
        )
    node = await session.scalar(
        select(GraphNode).where(
            GraphNode.graph_version_id == graph.current_version_id,
            GraphNode.node_key == node_key,
        )
    )
    if node is None:
        node = GraphNode(
            graph_version_id=graph.current_version_id,
            node_key=node_key,
            node_type=node_key,
            display_name=node_key,
            cacheable=False,
        )
        session.add(node)
        await session.flush()
    previous_attempt = await session.scalar(
        select(func.max(NodeRun.attempt_no)).where(NodeRun.graph_node_id == node.id)
    )
    run = NodeRun(
        project_id=project_id,
        graph_version_id=graph.current_version_id,
        graph_node_id=node.id,
        attempt_no=int(previous_attempt or 0) + 1,
        idempotency_key=f"review-{uuid4().hex}",
        input_hash=uuid4().hex * 2,
        input_snapshot={
            "shot_id": str(shot_id),
            "node_key": node_key,
            **(
                {"upstream_artifact_id": str(upstream_artifact_id)}
                if upstream_artifact_id is not None
                else {}
            ),
        },
        output_summary={"status": status},
        status="completed",
        result_artifact_id=review_artifact_id,
        created_by=created_by,
    )
    session.add(run)
    await session.flush()
    return run


async def _count(session: AsyncSession, model: type) -> int:
    return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


@dataclass(frozen=True)
class _PlannedSelectionFixture:
    actor: User
    project: Project
    shot: Shot
    run: DirectorMasterRun
    plan: DirectorMasterRunPlan
    proposal_id: UUID
    candidate: NodeRun
    artifact: Artifact
    review: NodeRun
    evidence: Artifact
    origin: PlannedExecution
    adoption_key: str
    receipts: dict[str, dict[str, object]]

    async def approve(self, session: AsyncSession) -> None:
        result = await ProposalService(session, actor=self.actor).partial_apply(
            project=self.project, proposal_id=self.proposal_id,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=self.plan.decision_ref, decision="accepted",
            )]),
        )
        assert not result.failed and result.accepted == [self.plan.decision_ref]
        assert self.run.control_epoch == self.origin.control_epoch

    async def observe(self, session: AsyncSession) -> PlannedTechnicalSelection:
        evidence = await observe_planned_selection(
            session, scope=self.origin.model_copy(update={"command_key": self.adoption_key}),
            origin=self.origin, shot_id=self.shot.id, input_shot_version=self.shot.version,
            candidate_node_run_id=self.candidate.id, stage="image_keyframe",
        )
        assert evidence is not None
        return evidence

    async def adopt(self, session: AsyncSession) -> dict[str, object] | None:
        return await execute_complete_film_step(
            session, actor=self.actor, project=self.project, plan=self.plan,
            control_epoch=self.origin.control_epoch, step_key="adopt_media", episode_number=1,
            generation_key="opening", receipts=self.receipts, command_key=self.adoption_key,
        )

    async def decide(
        self, session: AsyncSession, decision: Literal["approved", "rejected"],
    ) -> HumanReviewDecision:
        return await record_human_decision(
            session, project_id=self.project.id, shot_id=self.shot.id,
            artifact_id=self.artifact.id, review_node_run_id=self.review.id,
            review_kind="identity", decision=decision, reason="核对原候选及审片证据。",
            actor_id=self.actor.id, shot_version=self.shot.version, request_key=f"review-{uuid4()}",
        )


@pytest.fixture
async def planned_selection_fixture(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> _PlannedSelectionFixture:
    actor, project, shot = await _env(session)
    project.work_type = "single_comic"
    project.planned_episode_count = 1
    markdown = "# Episode 1 — Room\n## Scene 1 — Room / day\n### Shot 1 — medium\nVisual: A waits"
    portrait_video = getattr(request, "param", None) == "portrait_video"
    dimensions = (720, 1280) if portrait_video else (1280, 720)
    if portrait_video:
        project.aspect_ratio = "9:16"
        shot.duration_seconds = Decimal("5")
        shot.video_prompt = "Camera follows A toward the door"
        markdown += "\nDuration: 5"
    session.add(ScriptDocument(
        project_id=project.id, imported_by=actor.id, filename="room.md", raw_text=markdown,
        content_hash=sha256(markdown.encode()).hexdigest(),
    ))
    thread = DirectorThread(
        project_id=project.id, scope_type="project", scope_entity_id=project.id,
        title="成片证据测试", created_by=actor.id,
    )
    session.add(thread)
    await session.flush()
    turn = DirectorTurn(
        project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
        thread_id=thread.id, scope_type="project", scope_entity_id=project.id,
        turn_kind="agent", status="thinking", request_key=f"fixture-{uuid4()}",
        context_hash="c" * 64,
    )
    session.add(turn)
    await session.flush()
    service = MasterRunService(session, actor=actor, project=project)
    run = await service.create_for_origin_turn(turn_id=turn.id, goal="交付一段静态画面")
    binding = uuid4()

    async def frozen_compiler_result(*args, **kwargs) -> CompleteFilmGenerationFacts:
        # Synthetic upstream compiler result. Plan Apply and all adoption gates below are real.
        return CompleteFilmGenerationFacts(
            model_id="fixture/image", model_revision="1", binding_id=binding,
            connection_revision_id=None, credential_revision_id=None, manifest_hash="d" * 64,
            wire_fingerprint="e" * 64, effective_prompt="A waits",
            output_aspect_ratio=project.aspect_ratio,
            output_size=f"{dimensions[0]}x{dimensions[1]}", egress=EgressPreview(
                mode="fixture", policy_revision=1, policy_revision_id=None,
                actual_processing_location="local", destination_revision_id=None,
                destination_host=None, purpose="image_generation", required_purposes=[],
                payload_summary=PayloadSummary(), blockers=[], source_eligibility=SourceEligibility(
                    allowed=True, status="no_source_inputs", eligibility_fingerprint="5" * 64,
                ),
            ),
        )

    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_generation", frozen_compiler_result,
    )
    plan, proposal_id = await service.propose_complete_film(
        turn, film=CompleteFilmPlanInput.model_validate({
            "title": "Room", "episodes": [{
                "episode_number": 1, "title": "Room", "story_markdown": markdown,
                "clips": [{"source": {"kind": "generated_media", "generation_key": "opening"},
                           "duration_seconds": 3}],
                "generations": [{
                    "key": "opening", "shot_id": str(shot.id),
                    "selection_rule": "approved_plan_technical_selection_v1",
                    "execution": {"stage": "image_keyframe", "prompt": "A waits",
                                  "mode_id": "text_to_image", "requested_binding_id": str(binding),
                                  "expected_shot_version": shot.version,
                                  "plan_fingerprint": "f" * 64,
                                  "compiler_wire_fingerprint": "e" * 64},
                }],
            }],
        }), source_basis=AgentSourceBasis(),
    )
    # A committed provider receipt is the fixture input to adoption. No generation runs here.
    origin = PlannedExecution(
        project_id=project.id, workspace_id=project.workspace_id, actor_id=actor.id,
        master_run_id=run.id, plan_id=plan.id, plan_revision=plan.revision,
        plan_hash=plan.plan_hash,
        control_epoch=run.control_epoch + 1, project_version=project.version,
        command_key=f"flow:{uuid4()}:1",
    )
    artifact = await _artifact(session, project_id=project.id)
    artifact.width, artifact.height = dimensions
    candidate = await _review_run(
        session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
        node_key="keyframe", status="passed", review_artifact_id=artifact.id,
    )
    candidate.input_snapshot = {
        **candidate.input_snapshot, "stage": "image_keyframe",
        "planned_execution": origin.model_dump(mode="json"),
        "workbench_plan": {"expected_shot_version": shot.version},
    }
    artifact.produced_by_run_id = candidate.id
    session.add(ProviderOperation(
        node_run_id=candidate.id, operation_kind="keyframe.generate", purpose="primary",
        actual_provider="fixture", actual_model="image", provider_operation_id="fixture-original",
        request_fingerprint="f" * 64, status="succeeded",
    ))
    evidence = await _artifact(session, project_id=project.id,
                               artifact_type="document", hash_seed="b")
    evidence.mime_type = "application/json"
    review = await _review_run(
        session, project_id=project.id, shot_id=shot.id, created_by=actor.id, status="passed",
        upstream_artifact_id=artifact.id, review_artifact_id=evidence.id,
    )
    review.input_snapshot = {**review.input_snapshot, "upstream_node_run_id": str(candidate.id)}
    evidence.produced_by_run_id = review.id
    await session.flush()
    carried = cast(dict[str, dict[str, dict[str, object]]], plan.plan_data["carried_receipts"])
    story = cast(dict[str, dict[str, object]], carried[STORY_FLOW_KEY]["apply_story"]["episodes"])
    return _PlannedSelectionFixture(
        actor, project, shot, run, plan, proposal_id, candidate, artifact, review, evidence, origin,
        f"flow:{uuid4()}:1", {"apply_story": story["1"], "generate_media": {
            "node_run_id": str(candidate.id), "stage": "image_keyframe", "shot_id": str(shot.id),
            "input_shot_version": shot.version, "plan_fingerprint": "f" * 64,
            "execution": origin.model_dump(mode="json"),
        }},
    )


async def _generation_records(session: AsyncSession) -> tuple[list[UUID], list[tuple[object, ...]]]:
    runs = list(await session.scalars(select(NodeRun.id).order_by(NodeRun.id)))
    operations = await session.execute(select(
        ProviderOperation.id, ProviderOperation.node_run_id, ProviderOperation.status,
        ProviderOperation.provider_operation_id, ProviderOperation.request_fingerprint,
    ).order_by(ProviderOperation.id))
    return runs, [tuple(row) for row in operations]


async def test_planned_selection_keeps_exact_candidate_and_machine_evidence(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture,
) -> None:
    fixture = planned_selection_fixture
    await fixture.approve(session)
    before = await _generation_records(session)
    version = fixture.shot.version
    proof = await fixture.observe(session)
    assert proof.selection_origin == "technical" and proof.quality_review == "unverified"
    assert proof.execution.plan_hash == fixture.plan.plan_hash
    assert proof.candidate_node_run_id == fixture.candidate.id
    assert (proof.artifact_id, proof.artifact_hash) == (
        fixture.artifact.id, fixture.artifact.content_hash,
    )
    assert (proof.review_node_run_id, proof.review_evidence_hash) == (
        fixture.review.id, fixture.evidence.content_hash,
    )
    assert fixture.shot.formal_keyframe_artifact_id is None
    result = await fixture.adopt(session)
    assert result is not None and result["technical_selection"] == proof.model_dump(mode="json")
    await session.refresh(fixture.shot)
    assert fixture.shot.formal_keyframe_artifact_id == fixture.artifact.id
    assert fixture.shot.version == version + 1
    assert await _count(session, HumanReviewDecision) == 0
    assert await _generation_records(session) == before


@pytest.mark.parametrize(
    "condition", ["not_confirmed", "old_epoch", "human_rejected", "shot_changed"],
)
async def test_planned_selection_refuses_fenced_or_rejected_candidate(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture, condition: str,
) -> None:
    fixture = planned_selection_fixture
    if condition != "not_confirmed":
        await fixture.approve(session)
    if condition == "old_epoch":
        service = MasterRunService(session, actor=fixture.actor, project=fixture.project)
        await service.control(
            run_id=fixture.run.id, operation="pause", expected_revision=fixture.run.revision,
        )
        await service.control(
            run_id=fixture.run.id, operation="resume", expected_revision=fixture.run.revision,
        )
        assert fixture.run.control_epoch > fixture.origin.control_epoch
    elif condition == "human_rejected":
        decision = await fixture.decide(session, "rejected")
        assert decision.artifact_id == fixture.artifact.id
    elif condition == "shot_changed":
        await ShotDesignService(
            session, save_effects_factory=DirectorTurnService,
        ).update_shot_design(
            project_id=fixture.project.id, shot_id=fixture.shot.id, actor=fixture.actor,
            expected_version=fixture.shot.version, image_prompt="A moves toward the door",
        )
    before = await _generation_records(session)
    version = fixture.shot.version
    with pytest.raises(ConflictError) as refused:
        await fixture.adopt(session)
    if condition == "shot_changed":
        assert refused.value.details["code"] == "COMPLETE_FILM_INPUT_CHANGED"
    elif condition == "human_rejected":
        assert refused.value.details["reason"] == "REVIEW_DECISION_REJECTED"
        assert refused.value.details["review_target"]["artifact_id"] == str(fixture.artifact.id)
    else:
        assert refused.value.details["code"] == "PLANNED_EXECUTION_STALE"
    await session.refresh(fixture.shot)
    assert fixture.shot.formal_keyframe_artifact_id is None
    assert fixture.shot.version == version
    assert await _generation_records(session) == before


@pytest.mark.parametrize("condition", ["different_artifact", "replaced_evidence"])
async def test_planned_selection_revalidates_proof_before_formal_write(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture, condition: str,
) -> None:
    fixture = planned_selection_fixture
    await fixture.approve(session)
    proof = await fixture.observe(session)
    candidate_id = fixture.artifact.id
    if condition == "different_artifact":
        other = await _artifact(session, project_id=fixture.project.id, hash_seed="1")
        producer = await _review_run(
            session, project_id=fixture.project.id, shot_id=fixture.shot.id,
            created_by=fixture.actor.id, node_key="keyframe", review_artifact_id=other.id,
        )
        other.produced_by_run_id = producer.id
        candidate_id = other.id
    else:
        replacement = await _artifact(
            session, project_id=fixture.project.id, artifact_type="document", hash_seed="2",
        )
        replacement.mime_type = "application/json"
        replacement.produced_by_run_id = fixture.review.id
        fixture.review.result_artifact_id = replacement.id
    await session.flush()
    before = await _generation_records(session)
    version = fixture.shot.version
    with pytest.raises((ValidationAppError, ConflictError)) as refused:
        await set_formal_keyframe(
            session, project_id=fixture.project.id, shot_id=fixture.shot.id,
            artifact_id=candidate_id, expected_shot_version=version, technical_selection=proof,
        )
    if condition == "different_artifact":
        assert isinstance(refused.value, ValidationAppError)
        assert "计划选用证据" in str(refused.value)
    else:
        assert refused.value.details["reason"] == "TECHNICAL_SELECTION_EVIDENCE_CHANGED"
    await session.refresh(fixture.shot)
    assert fixture.shot.formal_keyframe_artifact_id is None
    assert fixture.shot.version == version
    assert await _generation_records(session) == before


async def test_planned_selection_human_approval_continues_same_waiting_candidate(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture,
) -> None:
    fixture = planned_selection_fixture
    await fixture.approve(session)
    fixture.review.output_summary = {"status": "needs_human", "human_review_required": True}
    await session.flush()
    before = await _generation_records(session)
    version = fixture.shot.version
    with pytest.raises(ConflictError) as waiting:
        await fixture.adopt(session)
    assert waiting.value.details["review_target"] == {
        "shot_id": str(fixture.shot.id), "artifact_id": str(fixture.artifact.id),
        "stage": "image_keyframe", "review_node_run_id": str(fixture.review.id),
        "reason": "MACHINE_EVIDENCE_REQUIRES_HUMAN",
    }
    assert fixture.shot.formal_keyframe_artifact_id is None and fixture.shot.version == version
    decision = await fixture.decide(session, "approved")
    result = await fixture.adopt(session)
    assert result is not None
    assert result["selection_origin"] == "human_approved"
    assert result["human_review_decision_id"] == str(decision.id)
    assert result["node_run_id"] == str(fixture.candidate.id)
    assert result["artifact_id"] == str(fixture.artifact.id)
    await session.refresh(fixture.shot)
    assert fixture.shot.formal_keyframe_artifact_id == fixture.artifact.id
    assert fixture.shot.version == version + 1
    assert await _count(session, HumanReviewDecision) == 1
    assert await _generation_records(session) == before


@pytest.mark.parametrize("include_still,retained_frame", [(False, False), (True, True)])
async def test_planned_first_frame_and_video_validate_the_two_formal_versions(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture,
    include_still: bool, retained_frame: bool,
) -> None:
    fixture = planned_selection_fixture
    await fixture.approve(session)
    frame = await fixture.observe(session)
    await fixture.adopt(session)
    assert fixture.shot.version == frame.input_shot_version + 1
    if retained_frame:
        # Simulate a later approved Story baseline that retained this same keyframe.
        fixture.shot.version += 1
        await session.flush()
    video_input_version = fixture.shot.version

    video = await _artifact(session, project_id=fixture.project.id, artifact_type="video",
                             hash_seed="d")
    video.width, video.height, video.duration_seconds = 1280, 720, Decimal("3")
    candidate = await _review_run(
        session, project_id=fixture.project.id, shot_id=fixture.shot.id,
        created_by=fixture.actor.id, node_key="video", review_artifact_id=video.id,
    )
    video.produced_by_run_id = candidate.id
    origin = fixture.origin.model_copy(update={"command_key": f"flow:{uuid4()}:1"})
    reference = {
        "artifact_id": str(frame.artifact_id), "fingerprint": frame.artifact_hash,
        "mime_type": fixture.artifact.mime_type, "role": "first_frame",
        "purpose": "first_frame", "delivery": "exact",
    }
    workbench = {
        "expected_shot_version": video_input_version, "ui_mode_id": "first_frame",
        "mode_id": "provider-i2v-contract", "planned_references": [reference],
    }
    candidate.input_snapshot = {
        **candidate.input_snapshot, "stage": "video", "workbench_plan": workbench,
        "planned_execution": origin.model_dump(mode="json"),
    }
    session.add(ProviderOperation(
        node_run_id=candidate.id, operation_kind="video.generate", purpose="primary",
        actual_provider="fixture", actual_model="video", provider_operation_id="fixture-i2v",
        request_fingerprint="f" * 64, status="succeeded",
    ))
    video_review_evidence = await _artifact(
        session, project_id=fixture.project.id, artifact_type="document", hash_seed="e",
    )
    video_review_evidence.mime_type = "application/json"
    review = await _review_run(
        session, project_id=fixture.project.id, shot_id=fixture.shot.id,
        created_by=fixture.actor.id, node_key="video_drift_review", status="passed",
        upstream_artifact_id=video.id, review_artifact_id=video_review_evidence.id,
    )
    review.input_snapshot = {**review.input_snapshot, "upstream_node_run_id": str(candidate.id)}
    video_review_evidence.produced_by_run_id = review.id
    await session.flush()
    proof = await observe_planned_selection(
        session, scope=origin.model_copy(update={"command_key": f"flow:{uuid4()}:1"}),
        origin=origin,
        shot_id=fixture.shot.id, input_shot_version=video_input_version,
        candidate_node_run_id=candidate.id, stage="video",
    )
    assert proof is not None
    await set_formal_video(
        session, project_id=fixture.project.id, shot_id=fixture.shot.id,
        artifact_id=video.id, expected_shot_version=video_input_version, technical_selection=proof,
    )
    await session.flush()
    before = await _generation_records(session)
    clips = [{"source": {"kind": "shot_formal", "shot_id": str(fixture.shot.id),
                          "artifact_id": str(video.id)}}]
    expected = {(fixture.shot.id, video.id, "formal_video")}
    if include_still:
        clips.append({"source": {"kind": "shot_formal_keyframe", "shot_id": str(fixture.shot.id),
                                 "artifact_id": str(frame.artifact_id)}})
        expected.add((fixture.shot.id, frame.artifact_id, "formal_keyframe"))
    timeline = {"schema_version": 2, "clips": clips}
    assert await _assert_planned_formal_selections(
        session, fixture.project.id, timeline, (proof, frame),
    ) == expected

    candidate.input_snapshot = {**candidate.input_snapshot, "workbench_plan": {
        **workbench, "planned_references": [{**reference, "fingerprint": "0" * 64}],
    }}
    await session.flush()
    with pytest.raises(ValidationAppError) as rejected:
        await _assert_planned_formal_selections(
            session, fixture.project.id, timeline, (frame, proof),
        )
    assert rejected.value.details["code"] == "PLANNED_FORMAL_SELECTION_STALE"
    assert fixture.shot.formal_keyframe_artifact_id == frame.artifact_id
    assert fixture.shot.formal_video_artifact_id == video.id
    assert fixture.shot.version == video_input_version + 1
    assert await _generation_records(session) == before


@pytest.mark.parametrize("invalid", ["media_node", "running", "deleted_evidence"])
async def test_new_decision_requires_completed_review_and_available_evidence(session, invalid):
    from datetime import UTC, datetime

    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    if invalid == "media_node":
        node = await session.get(GraphNode, run.graph_node_id)
        node.node_key = "keyframe"
    elif invalid == "running":
        run.status = "running"
    else:
        evidence.deleted_at = datetime.now(UTC)
    await session.flush()
    with pytest.raises(ValidationAppError) as blocked:
        await record_human_decision(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact.id,
            review_node_run_id=run.id,
            review_kind="identity",
            decision="approved",
            reason="Review this candidate",
            actor_id=user.id,
            shot_version=shot.version,
            request_key=uuid4().hex,
        )
    assert blocked.value.details["code"] == (
        "REVIEW_EVIDENCE_MISSING" if invalid == "deleted_evidence" else "REVIEW_RUN_INVALID"
    )
    assert await _count(session, HumanReviewDecision) == 0


@pytest.mark.asyncio
async def test_a_machine_needs_human_never_admits_production(session: AsyncSession) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )

    admission = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )

    assert admission.allowed is False
    assert admission.review_kind == "identity"
    assert admission.blocked_reason_codes == ["REVIEW_AWAITING_HUMAN"]
    requirement = admission.requirements[0]
    assert requirement.machine_status == "needs_human"
    assert requirement.decision is None
    # The machine result stays evidence; nothing was written as a decision.
    assert await _count(session, HumanReviewDecision) == 0


@pytest.mark.asyncio
async def test_a_stored_approval_admits_exactly_that_artifact(session: AsyncSession) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    other = await _artifact(session, project_id=project.id, hash_seed="c")
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="approved",
        reason="对白口型与人物一致，可继续。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:one",
    )
    await session.flush()

    approved = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert approved.allowed is True
    assert approved.requirements[0].decision == "approved"

    # A different artifact cannot borrow the decision.
    unrelated = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=other.id,
        stage="formal_keyframe",
    )
    assert unrelated.allowed is False
    assert unrelated.blocked_reason_codes == ["REVIEW_DECISION_MISSING"]


@pytest.mark.asyncio
async def test_a_rejection_blocks_and_a_later_approval_supersedes_it(
    session: AsyncSession,
) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    rejected = await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="rejected",
        reason="人物脸部崩坏。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:reject",
    )
    await session.flush()
    blocked = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert blocked.allowed is False
    assert blocked.blocked_reason_codes == ["REVIEW_DECISION_REJECTED"]

    approved = await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="approved",
        reason="已重生并通过。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:approve",
    )
    await session.flush()

    assert approved.supersedes_id == rejected.id
    # History is appended, never overwritten.
    assert await _count(session, HumanReviewDecision) == 2
    allowed = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert allowed.allowed is True
    assert allowed.requirements[0].decision == "approved"


@pytest.mark.asyncio
async def test_historical_demo_confirmation_never_admits_formal_media(
    session: AsyncSession,
) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="demo")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    saved = await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="rejected",
        reason="只验证演示流程，不代表完成视觉质检。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:demo",
    )
    # A stored receipt from before the institution review contract.
    saved.decision = "demo_confirmed"
    await session.flush()

    admission = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert saved.decision == "demo_confirmed"
    assert admission.allowed is False
    assert admission.requirements[0].decision == "demo_confirmed"
    assert admission.blocked_reason_codes == ["REVIEW_AWAITING_HUMAN"]


@pytest.mark.asyncio
async def test_confirming_formal_does_not_invalidate_the_same_decision(
    session: AsyncSession,
) -> None:
    """A Formal selection advances Shot.version; the approval must survive it."""
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="approved",
        reason="通过。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:formal",
    )
    # Simulate the Formal pointer confirmation advancing the Shot version.
    shot.version += 1
    await session.flush()

    admission = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert admission.allowed is True


@pytest.mark.asyncio
async def test_new_media_bytes_invalidate_an_old_approval(session: AsyncSession) -> None:
    """A new Artifact must be reviewed again; an old approval cannot be reused."""
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    decision = await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=run.id,
        review_kind="identity",
        decision="approved",
        reason="通过。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:stale",
    )
    await session.flush()
    # The reviewed bytes are replaced in place (same Artifact row).
    artifact.content_hash = "f" * 64
    await session.flush()

    admission = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )

    assert admission.allowed is False
    assert admission.blocked_reason_codes == ["REVIEW_DECISION_STALE"]
    assert admission.requirements[0].decision == "approved"
    assert decision.subject_fingerprint != admission and True  # kept for audit


@pytest.mark.asyncio
async def test_decision_submission_is_retry_safe_and_requires_a_reason(
    session: AsyncSession,
) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    payload = {
        "project_id": project.id,
        "shot_id": shot.id,
        "artifact_id": artifact.id,
        "review_node_run_id": run.id,
        "review_kind": "identity",
        "decision": "approved",
        "reason": "通过。",
        "actor_id": user.id,
        "shot_version": shot.version,
        "request_key": "review:retry",
    }
    first = await record_human_decision(session, **payload)  # type: ignore[arg-type]
    await session.flush()
    second = await record_human_decision(session, **payload)  # type: ignore[arg-type]
    await session.flush()

    assert second.id == first.id
    assert await _count(session, HumanReviewDecision) == 1

    with pytest.raises(ConflictError) as reused:
        await record_human_decision(
            session,
            **{**payload, "decision": "rejected", "reason": "改主意了。"},  # type: ignore[arg-type]
        )
    assert reused.value.details.get("code") == "REVIEW_DECISION_REQUEST_REUSED"

    with pytest.raises(ValidationAppError) as blank:
        await record_human_decision(
            session,
            **{**payload, "request_key": "review:blank", "reason": "   "},  # type: ignore[arg-type]
        )
    assert blank.value.details.get("code") == "REVIEW_REASON_REQUIRED"


@pytest.mark.asyncio
async def test_identical_decision_under_a_new_key_does_not_duplicate_history(
    session: AsyncSession,
) -> None:
    """Re-submitting the same judgement on the same evidence is one decision.

    A fresh page load mints a fresh Idempotency-Key, so key-only idempotency
    would append a second identical approval.  The stored decision history must
    stay one row per judgement; a later different verdict still appends and
    supersedes.
    """
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)
    evidence = await _artifact(session, project_id=project.id, hash_seed="b")
    run = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )
    payload = {
        "project_id": project.id,
        "shot_id": shot.id,
        "artifact_id": artifact.id,
        "review_node_run_id": run.id,
        "review_kind": "identity",
        "decision": "approved",
        "reason": "Owner 人工审查：构图与风格统一。",
        "actor_id": user.id,
        "shot_version": shot.version,
    }
    first = await record_human_decision(
        session,
        **payload,
        request_key="review:page-load-one",  # type: ignore[arg-type]
    )
    await session.flush()
    # Same judgement, same evidence, but the client reloaded and minted a new key.
    again = await record_human_decision(
        session,
        **payload,
        request_key="review:page-load-two",  # type: ignore[arg-type]
    )
    await session.flush()

    assert again.id == first.id
    assert await _count(session, HumanReviewDecision) == 1

    # The Shot version moves on (for example a Formal keyframe selection) between
    # two submissions of the same judgement.  That is still one decision.
    shot.version = shot.version + 2
    await session.flush()
    after_version_bump = await record_human_decision(
        session,
        **{**payload, "shot_version": shot.version},  # type: ignore[arg-type]
        request_key="review:page-load-after-formal",
    )
    await session.flush()
    assert after_version_bump.id == first.id
    assert await _count(session, HumanReviewDecision) == 1

    # A different verdict is a new decision that supersedes the first.
    changed = await record_human_decision(
        session,
        **{**payload, "decision": "rejected", "reason": "重看后不通过。"},  # type: ignore[arg-type]
        request_key="review:page-load-three",
    )
    await session.flush()
    assert changed.id != first.id
    assert changed.supersedes_id == first.id
    assert await _count(session, HumanReviewDecision) == 2


@pytest.mark.asyncio
async def test_decision_rejects_a_review_run_for_another_shot_or_artifact(
    session: AsyncSession,
) -> None:
    user, project, shot = await _env(session)
    artifact_a = await _artifact(session, project_id=project.id, hash_seed="target-a")
    artifact_b = await _artifact(session, project_id=project.id, hash_seed="target-b")
    evidence = await _artifact(session, project_id=project.id, hash_seed="evidence")
    run_a = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact_a.id,
        review_artifact_id=evidence.id,
    )
    with pytest.raises(ValidationAppError) as mismatch:
        await record_human_decision(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact_b.id,
            review_node_run_id=run_a.id,
            review_kind="identity",
            decision="approved",
            reason="错误目标",
            actor_id=user.id,
            shot_version=shot.version,
            request_key="review:mismatch",
        )
    assert mismatch.value.details.get("code") == "REVIEW_TARGET_MISMATCH"


@pytest.mark.asyncio
async def test_admission_rejects_an_unknown_stage(session: AsyncSession) -> None:
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id)

    with pytest.raises(ValidationAppError) as unknown:
        await evaluate_artifact_admission(
            session,
            project_id=project.id,
            shot_id=shot.id,
            artifact_id=artifact.id,
            stage="whatever",
        )
    assert unknown.value.details.get("code") == "REVIEW_STAGE_UNKNOWN"


@pytest.mark.asyncio
async def test_admission_finds_the_review_for_this_artifact_among_many(
    session: AsyncSession,
) -> None:
    """The review lookup must select in the query, not in a bounded page.

    The read model previously loaded the project's newest 200 runs and filtered
    in Python, so a project with unrelated history could lose the review that
    belongs to the artifact and report "no review" for an approved candidate.
    This seeds the matching review first and then a wall of newer reviews for
    other shots, which is exactly the shape that produced the wrong answer.
    """
    user, project, shot = await _env(session)
    artifact = await _artifact(session, project_id=project.id, hash_seed="d")
    evidence = await _artifact(session, project_id=project.id, hash_seed="e")
    matching = await _review_run(
        session,
        project_id=project.id,
        shot_id=shot.id,
        created_by=user.id,
        upstream_artifact_id=artifact.id,
        review_artifact_id=evidence.id,
    )

    other_shot = Shot(
        project_id=project.id,
        scene_id=shot.scene_id,
        shot_number=9,
        version=1,
        visual_description="another shot",
    )
    session.add(other_shot)
    await session.flush()
    for index in range(12):
        other = await _artifact(
            session,
            project_id=project.id,
            hash_seed=f"{index + 1:x}",
        )
        await _review_run(
            session,
            project_id=project.id,
            shot_id=other_shot.id,
            created_by=user.id,
            upstream_artifact_id=other.id,
            review_artifact_id=evidence.id,
        )
    await session.flush()

    await record_human_decision(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        review_node_run_id=matching.id,
        review_kind="identity",
        decision="approved",
        reason="审片通过。",
        actor_id=user.id,
        shot_version=shot.version,
        request_key="review:lookup",
    )
    await session.flush()

    admission = await evaluate_artifact_admission(
        session,
        project_id=project.id,
        shot_id=shot.id,
        artifact_id=artifact.id,
        stage="formal_keyframe",
    )
    assert admission.allowed
    assert admission.requirements[0].review_node_run_id == matching.id


def test_subject_fingerprint_ignores_shot_version_but_tracks_evidence() -> None:
    base = {
        "artifact_id": uuid4(),
        "artifact_content_hash": "a" * 64,
        "review_kind": "identity",
        "review_node_run_id": uuid4(),
        "review_artifact_id": uuid4(),
        "review_evidence_hash": "b" * 64,
    }
    first = subject_fingerprint(**base)  # type: ignore[arg-type]
    assert first == subject_fingerprint(**base)  # type: ignore[arg-type]
    assert first != subject_fingerprint(**{**base, "artifact_content_hash": "c" * 64})  # type: ignore[arg-type]
    assert first != subject_fingerprint(**{**base, "review_kind": "continuity"})  # type: ignore[arg-type]
    assert first != subject_fingerprint(**{**base, "review_evidence_hash": "d" * 64})  # type: ignore[arg-type]


def test_current_review_contract_refuses_the_retired_demo_write():
    from app.api.schemas.review_editing import (
        ReviewDecisionBody,
    )
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ReviewDecisionBody(artifact_id=uuid4(), review_node_run_id=uuid4(), review_kind="identity",
                           decision="demo_confirmed", reason="历史演练")


async def test_planned_first_frame_requires_exact_current_adoption(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture,
) -> None:
    fixture = planned_selection_fixture
    await fixture.approve(session)
    scope = fixture.origin.model_copy(update={"command_key": f"flow:{uuid4()}:1"})
    with pytest.raises(ConflictError) as waiting:
        await require_film_first_frame(session, scope=scope, shot_id=fixture.shot.id, receipt=None)
    assert waiting.value.details["code"] == "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
    receipt = await fixture.adopt(session)
    assert receipt is not None
    before = await _generation_records(session)
    reference, version = await require_film_first_frame(
        session, scope=scope, shot_id=fixture.shot.id, receipt=receipt,
    )
    assert reference.artifact_id == fixture.artifact.id
    assert reference.purpose == "first_frame" and reference.mime_type == fixture.artifact.mime_type
    assert reference.fingerprint == fixture.artifact.content_hash
    assert version == fixture.shot.version
    with pytest.raises(ConflictError) as substituted:
        await require_film_first_frame(
            session, scope=scope, shot_id=fixture.shot.id,
            receipt={**receipt, "artifact_id": str(uuid4())},
        )
    assert substituted.value.details["code"] == "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
    await fixture.decide(session, "rejected")
    with pytest.raises(ConflictError) as rejected:
        await require_film_first_frame(
            session, scope=scope, shot_id=fixture.shot.id, receipt=receipt,
        )
    assert rejected.value.details["reason"] == "REVIEW_DECISION_REJECTED"
    assert await _generation_records(session) == before


async def test_planned_draft_without_first_frame_requires_a_verified_destination(
    session: AsyncSession,
) -> None:
    from app.contracts.production_film import CompleteFilmDraftGeneration
    from app.production.media_egress import media_egress_preview, require_media_egress
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.models import ProviderConnection, ProviderModelBinding
    from tests.unit.model_infra_fixture import seed_model_infra

    actor, project, _ = await _env(session)
    await ProjectDataPolicy(session, actor=actor, project=project).set_allow_external_cloud(
        allow_external_cloud=True,
    )
    await seed_model_infra(session, project=project, user=actor)
    binding = await session.scalar(select(ProviderModelBinding).where(
        ProviderModelBinding.workspace_id == project.workspace_id,
        ProviderModelBinding.media_type == "image",
    ))
    assert binding is not None
    connection = await session.get(ProviderConnection, binding.connection_id)
    workspace = await session.get(Workspace, project.workspace_id)
    assert connection is not None and workspace is not None
    generation = CompleteFilmDraftGeneration.model_validate({
        "key": "opening",
        "draft_shot": {"scene_number": 1, "shot_number": 1},
        "selection_rule": "approved_plan_technical_selection_v1",
        "execution": {
            "stage": "image_keyframe", "mode_id": "text_to_image",
            "prompt": "A waits", "requested_binding_id": str(binding.id),
            "output": {"aspect_ratio": "16:9"},
        },
    })
    production = FilmProduction(session)
    before = await _generation_records(session)

    async def preview() -> CompleteFilmGenerationFacts:
        return await production.preview_generation(
            project_id=project.id, actor_id=actor.id, generation=generation, known_shot_id=None,
        )

    legacy = await media_egress_preview(
        session, project=project, binding_id=binding.id, purpose="image_generation",
        legacy_current=True,
    )
    assert legacy.mode == "current" and not legacy.blockers
    assert legacy.destination_revision_id is None
    with pytest.raises(ValidationAppError) as missing:
        await preview()
    assert missing.value.details["code"] == "EGRESS_DESTINATION_REQUIRED"
    with pytest.raises(ValidationAppError) as stale_legacy:
        await require_media_egress(
            session, project=project, binding_id=binding.id, purpose="image_generation",
            artifact_ids=[], frozen=legacy.model_dump(mode="json"), legacy_current=False,
        )
    assert stale_legacy.value.details["code"] == "EGRESS_DESTINATION_REQUIRED"

    destinations = DestinationService(session, actor=actor, workspace=workspace)
    configuration_hash = destination_configuration_hash(binding, connection)
    unknown = await destinations.declare(
        binding_ref=str(binding.id), expected_revision=0,
        expected_configuration_hash=configuration_hash, processing_location="unknown",
        purposes=["image_generation"],
    )
    with pytest.raises(ValidationAppError) as unverified:
        await preview()
    assert unverified.value.details["code"] == "EGRESS_LOCATION_UNVERIFIED"
    target = await destinations.declare(
        binding_ref=str(binding.id), expected_revision=unknown.revision,
        expected_configuration_hash=configuration_hash, processing_location="external",
        purposes=["image_generation"],
    )
    facts = await preview()
    assert facts.wire_fingerprint is not None
    assert facts.egress.destination_revision_id == target.id
    assert facts.egress.actual_processing_location == "external"
    assert facts.egress.source_eligibility.status == "no_source_inputs"
    actual = await require_media_egress(
        session, project=project, binding_id=binding.id, purpose="image_generation",
        artifact_ids=[], frozen=facts.egress.model_dump(mode="json"), legacy_current=False,
    )
    assert actual == facts.egress
    assert await _generation_records(session) == before


@pytest.mark.parametrize("planned_selection_fixture", ["portrait_video"], indirect=True)
async def test_planned_first_frame_materializes_original_reference_and_real_wire(
    session: AsyncSession,
    planned_selection_fixture: _PlannedSelectionFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from app.access.guard import select_access_scope
    from app.contracts.delivered_film import (
        DeliveredEpisodeEvidence,
        DeliveredEpisodeSnapshot,
        DeliveredFirstFrameBinding,
        DeliveredFirstFrameChoice,
        DeliveredMediaBinding,
    )
    from app.contracts.production_film import CompleteFilmDraftGeneration
    from app.director.complete_film_plan import (
        CompleteFilmEpisodeInput,
        freeze_generation,
        materialize_film_generation,
    )
    from app.production import film_port
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.models import (
        ProviderConnection,
        ProviderConnectionRevision,
        ProviderModelBinding,
    )
    from app.shared.production_source_evidence import (
        EMPTY_AGENT_SOURCE_BASIS_HASH,
        MEDIA_CONTEXT_SOURCE_EVIDENCE,
        PRODUCTION_SOURCE_GRANTS,
        MediaContextSourceEvidence,
        media_execution_hash,
    )
    from tests.unit.model_infra_fixture import seed_model_infra

    fixture = planned_selection_fixture
    await fixture.approve(session)
    await ProjectDataPolicy(
        session, actor=fixture.actor, project=fixture.project,
    ).set_allow_external_cloud(allow_external_cloud=True)
    await seed_model_infra(session, project=fixture.project, user=fixture.actor)
    bindings = {
        item.media_type: item
        for item in await session.scalars(
            select(ProviderModelBinding).where(
                ProviderModelBinding.workspace_id == fixture.project.workspace_id
            ),
        )
    }
    video, image = bindings["video"], bindings["image"]
    connection = await session.get(ProviderConnection, video.connection_id)
    workspace = await session.get(Workspace, fixture.project.workspace_id)
    assert connection is not None and workspace is not None
    revision = await session.scalar(
        select(ProviderConnectionRevision).where(
            ProviderConnectionRevision.connection_id == connection.id,
        )
    )
    assert revision is not None
    destinations = DestinationService(session, actor=fixture.actor, workspace=workspace)
    await destinations.declare(
        binding_ref=str(image.id),
        expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(image, connection),
        processing_location="external",
        purposes=["image_generation"],
    )
    target = await destinations.declare(
        binding_ref=str(video.id),
        expected_revision=0,
        expected_configuration_hash=destination_configuration_hash(video, connection),
        processing_location="external",
        purposes=["video_generation", "reference_delivery"],
    )
    operation = await session.scalar(
        select(ProviderOperation).where(
            ProviderOperation.node_run_id == fixture.candidate.id,
        )
    )
    assert operation is not None
    produced = {
        "provider_model_binding_id": str(image.id),
        "connection_id": str(connection.id),
        "connection_revision_id": str(revision.id),
        "credential_revision_id": str(revision.credential_revision_id),
        "catalog_entry_id": str(image.catalog_entry_id),
        "manifest_hash": image.capability_manifest_hash,
        "invoke_model_value": image.invoke_model_value,
        "request_fingerprint": operation.request_fingerprint,
        "resolved_references": [],
    }
    fixture.candidate.input_snapshot = {
        **fixture.candidate.input_snapshot,
        "execution_identity": produced,
        PRODUCTION_SOURCE_GRANTS: [],
    }
    fixture.candidate.output_summary = {
        **fixture.candidate.output_summary,
        "artifact_id": str(fixture.artifact.id),
        "content_hash": fixture.artifact.content_hash,
    }
    operation.actual_model = image.invoke_model_value
    operation.protocol_profile = connection.protocol_profile
    operation.model_binding_id, operation.connection_id = image.id, connection.id
    operation.provider_connection_revision_id = revision.id
    operation.credential_revision_id = revision.credential_revision_id
    operation.catalog_entry_id = image.catalog_entry_id
    operation.capability_manifest_hash = image.capability_manifest_hash
    operation.completed_at = datetime.now(UTC)
    operation.selection_plan = {"execution_identity": produced}
    operation.request_summary = {"execution_identity": produced, PRODUCTION_SOURCE_GRANTS: []}
    await session.flush()
    draft = {"scene_number": 1, "shot_number": 1}
    episode = CompleteFilmEpisodeInput.model_validate(
        {
            "episode_number": 1,
            "title": "Room",
            "story_markdown": "# Episode 1 — Room\n## Scene 1 — Room\n### Shot 1 — wide\n"
            "Visual: A waits\nDuration: 5",
            "clips": [
                {
                    "source": {"kind": "generated_media", "generation_key": "motion"},
                    "duration_seconds": 5,
                }
            ],
            "generations": [
                {
                    "key": "still",
                    "draft_shot": draft,
                    "execution": {
                        "stage": "image_keyframe",
                        "mode_id": "text_to_image",
                        "prompt": "A waits",
                        "requested_binding_id": str(image.id),
                        "output": {"aspect_ratio": "9:16"},
                    },
                    "selection_rule": "approved_plan_technical_selection_v1",
                },
                {
                    "key": "motion",
                    "draft_shot": draft,
                    "first_frame": {"generation_key": "still"},
                    "execution": {
                        "stage": "video",
                        "mode_id": "first_frame",
                        "prompt": "Camera follows A toward the door",
                        "requested_binding_id": str(video.id),
                        "output": {"aspect_ratio": "9:16", "duration_seconds": 5},
                    },
                    "selection_rule": "approved_plan_technical_selection_v1",
                },
            ],
        }
    )
    motion = episode.generations[1]
    story = fixture.receipts["apply_story"]
    before = await _generation_records(session)
    await select_access_scope(
        session, user_id=fixture.actor.id,
        workspace_id=fixture.project.workspace_id, project_id=fixture.project.id,
    )
    production = FilmProduction(session)
    still_facts = await freeze_generation(
        session, actor=fixture.actor, project=fixture.project, film=episode,
        generation=episode.generations[0], story_receipt=story, production=production,
    )
    assert still_facts.wire_fingerprint is not None
    image_admission = still_facts.egress.model_dump(mode="json")
    original_context = MediaContextSourceEvidence(
        plan_id=fixture.origin.plan_id,
        plan_revision=fixture.origin.plan_revision,
        plan_hash=fixture.origin.plan_hash,
        episode_number=1,
        generation_key="opening",
        node_run_id=fixture.candidate.id,
        source_basis_hash=EMPTY_AGENT_SOURCE_BASIS_HASH,
        execution_identity_hash=media_execution_hash(produced),
        egress=image_admission,
        sources=(),
    ).model_dump(mode="json")
    fixture.candidate.input_snapshot = {
        **fixture.candidate.input_snapshot,
        MEDIA_CONTEXT_SOURCE_EVIDENCE: original_context,
    }
    operation.request_summary = {
        **operation.request_summary,
        "egress_admission": image_admission,
        MEDIA_CONTEXT_SOURCE_EVIDENCE: original_context,
    }
    await session.flush()
    facts = await freeze_generation(
        session,
        actor=fixture.actor,
        project=fixture.project,
        film=episode,
        generation=motion,
        story_receipt=story,
        production=production,
    )
    assert facts.wire_fingerprint is None and facts.reference_scope is not None
    assert facts.reference_scope.max_count == 1 and facts.reference_scope.role == "first_frame"
    assert facts.egress.destination_revision_id == target.id
    assert facts.egress.payload_summary.reference_count == 1
    assert fixture.shot.formal_keyframe_artifact_id is None
    assert await _generation_records(session) == before
    receipt = await fixture.adopt(session)
    assert receipt is not None
    retain_scope = {"project_id": fixture.project.id, "run_id": fixture.run.id,
                    "actor_id": fixture.actor.id, "shot_id": fixture.shot.id}
    await production.require_retained_first_frame(**retain_scope, receipt=receipt)
    with pytest.raises(ConflictError) as mismatched_frame:
        await production.require_retained_first_frame(
            **retain_scope, receipt={**receipt, "artifact_hash": "0" * 64},
        )
    assert mismatched_frame.value.details["code"] == "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
    shot_id, command = await materialize_film_generation(
        production,
        actor=fixture.actor,
        project=fixture.project,
        generation=motion,
        story_receipt=story,
        facts=facts.model_dump(mode="json"),
        scope=fixture.origin,
        first_frame_receipt=receipt,
    )
    assert shot_id == fixture.shot.id and command.expected_shot_version == fixture.shot.version
    assert command.compiler_wire_fingerprint is not None and len(command.references) == 1
    assert command.references[0].artifact_id == fixture.artifact.id
    assert command.references[0].fingerprint == fixture.artifact.content_hash

    # Keep the same artifact, model, compiler, contract and destination; isolate
    # the source comparison after a verified historical receipt is available.
    assert isinstance(motion, CompleteFilmDraftGeneration) and motion.first_frame is not None
    historical_episode = CompleteFilmEpisodeInput.model_validate({
        **episode.model_dump(mode="json"),
        "generations": [{
            **motion.model_dump(mode="json"),
            "first_frame": {
                "generation_key": motion.first_frame.generation_key,
                "source": "delivered_plan_formal_keyframe",
            },
        }],
    })
    [historical_motion] = historical_episode.generations
    delivered = DeliveredFirstFrameBinding(
        choice=DeliveredFirstFrameChoice(
            episode_number=1, generation_key=motion.first_frame.generation_key,
            scene_number=1, shot_number=1,
        ),
        original=DeliveredEpisodeEvidence(
            episode_number=1, episode_id=UUID(str(story["episode_id"])),
            edit_session_id=uuid4(), timeline_version=1, timeline_hash="a" * 64,
            export_id=uuid4(), render_node_run_id=uuid4(),
            mp4_artifact_id=uuid4(), mp4_content_hash="b" * 64,
        ),
        video=DeliveredMediaBinding(
            clip_id="old-clip", source_kind="shot_formal", shot_id=fixture.shot.id,
            artifact_id=uuid4(), artifact_hash="c" * 64,
        ),
        frame_selection=cast(dict[str, object], receipt["technical_selection"]),
    )
    read_historical = AsyncMock(return_value=(command.references[0], fixture.shot.version))
    frozen_scopes = []
    freeze_first_frame_approval = film_port._freeze_first_frame_approval

    async def record_scope(*args, **kwargs):
        approval = await freeze_first_frame_approval(*args, **kwargs)
        frozen_scopes.append(approval)
        return approval

    async def materialize_delivered(
        frozen: CompleteFilmGenerationFacts, original: DeliveredFirstFrameBinding | None,
    ):
        return await materialize_film_generation(
            production, actor=fixture.actor, project=fixture.project,
            generation=historical_motion, story_receipt=story,
            facts=frozen.model_dump(mode="json"), scope=fixture.origin,
            delivered_first_frame=original,
        )

    with monkeypatch.context() as isolated:
        isolated.setattr(film_port, "require_delivered_first_frame", read_historical)
        isolated.setattr(film_port, "_freeze_first_frame_approval", record_scope)
        delivered_facts = await freeze_generation(
            session, actor=fixture.actor, project=fixture.project, film=historical_episode,
            generation=historical_motion, story_receipt=story, production=production,
        )
        approved_scope = delivered_facts.reference_scope
        assert approved_scope is not None
        assert approved_scope.source == "delivered_plan_formal_keyframe"
        delivered_shot, regenerated = await materialize_delivered(delivered_facts, delivered)
        assert delivered_shot == shot_id
        assert regenerated.references == command.references
        assert regenerated.compiler_wire_fingerprint == command.compiler_wire_fingerprint

        changed_source = delivered_facts.model_copy(update={
            "reference_scope": approved_scope.model_copy(
                update={"source": "approved_plan_formal_keyframe"},
            ),
        })
        with pytest.raises(ConflictError) as mismatched_source:
            await materialize_delivered(changed_source, delivered)
        assert mismatched_source.value.details["code"] == "COMPLETE_FILM_PLAN_STALE"
        with pytest.raises(ConflictError) as missing_receipt:
            await materialize_delivered(delivered_facts, None)
        assert missing_receipt.value.details["code"] == "COMPLETE_FILM_FIRST_FRAME_NOT_READY"

    read_historical.assert_awaited_once_with(
        session, project_id=fixture.project.id, actor_id=fixture.actor.id,
        shot_id=fixture.shot.id, binding=delivered,
    )
    assert frozen_scopes == [approved_scope, approved_scope]

    # An archive with the wrong video digest is not an original source, even
    # if its video and shot IDs match. Exercise the real historical frame verifier.
    with monkeypatch.context() as isolated:
        load_original = AsyncMock(return_value=DeliveredEpisodeSnapshot(
            evidence=delivered.original,
            timeline={"clips": [{
                "id": delivered.video.clip_id,
                "source": {"artifact_id": str(delivered.video.artifact_id)},
                "selection_snapshot": {"artifact_hash": "0" * 64},
            }]},
            technical_selections=[],
        ))
        isolated.setattr(film_port, "read_original_film_delivery", load_original)
        with pytest.raises(ConflictError) as mismatched_original:
            await materialize_delivered(delivered_facts, delivered)
        assert mismatched_original.value.details["code"] == "COMPLETE_FILM_FIRST_FRAME_NOT_READY"
    load_original.assert_awaited_once_with(
        session, project_id=fixture.project.id, evidence=delivered.original,
    )
    assert await _generation_records(session) == before

    async def read_confirmed_motion(episode, slot_facts, *, historical=None):
        # Restore a confirmed snapshot, as already produced above by the real
        # compiler. This fixture does not call the generation/approval path.
        from app.contracts.delivered_film import DELIVERED_FILM_INPUT, DeliveredFilmEvidence
        from app.director.complete_film_inputs import read_complete_film_inputs
        from app.director.complete_film_plan import (
            complete_film_workflows,
            film_media_key,
            freeze_timeline,
            read_story_receipt,
        )
        from app.director.proposal_models import DirectorProposalItem
        from tests.fixtures.director_master_runs import (
            master_plan_payload,
            seed_master_run_plan_proposal,
            seed_master_run_turn,
        )

        project, actor = fixture.project, fixture.actor
        scope = MasterRunService(session, actor=actor, project=project)
        thread = await session.get(DirectorThread, fixture.run.source_thread_id)
        assert thread is not None
        turn = await seed_master_run_turn(session, project, actor, thread)
        run = await scope.create_for_origin_turn(turn_id=turn.id, goal="复核首帧状态")
        film = CompleteFilmPlanInput(title=episode.title, episodes=[episode])
        flows, dependencies = complete_film_workflows(project.id, film)
        current_story = {"episodes": {"1": await read_story_receipt(
            session, project_id=project.id, episode_id=UUID(str(story["episode_id"])),
            script_id=UUID(str(story["script_document_id"])), lock=False,
        )}}
        data = master_plan_payload(
            run, flows=flows, dependencies=dependencies,
            completion=fixture.plan.plan_data["completion"],
            source_basis=fixture.plan.plan_data["source_basis"],
            input_versions=await read_complete_film_inputs(
                session, project_id=project.id, project_version=project.version,
            ),
            limits={**cast(dict, fixture.plan.plan_data["limits"]),
                    "max_provider_calls": len(slot_facts)},
            provider_reservations=0, new_provider_calls=len(slot_facts),
            complete_film=film.model_dump(mode="json"),
            timelines={"1": await freeze_timeline(
                session, project_id=project.id, actor=actor, film=episode,
            )},
            carried_receipts={STORY_FLOW_KEY: {"apply_story": current_story}},
            generation_facts={
                film_media_key(1, key): facts.model_dump(mode="json")
                for key, facts in slot_facts.items()
            },
        )
        if historical is not None:
            evidence = DeliveredFilmEvidence(
                base={"master_run_id": fixture.run.id, "plan_id": fixture.plan.id,
                      "plan_revision": fixture.plan.revision, "plan_hash": fixture.plan.plan_hash},
                run_revision=fixture.run.revision, story=current_story,
                episodes=(historical.original,), first_frames=(historical,),
            ).model_dump(mode="json")
            turn.intent_snapshot = {DELIVERED_FILM_INPUT: evidence}
            data[DELIVERED_FILM_INPUT] = evidence
        proposal = await seed_master_run_plan_proposal(session, project, actor, thread)
        plan = await scope.append_plan(
            run_id=run.id, proposal_id=proposal.id, plan_data=data, created_by_turn_id=turn.id,
            schema_version=fixture.plan.schema_version,
        )
        decision = await session.get(DirectorProposalItem, plan.decision_ref)
        assert decision is not None
        decision.status, run.current_plan_id, run.status = "accepted", plan.id, "waiting"
        await session.flush()
        await scope._flows().create_from_plan(run=run, plan=plan)
        confirmed = await scope.confirmed_complete_film(run)
        assert confirmed is not None and confirmed.id == plan.id
        return await scope.complete_film_preview(confirmed)

    same_plan = await read_confirmed_motion(episode, {"still": still_facts, "motion": facts})
    assert same_plan is not None and same_plan.input_stale_reasons == []
    [pred] = [step for step in same_plan.episodes[0].steps
              if step.generation_key == "still" and step.key == "adopt_media"]
    assert pred.status == "pending"
    [current_step] = [step for step in same_plan.episodes[0].steps
                      if step.generation_key == "motion" and step.key == "generate_media"]
    assert (current_step.status, current_step.wait_reason) == (
        "pending", "COMPLETE_FILM_FIRST_FRAME_NOT_READY",
    )

    historical_plan = await read_confirmed_motion(
        historical_episode, {"motion": delivered_facts}, historical=delivered,
    )
    assert historical_plan is not None and historical_plan.input_stale_reasons == []
    historical_preview = historical_plan.episodes[0]
    assert {step.generation_key for step in historical_preview.steps} == {"motion", None}
    assert historical_preview.generation_facts["motion"].reference_scope == approved_scope
    [historical_step] = [step for step in historical_preview.steps
                         if step.generation_key == "motion" and step.key == "generate_media"]
    assert (historical_step.status, historical_step.wait_reason, historical_step.retryable) == (
        "pending", None, False,
    )
    assert await _generation_records(session) == before

    await DestinationService(session, actor=fixture.actor, workspace=workspace).declare(
        binding_ref=str(video.id), expected_revision=target.revision,
        expected_configuration_hash=destination_configuration_hash(video, connection),
        processing_location="external", purposes=["video_generation"],
    )
    await select_access_scope(
        session, user_id=fixture.actor.id,
        workspace_id=fixture.project.workspace_id, project_id=fixture.project.id,
    )
    with pytest.raises(ConflictError) as changed_destination:
        await materialize_film_generation(
            production, actor=fixture.actor, project=fixture.project, generation=motion,
            story_receipt=story, facts=facts.model_dump(mode="json"), scope=fixture.origin,
            first_frame_receipt=receipt,
        )
    assert changed_destination.value.details["code"] == "COMPLETE_FILM_PLAN_STALE"
    with monkeypatch.context() as isolated:
        isolated.setattr(film_port, "require_delivered_first_frame", read_historical)
        with pytest.raises(ConflictError) as stale_delivered_destination:
            await materialize_delivered(delivered_facts, delivered)
        assert stale_delivered_destination.value.details["code"] == "COMPLETE_FILM_PLAN_STALE"
    assert await _generation_records(session) == before


@pytest.mark.parametrize("entrypoint", ["guard", "worker_tick", "process_one", "unconfigured"])
async def test_first_send_fences_queued_legacy_binding_and_accepts_current_film(
    session: AsyncSession, planned_selection_fixture: _PlannedSelectionFixture,
    monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    from types import SimpleNamespace

    from app.api.v1 import maintenance as worker
    from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
    from app.director.business_flows import BusinessFlowService, DomainFlowObservation
    from app.director.complete_film_plan import film_media_key
    from app.director.turn_models import DirectorTurn
    from app.runtime.scheduler import WorkerRuntime
    from app.workers.planned_dispatch import require_node_run_dispatch
    from tests.fixtures.persisted_delivery_plans import seed_persisted_flow, seed_persisted_plan

    fixture = planned_selection_fixture
    await fixture.approve(session)
    flows = BusinessFlowService(session, project=fixture.project, actor=fixture.actor)
    media = next(item for item in await flows.list_for_run(fixture.run.id)
                 if item.flow_key == film_media_key(1, "opening"))
    generate = next(
        step for step in await flows.steps(media.id) if step.step_key == "generate_media"
    )
    current_scope = fixture.origin.model_copy(update={"command_key": f"flow:{generate.id}:1"})
    fixture.candidate.input_snapshot = {
        **fixture.candidate.input_snapshot,
        "planned_execution": current_scope.model_dump(mode="json"),
    }
    fixture.candidate.status = "queued"
    operation = await session.scalar(select(ProviderOperation).where(
        ProviderOperation.node_run_id == fixture.candidate.id,
    ))
    assert operation is not None
    await session.delete(operation)
    await flows.record_domain_observation(
        run=fixture.run, instance=media, step=generate,
        observation=DomainFlowObservation("succeeded", evidence={
            "node_run_id": str(fixture.candidate.id), "story": fixture.receipts["apply_story"],
        }),
    )

    origin = DirectorTurn(
        project_id=fixture.project.id, workspace_id=fixture.project.workspace_id,
        actor_id=fixture.actor.id, thread_id=fixture.run.source_thread_id, turn_kind="agent",
        scope_type="project", scope_entity_id=fixture.project.id, status="completed",
        request_key=f"old-{uuid4()}", context_hash="f" * 64,
    )
    session.add(origin)
    await session.flush()
    master = MasterRunService(session, project=fixture.project, actor=fixture.actor)
    historical = await master.create_for_origin_turn(turn_id=origin.id, goal="历史素材计划")
    old_plan, _ = await seed_persisted_plan(
        session, historical, origin, definition_key="asset_preparation_v1",
    )
    old_instance, old_steps = await seed_persisted_flow(session, old_plan, "asset_preparation_v1")
    old_step = old_steps["asset_ready"]
    queued = NodeRun(
        project_id=fixture.project.id, graph_version_id=fixture.candidate.graph_version_id,
        graph_node_id=fixture.candidate.graph_node_id, attempt_no=2,
        input_snapshot={}, status="queued", created_by=fixture.actor.id,
        idempotency_key=f"history-{uuid4()}", input_hash="f" * 64,
    )
    session.add(queued)
    await session.flush()
    session.add(DirectorBusinessFlowStepAttempt(
        project_id=fixture.project.id, instance_id=old_instance.id, step_id=old_step.id,
        supervisor_run_id=historical.id, plan_id=old_plan.id, plan_revision=old_plan.revision,
        scope_type="project", scope_entity_id=fixture.project.id, attempt_no=1,
        control_epoch=historical.control_epoch, input_hash="a" * 64, payload_hash="b" * 64,
        input_snapshot={}, action_kind="production", action_key="asset_image",
        command_key=f"flow:{old_step.id}:1", node_run_id=queued.id, status="waiting_execution",
    ))
    await session.flush()
    current_run_id, historical_run_id = fixture.candidate.id, queued.id
    if entrypoint == "guard":
        await require_node_run_dispatch(session, fixture.candidate)
        with pytest.raises(ConflictError) as retired:
            await require_node_run_dispatch(session, queued)
        assert retired.value.details["code"] == "FILM_PLAN_RETIRED"
        assert queued.status == "queued"
    else:
        allowed: list[UUID] = []
        refused: dict[UUID, object] = {}

        async def isolated_first_send(
            db, *, node_run_id, already_claimed, before_planned_dispatch,
            check_workbench_story_sources,
        ):
            run = await db.get(NodeRun, node_run_id)
            assert already_claimed and run is not None and run.status == "running"
            assert before_planned_dispatch is not None
            assert check_workbench_story_sources is (
                None if entrypoint == "unconfigured" else recheck_workbench_story_media_sources
            )
            try:
                await before_planned_dispatch(db, run)
            except (ConflictError, ValidationAppError) as error:
                refused[run.id] = error.details.get("code")
                raise
            allowed.append(run.id)
            run.status = "completed"

        monkeypatch.setattr(
            "app.execution.product_path.execute_media_node_run", isolated_first_send,
        )
        if entrypoint == "worker_tick":
            from app.shared.db import get_session
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient

            monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(
                app_env="development", worker_token="retirement-unit",
            ))
            app = FastAPI()
            app.include_router(worker.router, prefix="/api/v1")

            async def test_session():
                yield session

            app.dependency_overrides[get_session] = test_session
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test",
            ) as client:
                tick = await client.post(
                    "/api/v1/worker/tick", headers={"X-Worker-Token": "retirement-unit"},
                )
            assert tick.status_code == 200 and tick.json()["processed"] >= 1
        elif entrypoint == "process_one":
            runtime = WorkerRuntime(
                session, check_workbench_story_sources=recheck_workbench_story_media_sources,
                before_planned_dispatch=require_node_run_dispatch,
            )
            assert await runtime.process_one(current_run_id)
            with pytest.raises(ConflictError):
                await runtime.process_one(historical_run_id)
        else:
            runtime = WorkerRuntime(session)
            for run_id in (current_run_id, historical_run_id):
                with pytest.raises(ValidationAppError):
                    await runtime.process_one(run_id)
        if entrypoint == "unconfigured":
            assert allowed == []
            assert refused == dict.fromkeys(
                (current_run_id, historical_run_id), "PLANNED_EXECUTION_UNAVAILABLE",
            )
        else:
            assert allowed == [current_run_id]
            assert refused == {historical_run_id: "FILM_PLAN_RETIRED"}
    assert await _count(session, ProviderOperation) == 0
