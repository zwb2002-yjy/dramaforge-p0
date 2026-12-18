"""P2.4 red specification: a repair must preserve the exact review Artifact."""

from decimal import Decimal
from uuid import UUID

from app.api.schemas.projects import RepairCreateBody
from app.api.schemas.review_editing import AnnotationCreateBody
from app.api.v1.projects import create_repair, get_repair_plan
from app.api.v1.review_editing import create_annotation, read_review_summary
from app.execution.models import NodeRun, ProviderOperation
from sqlalchemy.ext.asyncio import AsyncSession
from tests.unit.test_repair_staged import _count, _seed
from tests.unit.test_review_gate import _artifact, _review_run


async def test_repair_from_exact_review_keeps_only_that_artifacts_annotations(
    session: AsyncSession,
) -> None:
    project, shot, actor = await _seed(session)
    take_a = await _artifact(
        session, project_id=project.id, artifact_type="video", hash_seed="a"
    )
    take_b = await _artifact(
        session, project_id=project.id, artifact_type="video", hash_seed="b"
    )
    shot.formal_video_artifact_id = take_a.id
    annotation_owners: dict[UUID, str] = {}
    for label, clip in (("A", take_a), ("B", take_b)):
        generated = await _review_run(
            session,
            project_id=project.id,
            shot_id=shot.id,
            created_by=actor.id,
            node_key="video",
            review_artifact_id=clip.id,
        )
        clip.produced_by_run_id = generated.id
        clip.duration_seconds = Decimal("4")
        annotation = await create_annotation(
            project.id,
            shot.id,
            AnnotationCreateBody(
                artifact_id=clip.id,
                target_kind="video_time",
                time_start=Decimal("1"),
                note=f"Open timing issue on take {label}",
                severity="warning",
            ),
            actor,
            session,
            None,
        )
        assert annotation.artifact_id == clip.id and annotation.status == "open"
        annotation_owners[annotation.id] = label

    review = await read_review_summary(
        project.id,
        shot.id,
        actor,
        session,
        take_a.id,
        review_kind="video_drift",
        stage="formal_video",
    )
    assert review.shot_id == shot.id and review.artifact_id == take_a.id

    # Follow the existing ReviewWorkspace requests. They currently carry only the Shot.
    before = (await _count(session, NodeRun), await _count(session, ProviderOperation))
    preview = await get_repair_plan(project.id, shot.id, actor, session)
    receipt = await create_repair(
        project.id,
        shot.id,
        RepairCreateBody(
            repair_option=preview.suggested_option,
            plan_hash=preview.plan_hash,
            idempotency_key="repair-exact-take-a",
        ),
        actor,
        session,
        None,
    )
    assert receipt.plan_hash == preview.plan_hash
    assert not receipt.steps
    assert (await _count(session, NodeRun), await _count(session, ProviderOperation)) == before

    assert {
        "preview": sorted(annotation_owners[item] for item in preview.annotation_ids),
        "confirmation": sorted(annotation_owners[item] for item in receipt.annotation_ids),
    } == {"preview": ["A"], "confirmation": ["A"]}
