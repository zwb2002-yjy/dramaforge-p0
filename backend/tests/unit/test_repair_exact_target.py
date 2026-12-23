"""Exact Artifact repair contracts; the original red reproduction is preserved in Git."""

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import pytest
from app.access.models import Project, User
from app.api.schemas.projects import RepairCreateBody
from app.api.schemas.review_editing import (
    AnnotationCreateBody,
    AnnotationDecisionBody,
    ReviewDecisionBody,
)
from app.api.v1.projects import create_repair, get_repair_plan
from app.api.v1.review_editing import (
    create_annotation,
    create_review_decision,
    decide_annotation,
    read_review_summary,
)
from app.assets.models import Shot
from app.delivery.models import ReviewAnnotation
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.formal_selection import set_formal_video
from app.production.models import RepairRequest
from app.production.repair_service import RepairPlanRead, RepairService
from app.production.repair_target import FrozenRepairArtifactTarget, RepairArtifactTarget
from app.shared.errors import ConflictError, ValidationAppError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.unit.test_repair_staged import _count, _seed
from tests.unit.test_review_gate import _artifact, _review_run


@dataclass(frozen=True)
class ReviewFixture:
    project: Project
    shot: Shot
    actor: User
    take_a: Artifact
    take_b: Artifact
    annotation_a: UUID
    annotation_b: UUID

    def target(self, artifact: Artifact) -> RepairArtifactTarget:
        return RepairArtifactTarget(
            artifact_id=artifact.id, stage="formal_video",
            expected_shot_version=self.shot.version,
        )

    async def preview(self, session: AsyncSession, artifact: Artifact) -> RepairPlanRead:
        return await get_repair_plan(
            self.project.id, self.shot.id, self.actor, session, self.target(artifact),
        )

    async def confirm(self, session: AsyncSession, body: RepairCreateBody):
        return await create_repair(self.project.id, self.shot.id, body, self.actor, session, None)


async def _video(
    session: AsyncSession, project: Project, shot: Shot, actor: User, seed: str,
) -> Artifact:
    artifact = await _artifact(
        session, project_id=project.id, artifact_type="video", hash_seed=seed,
    )
    generated = await _review_run(
        session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
        node_key="video", review_artifact_id=artifact.id,
    )
    artifact.produced_by_run_id = generated.id
    artifact.duration_seconds = Decimal("4")
    return artifact


@pytest.fixture
async def exact_review(session: AsyncSession) -> ReviewFixture:
    project, shot, actor = await _seed(session)
    take_a = await _video(session, project, shot, actor, "a")
    take_b = await _video(session, project, shot, actor, "b")
    shot.formal_video_artifact_id = take_a.id
    notes = []
    for label, clip in (("A", take_a), ("B", take_b)):
        annotation = await create_annotation(
            project.id, shot.id,
            AnnotationCreateBody(
                artifact_id=clip.id, target_kind="video_time",
                time_start=Decimal("1"), note=f"Open timing issue on take {label}",
                severity="warning",
            ),
            actor, session, None,
        )
        assert annotation.artifact_id == clip.id and annotation.status == "open"
        notes.append(annotation.id)
    return ReviewFixture(project, shot, actor, take_a, take_b, notes[0], notes[1])


def _confirmation(plan: RepairPlanRead, key: str) -> RepairCreateBody:
    return RepairCreateBody(
        repair_option=plan.suggested_option,
        plan_hash=plan.plan_hash,
        idempotency_key=key,
        target=plan.target,
    )


async def test_repair_from_exact_review_keeps_only_that_artifacts_annotations(
    session: AsyncSession, exact_review: ReviewFixture,
) -> None:
    world = exact_review
    review = await read_review_summary(
        world.project.id, world.shot.id, world.actor, session, world.take_a.id,
        review_kind="video_drift", stage="formal_video",
    )
    assert review.shot_id == world.shot.id and review.artifact_id == world.take_a.id
    before = (await _count(session, NodeRun), await _count(session, ProviderOperation))

    preview = await world.preview(session, world.take_a)
    receipt = await world.confirm(session, _confirmation(preview, "repair-exact-take-a"))
    assert receipt.plan_hash == preview.plan_hash
    assert not receipt.steps
    assert (await _count(session, NodeRun), await _count(session, ProviderOperation)) == before
    assert preview.annotation_ids == receipt.annotation_ids == [world.annotation_a]
    assert preview.target == receipt.target == FrozenRepairArtifactTarget(
        artifact_id=world.take_a.id, stage="formal_video",
        expected_shot_version=world.shot.version, artifact_hash=world.take_a.content_hash,
    )
    assert preview.plan_schema_version == receipt.plan_schema_version == 2


