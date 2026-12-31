"""Repair API command receipts on PostgreSQL, without provider calls."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.api.schemas.projects import (
    RepairCloseBody,
    RepairCreateBody,
    RepairStepExecuteBody,
)
from app.api.schemas.review_editing import ReviewDecisionBody
from app.api.v1.project_repair_steps import execute_repair_step, preview_repair_step
from app.api.v1.projects import close_repair, create_repair, get_repair_plan, read_repair
from app.api.v1.review_editing import create_review_decision
from app.execution.models import NodeRun, ProviderOperation
from app.production.models import RepairRequest, RepairStep
from app.production.repair_service import RepairService
from app.production.repair_target import RepairArtifactTarget
from app.shared.errors import AppError
from pg_support import _alembic, _async_url, _create_database, _drop_database
from pg_support import pytestmark as pytestmark
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.unit.test_repair_staged import _seed, _seed_model_infra
from tests.unit.test_review_gate import _artifact, _review_run


@pytest.mark.asyncio
async def test_repair_receipts_survive_api_commit_and_concurrent_retries():
    dbname = f"dramaforge_repair_{uuid4().hex[:8]}"
    await _create_database(dbname)
    admin = create_async_engine(_async_url(dbname))
    app = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        admin_factory = async_sessionmaker(admin, expire_on_commit=False)
        factory = async_sessionmaker(app, expire_on_commit=False)
        async with admin_factory() as session:
            project, shot, user = await _seed(session)
            _, _, stranger = await _seed(session)
            await _seed_model_infra(session, project=project, user=user)
            plan = await RepairService(session).build_repair_plan(project=project, shot_id=shot.id)
            await session.commit()

        async def scope(session):
            await select_access_scope(
                session, user_id=user.id, workspace_id=project.workspace_id, project_id=project.id
            )

        body = RepairCreateBody(
            repair_option="regenerate_keyframe_then_video",
            plan_hash=plan.plan_hash,
            idempotency_key="pg-repair",
        )

        async def create():
            async with factory() as session:
                await scope(session)
                result = await create_repair(project.id, shot.id, body, user, session, None)
                saved = await read_repair(project.id, shot.id, result.id, user, session)
                assert saved.id == result.id and saved.next_action == result.next_action
                return result

        first, repeated = await asyncio.gather(create(), create())
        assert first.id == repeated.id
        assert first.next_action == "execute_step"
        async with factory() as session:
            await scope(session)
            preview = await preview_repair_step(project.id, shot.id, first.id, user, session)
        command = RepairStepExecuteBody(
            expected_plan_fingerprint=preview.plan.plan_fingerprint,
            expected_compiler_wire_fingerprint=(
                preview.compiler_contract_preview.wire_fingerprint
                if preview.compiler_contract_preview
                else None
            ),
            expected_step_ordinal=1,
            idempotency_key="pg-step",
        )

        async def execute():
            async with factory() as session:
                await scope(session)
                return await execute_repair_step(
                    project.id,
                    shot.id,
                    first.id,
                    command,
                    user,
                    session,
                    None,
                )

        run, duplicate = await asyncio.gather(execute(), execute())
        assert run.node_run_id == duplicate.node_run_id
        assert run.next_action == "wait"
        async with admin_factory() as session:
            assert await session.scalar(select(func.count()).select_from(RepairRequest)) == 1
            assert await session.scalar(select(func.count()).select_from(RepairStep)) == 1
            persisted = await session.get(NodeRun, run.node_run_id)
            assert persisted is not None and persisted.status == "queued"

        async with factory() as session:
            await select_access_scope(session, user_id=stranger.id)
            with pytest.raises(AppError):
                await read_repair(project.id, shot.id, first.id, stranger, session)
        async with factory() as session:
            await scope(session)
            with pytest.raises(AppError) as active:
                await close_repair(
                    project.id,
                    shot.id,
                    first.id,
                    RepairCloseBody(reason="abandoned"),
                    user,
                    session,
                    None,
                )
            assert active.value.details["code"] == "REPAIR_RUN_ACTIVE"
    finally:
        await app.dispose()
        await admin.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
async def test_rejected_keyframe_can_preview_and_confirm_exact_repair_on_postgres():
    dbname = f"dramaforge_repair_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            project, shot, actor = await _seed(session)
            await select_access_scope(
                session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
            )
            original_formal = shot.formal_keyframe_artifact_id
            candidate = await _artifact(session, project_id=project.id)
            generated = await _review_run(
                session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
                node_key="keyframe", review_artifact_id=candidate.id,
            )
            candidate.produced_by_run_id = generated.id
            evidence = await _artifact(
                session, project_id=project.id, artifact_type="document", hash_seed="b",
            )
            review = await _review_run(
                session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
                upstream_artifact_id=candidate.id, review_artifact_id=evidence.id,
            )
            await session.commit()

            reason = "Small wick loop was replaced by a large spool."
            decision = await create_review_decision(
                project.id, shot.id, ReviewDecisionBody(
                    artifact_id=candidate.id, review_node_run_id=review.id,
                    review_kind="identity", decision="rejected", reason=reason,
                    expected_shot_version=shot.version,
                ),
                actor, session, None, "pg-rejected-keyframe",
            )
            target = RepairArtifactTarget(
                artifact_id=candidate.id, stage="formal_keyframe",
                expected_shot_version=shot.version, artifact_hash=candidate.content_hash,
            )
            before_runs = await session.scalar(select(func.count()).select_from(NodeRun))
            plan = await get_repair_plan(project.id, shot.id, actor, session, target)
            assert plan.target is not None and plan.target.artifact_id == candidate.id
            assert plan.rejection is not None and plan.rejection.reason == reason
            assert plan.rejection.decision_id == decision.id
            assert plan.suggested_option == "regenerate_keyframe_then_video"
            assert await session.scalar(select(func.count()).select_from(RepairRequest)) == 0

            receipt = await create_repair(
                project.id, shot.id, RepairCreateBody(
                    repair_option=plan.suggested_option, plan_hash=plan.plan_hash,
                    idempotency_key="pg-exact-repair", target=plan.target,
                ),
                actor, session, None,
            )
            assert receipt.target == plan.target and receipt.rejection == plan.rejection
            assert not receipt.steps
            await session.refresh(shot)
            assert shot.formal_keyframe_artifact_id == original_formal
            assert await session.scalar(select(func.count()).select_from(NodeRun)) == before_runs
            assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0
    finally:
        await engine.dispose()
        await _drop_database(dbname)