@pytest.mark.parametrize(
    ("invalid", "code"),
    [
        ("foreign_project", "REPAIR_TARGET_UNAVAILABLE"),
        ("other_shot", "REPAIR_TARGET_UNAVAILABLE"),
        ("wrong_stage", "REPAIR_TARGET_UNAVAILABLE"),
        ("wrong_hash", "REPAIR_TARGET_STALE"),
        ("old_shot", "REPAIR_TARGET_STALE"),
        ("no_annotations", "REPAIR_TARGET_NO_OPEN_ANNOTATIONS"),
    ],
)
async def test_exact_repair_preview_rejects_unmatched_or_stale_identity(
    session: AsyncSession, exact_review: ReviewFixture, invalid: str, code: str,
) -> None:
    world = exact_review
    target = world.target(world.take_a)
    if invalid == "foreign_project":
        other_project, other_shot, actor = await _seed(session)
        target = world.target(await _video(session, other_project, other_shot, actor, "c"))
    elif invalid == "other_shot":
        other_shot = Shot(
            project_id=world.project.id, scene_id=world.shot.scene_id, shot_number=2,
            visual_description="Another shot",
        )
        session.add(other_shot)
        await session.flush()
        target = world.target(await _video(session, world.project, other_shot, world.actor, "c"))
    elif invalid == "wrong_stage":
        target = target.model_copy(update={"stage": "formal_keyframe"})
    elif invalid == "wrong_hash":
        target = target.model_copy(update={"artifact_hash": "f" * 64})
    elif invalid == "old_shot":
        world.shot.version += 1
        await session.flush()
    else:
        await decide_annotation(
            world.project.id, world.shot.id, world.annotation_a,
            AnnotationDecisionBody(status="resolved"), world.actor, session, None,
        )
    with pytest.raises(ConflictError) as caught:
        await get_repair_plan(world.project.id, world.shot.id, world.actor, session, target)
    assert caught.value.details["code"] == code
    assert await _count(session, RepairRequest) == 0


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("hash_changed_in_another_session", "REPAIR_TARGET_STALE"),
        ("shot_changed_in_another_session", "REPAIR_TARGET_STALE"),
        ("annotation_changed_in_another_session", "REPAIR_PLAN_STALE"),
        ("target_swapped_at_confirmation", "REPAIR_PLAN_STALE"),
        ("target_dropped_at_confirmation", "REPAIR_PLAN_STALE"),
    ],
)
async def test_exact_repair_confirmation_revalidates_the_preview(
    session: AsyncSession, exact_review: ReviewFixture, change: str, code: str,
) -> None:
    world = exact_review
    preview = await world.preview(session, world.take_a)
    body = _confirmation(preview, "changed-exact-repair")
    if change == "target_swapped_at_confirmation":
        other = await world.preview(session, world.take_b)
        assert other.annotation_ids == [world.annotation_b]
        body = body.model_copy(update={"target": other.target})
    elif change == "target_dropped_at_confirmation":
        body = body.model_copy(update={"target": None})
    else:
        await session.commit()
        assert session.bind is not None
        async with async_sessionmaker(session.bind, expire_on_commit=False)() as concurrent:
            if change.startswith("hash_"):
                artifact = await concurrent.get(Artifact, world.take_a.id)
                assert artifact is not None
                artifact.content_hash = "d" * 64
            elif change.startswith("shot_"):
                shot = await concurrent.get(Shot, world.shot.id)
                assert shot is not None
                shot.version += 1
            else:
                annotation = await concurrent.get(ReviewAnnotation, world.annotation_a)
                assert annotation is not None
                annotation.note = "A new observation"
            await concurrent.commit()
    with pytest.raises(ConflictError) as caught:
        await world.confirm(session, body)
    assert caught.value.details["code"] == code
    assert await _count(session, RepairRequest) == 0


async def test_exact_repair_retries_return_the_original_receipt_without_mixing_targets(
    session: AsyncSession, exact_review: ReviewFixture,
) -> None:
    world = exact_review
    plan_a = await world.preview(session, world.take_a)
    plan_b = await world.preview(session, world.take_b)
    assert plan_b.annotation_ids == [world.annotation_b]
    assert plan_b.target is not None and plan_b.target.artifact_id == world.take_b.id

    # B can change without invalidating A's confirmed scope.
    note_b = await session.get(ReviewAnnotation, world.annotation_b)
    assert note_b is not None
    note_b.note = "B was edited after preview"
    await session.commit()
    body = _confirmation(plan_a, "same-exact-repair")
    first = await world.confirm(session, body)

    with pytest.raises(ConflictError) as active:
        await world.confirm(
            session, _confirmation(await world.preview(session, world.take_b), "another-repair")
        )
    assert active.value.details["code"] == "REPAIR_ALREADY_ACTIVE"

    world.take_a.content_hash = "f" * 64
    await session.commit()
    assert (await world.confirm(session, body)) == first
    with pytest.raises(ConflictError) as reused:
        await world.confirm(session, body.model_copy(update={"target": plan_b.target}))
    assert reused.value.details["code"] == "REPAIR_REQUEST_REUSED"
    assert await _count(session, RepairRequest) == 1


async def test_legacy_shot_repair_preview_and_receipt_keep_the_original_scope(
    session: AsyncSession, exact_review: ReviewFixture,
) -> None:
    world = exact_review
    plan = await get_repair_plan(world.project.id, world.shot.id, world.actor, session)
    assert plan.target is None and plan.plan_schema_version == 1
    assert set(plan.annotation_ids) == {world.annotation_a, world.annotation_b}
    body = _confirmation(plan, "existing-shot-repair")
    receipt = await world.confirm(session, body)
    assert receipt.target is None and receipt.plan_schema_version == 1
    assert receipt.annotation_ids == plan.annotation_ids
    assert await world.confirm(session, body) == receipt

async def _reject_take_b(
    session: AsyncSession, world: ReviewFixture,
) -> tuple[NodeRun, Artifact]:
    await decide_annotation(
        world.project.id, world.shot.id, world.annotation_b,
        AnnotationDecisionBody(status="resolved"), world.actor, session, None,
    )
    evidence = await _artifact(session, project_id=world.project.id, hash_seed="e")
    run = await _review_run(
        session, project_id=world.project.id, shot_id=world.shot.id, created_by=world.actor.id,
        node_key="video_drift_review", upstream_artifact_id=world.take_b.id,
        review_artifact_id=evidence.id,
    )
    await create_review_decision(
        world.project.id, world.shot.id,
        ReviewDecisionBody(
            artifact_id=world.take_b.id, review_node_run_id=run.id, review_kind="video_drift",
            decision="rejected", reason="右半段服装与已选版本不一致",
            expected_shot_version=world.shot.version,
        ),
        world.actor, session, None, "review:reject-take-b",
    )
    return run, evidence


async def test_rejection_can_preview_exact_repair_without_copying_annotations_or_adopting(
    session: AsyncSession, exact_review: ReviewFixture,
) -> None:
    world = exact_review
    await _reject_take_b(session, world)
    denied = await read_review_summary(
        world.project.id, world.shot.id, world.actor, session, world.take_b.id,
        review_kind="video_drift", stage="formal_video",
    )
    assert denied.decision == "rejected" and "set_formal" not in denied.allowed_actions
    with pytest.raises(ValidationAppError) as cannot_adopt:
        await set_formal_video(
            session, project_id=world.project.id, shot_id=world.shot.id,
            artifact_id=world.take_b.id,
            expected_shot_version=world.shot.version,
        )
    assert cannot_adopt.value.details["reason"] == "REVIEW_DECISION_REJECTED"
    before = {
        cls: await _count(session, cls) for cls in (ReviewAnnotation, NodeRun, ProviderOperation)
    }

    plan = await world.preview(session, world.take_b)
    assert plan.annotation_ids == []
    assert plan.target is not None and plan.target.artifact_id == world.take_b.id
    assert plan.rejection is not None and plan.rejection.reason == denied.decision_reason
    assert plan.suggested_option == "rerun_video"
    assert (await world.preview(session, world.take_b)).plan_hash == plan.plan_hash
    assert await _count(session, RepairRequest) == 0
    receipt = await world.confirm(session, _confirmation(plan, "repair-from-rejection"))
    assert receipt.rejection == plan.rejection and receipt.steps == []
    assert "review_candidate" not in receipt.next_action
    assert world.shot.formal_video_artifact_id == world.take_a.id
    assert receipt.source_formal_artifact_id == world.take_a.id
    for cls, count in before.items():
        assert await _count(session, cls) == count


@pytest.mark.parametrize("changed", ["new_rejection", "approved_again", "evidence_changed"])
async def test_change_to_rejection_invalidates_confirmation_but_not_existing_receipt(
    session: AsyncSession, exact_review: ReviewFixture, changed: str,
) -> None:
    world = exact_review
    run, evidence = await _reject_take_b(session, world)
    plan = await world.preview(session, world.take_b)
    old = _confirmation(plan, "repair:already-confirmed")
    receipt = await world.confirm(session, old)
    before = (await _count(session, NodeRun), await _count(session, ProviderOperation))

    if changed == "evidence_changed":
        evidence.content_hash = "3" * 64
        await session.commit()
    else:
        await create_review_decision(
            world.project.id, world.shot.id,
            ReviewDecisionBody(
                artifact_id=world.take_b.id, review_node_run_id=run.id, review_kind="video_drift",
                decision="approved" if changed == "approved_again" else "rejected",
                reason="重新判断时写了新理由", expected_shot_version=world.shot.version,
            ),
            world.actor, session, None, "review:changed-take-b",
        )

    assert await world.confirm(session, old) == receipt
    with pytest.raises(ConflictError) as stale:
        await world.confirm(session, _confirmation(plan, "repair:new-confirmation"))
    assert stale.value.details["code"] in {
        "REPAIR_PLAN_STALE", "REPAIR_TARGET_NO_OPEN_ANNOTATIONS",
    }
    service = RepairService(session)
    with pytest.raises(ConflictError) as step:
        await service.execute_step(
            project=world.project, user=world.actor, shot_id=world.shot.id, repair_id=receipt.id,
            expected_plan_fingerprint="1" * 64, expected_step_ordinal=1,
            idempotency_key="repair:unsubmitted-step",
        )
    assert step.value.details["code"] == "REPAIR_TARGET_STALE"
    assert (await _count(session, NodeRun), await _count(session, ProviderOperation)) == before
