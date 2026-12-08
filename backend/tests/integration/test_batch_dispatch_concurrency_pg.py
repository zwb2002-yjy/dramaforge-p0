"""PostgreSQL proof: batch paid-dispatch serialization (backend-review N-05/S3).

Runs the real migration chain and the real advisory-lock path. Two concurrent
dispatches of the same confirmed preview -- with different batch keys -- may
create the authorized runs exactly once; the loser is rejected, never billed
twice. This test never performs a Provider call.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.assets.models import Episode, Scene, Shot
from app.execution.models import NodeRun
from app.production.application import batch_production as batch
from app.shared.errors import ConflictError
from app.shared.security import hash_password
from model_infra_fixture import seed_model_infra
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def _seed(factory) -> tuple[object, object, object, object]:
    """Register an owner, workspace, project and one image shot; return ids."""

    async with factory() as session:
        user = User(
            email=f"pgbatch-{uuid4().hex}@example.com",
            display_name="PG Batch",
            password_hash=hash_password("x"),
        )
        session.add(user)
        await session.flush()
        workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
        session.add(workspace)
        await session.flush()
        project = Project(
            workspace_id=workspace.id,
            name="Batch Concurrency",
            aspect_ratio="9:16",
            budget_limit=0,
            allow_external_cloud=True,
        )
        session.add(project)
        await session.flush()
        await seed_model_infra(session, project=project, user=user)
        episode = Episode(
            project_id=project.id, episode_number=1, title="E1", synopsis=""
        )
        session.add(episode)
        await session.flush()
        scene = Scene(
            episode_id=episode.id,
            scene_number=1,
            location_name="Studio",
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
            visual_description="A pg batch image shot",
            image_prompt="character walks into frame",
        )
        session.add(shot)
        await session.commit()
        return project.id, workspace.id, user.id, shot.id


async def _dispatch(factory, *, project_id, workspace_id, actor_id, body):
    """Run one authenticated dispatch inside its own session and RLS scope."""

    async with factory() as session:
        await select_access_scope(
            session, user_id=actor_id, workspace_id=workspace_id, project_id=project_id
        )
        actor = await session.get(User, actor_id)
        assert actor is not None
        result = await batch.dispatch_batch_production(
            project_id,
            batch.BatchProductionDispatchBody(**body),
            actor,
            session,
        )
        await session.commit()
        return result


@pytest.mark.asyncio
async def test_fill_skips_successful_candidate_before_formal_selection():
    from app.execution.models import ProviderOperation
    from tests.unit.test_formal_selection import _make_keyframe_artifact

    dbname = f"dramaforge_fill_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        project_id, workspace_id, actor_id, shot_id = await _seed(factory)
        async with factory() as session:
            project = await session.get(Project, project_id)
            actor = await session.get(User, actor_id)
            await _make_keyframe_artifact(session, project=project, shot_id=shot_id, user=actor)
            await session.commit()
        async with factory() as session:
            await select_access_scope(
                session, user_id=actor_id, workspace_id=workspace_id, project_id=project_id,
            )
            project = await session.get(Project, project_id)
            preview, prepared = await batch.prepare_batch(
                session, project=project, user_id=actor_id, stage="image_keyframe", scene_id=None,
            )
            assert preview.ready_count == 0
            assert preview.skipped_count == 1
            assert preview.items[0].reason == "CANDIDATE_AWAITING_REVIEW"
            assert prepared == {}
            actor = await session.get(User, actor_id)
            todos = await batch.read_production_todos(project_id, actor, session)
            assert todos.counts == {"awaiting_review": 1}
            assert list((await session.scalars(select(ProviderOperation))).all()) == []
    finally:
        await engine.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
async def test_concurrent_dispatch_same_preview_authorizes_once():
    """Two concurrent dispatches of one confirmed preview authorize once."""

    dbname = f"dramaforge_pb_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        project_id, workspace_id, actor_id, shot_id = await _seed(factory)

        # Freeze the exact confirmed preview once, through the real service.
        async with factory() as session:
            await select_access_scope(
                session,
                user_id=actor_id,
                workspace_id=workspace_id,
                project_id=project_id,
            )
            project = await session.get(Project, project_id)
            assert project is not None
            preview, prepared = await batch.prepare_batch(
                session,
                project=project,
                user_id=actor_id,
                stage="image_keyframe",
                scene_id=None,
            )
            await session.commit()
            assert preview.ready_count == 1
            assert shot_id in prepared

        body = {
            "stage": "image_keyframe",
            "scene_id": None,
            "preview_fingerprint": preview.fingerprint,
            "batch_key": "concurrent-first",
            "max_provider_calls": 1,
            "owner_authorized": True,
        }
        other_body = {**body, "batch_key": "concurrent-second"}

        results = await asyncio.gather(
            _dispatch(
                factory,
                project_id=project_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                body=body,
            ),
            _dispatch(
                factory,
                project_id=project_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                body=other_body,
            ),
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, ConflictError)]
        assert len(successes) == 1, [repr(r) for r in results]
        assert len(conflicts) == 1, [repr(r) for r in results]
        assert conflicts[0].details["code"] == "BATCH_PREVIEW_ALREADY_AUTHORIZED"

        # Exactly one batch media run exists for this project; the pure
        # upstream runs the pipeline requires are queued but un-billed.
        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(NodeRun).where(NodeRun.project_id == project_id)
                    )
                ).all()
            )
        batch_runs = [
            row
            for row in rows
            if "batch:" in (row.idempotency_key or "")
        ]
        assert len(batch_runs) == 1
        assert batch_runs[0].status == "queued"
        authorization = (batch_runs[0].input_snapshot or {}).get("paid_authorization")
        assert authorization is not None
        assert authorization["authorized_call_count"] == 1
        assert authorization["preview_fingerprint"] == preview.fingerprint
    finally:
        await engine.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
async def test_sequential_replay_same_key_returns_frozen_receipts():
    """A same-key replay returns the frozen receipts without new runs."""

    dbname = f"dramaforge_pb_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        project_id, workspace_id, actor_id, _shot_id = await _seed(factory)

        async with factory() as session:
            await select_access_scope(
                session,
                user_id=actor_id,
                workspace_id=workspace_id,
                project_id=project_id,
            )
            project = await session.get(Project, project_id)
            assert project is not None
            preview, _prepared = await batch.prepare_batch(
                session,
                project=project,
                user_id=actor_id,
                stage="image_keyframe",
                scene_id=None,
            )
            await session.commit()

        body = {
            "stage": "image_keyframe",
            "scene_id": None,
            "preview_fingerprint": preview.fingerprint,
            "batch_key": "replay-key",
            "max_provider_calls": 1,
            "owner_authorized": True,
        }
        first = await _dispatch(
            factory,
            project_id=project_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            body=body,
        )
        # Capture the frozen authorization timestamp before the replay.
        async def _read_authorization() -> dict | None:
            async with factory() as session:
                rows = list(
                    (
                        await session.scalars(
                            select(NodeRun).where(NodeRun.project_id == project_id)
                        )
                    ).all()
                )
                batch_rows = [
                    row
                    for row in rows
                    if "batch:" in (row.idempotency_key or "")
                ]
                assert len(batch_rows) == 1
                return (batch_rows[0].input_snapshot or {}).get("paid_authorization")

        frozen_authorization = await _read_authorization()
        assert frozen_authorization is not None
        assert frozen_authorization["authorized_at"]

        replay = await _dispatch(
            factory,
            project_id=project_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            body=body,
        )
        assert first.node_run_ids == replay.node_run_ids
        assert first.accepted_count == replay.accepted_count == 1

        replayed_authorization = await _read_authorization()
        # The replay returned the frozen receipt and did not overwrite the
        # authorization facts (AGENTS.md: reuse facts frozen at creation).
        assert replayed_authorization == frozen_authorization
    finally:
        await engine.dispose()
        await _drop_database(dbname)


@pytest.mark.asyncio
async def test_confirmed_director_batch_observes_the_same_queued_workbench_run():
    from app.access.project_data_policy import ProjectDataPolicy
    from app.access.work_scopes import list_pending_business_flow_scopes
    from app.contracts.director_shot_batch import ShotBatchApproval, ShotBatchProposalInput
    from app.director.assistant_models import DirectorThread
    from app.director.business_flow_models import DirectorBusinessFlowInstance
    from app.director.business_flow_worker import execute_business_flow
    from app.director.master_runs import MasterRunService
    from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
    from app.director.turn_models import DirectorTurn
    from app.execution.models import ProviderOperation
    from app.providers.destinations import DestinationService, destination_configuration_hash
    from app.providers.model_profiles.orm import ProductionModelProfile
    from app.providers.models import ProviderConnection, ProviderModelBinding
    from app.workers.planned_dispatch import require_planned_node_run

    dbname = f"dramaforge_director_batch_{uuid4().hex[:8]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        project_id, workspace_id, actor_id, shot_id = await _seed(factory)
        async with factory() as session:
            await select_access_scope(
                session, user_id=actor_id, workspace_id=workspace_id, project_id=project_id,
            )
            project = await session.get(Project, project_id)
            actor = await session.get(User, actor_id)
            workspace = await session.get(Workspace, workspace_id)
            profile = await session.scalar(select(ProductionModelProfile).where(
                ProductionModelProfile.project_id == project_id,
            ))
            assert profile is not None
            binding = await session.get(ProviderModelBinding, profile.image_model_binding_id)
            assert binding is not None
            connection = await session.get(ProviderConnection, binding.connection_id)
            assert project is not None and actor is not None and workspace is not None
            assert connection is not None
            destinations = DestinationService(session, actor=actor, workspace=workspace)
            destination = await destinations.declare(
                binding_ref=str(binding.id), expected_revision=0,
                expected_configuration_hash=destination_configuration_hash(binding, connection),
                processing_location="external", purposes=["image_generation"],
            )
            await ProjectDataPolicy(session, actor=actor, project=project).put(
                expected_revision=0, mode="allowlisted",
                allowed_destination_revision_ids=[str(destination.id)],
                allowed_purposes=["image_generation"],
            )
            thread = DirectorThread(
                project_id=project_id, scope_type="project", scope_entity_id=project_id,
                created_by=actor_id,
            )
            session.add(thread)
            await session.flush()
            turn = DirectorTurn(
                project_id=project_id, workspace_id=workspace_id, actor_id=actor_id,
                thread_id=thread.id, turn_kind="agent", scope_type="project",
                scope_entity_id=project_id, request_key="test-director-batch", status="thinking",
                context_hash="0" * 64,
            )
            session.add(turn)
            await session.flush()
            service = MasterRunService(session, actor=actor, project=project)
            await service.create_for_origin_turn(turn_id=turn.id, goal="补齐镜头关键帧")
            selection = ShotBatchProposalInput.model_validate({
                "stage": "image_keyframe", "max_provider_calls": 1,
                "shots": [{"shot_id": shot_id, "expected_shot_version": 1}],
            })
            plan, proposal_id = await service.propose_shot_batch(turn, selection=selection)
            assert not list(await session.scalars(select(NodeRun)))
            result = await ProposalService(session, actor=actor).partial_apply(
                project=project, proposal_id=proposal_id,
                apply_input=PartialApplyInput(
                    decisions=[ProposalDecision(item_id=plan.decision_ref, decision="accepted")],
                    shot_batch_approval=ShotBatchApproval(
                        plan_hash=plan.plan_hash, max_provider_calls=1,
                    ),
                ),
            )
            assert result.accepted == [plan.decision_ref], result.failed
            instance_id = await session.scalar(select(DirectorBusinessFlowInstance.id))
            assert instance_id is not None
            await session.commit()

        first = await execute_business_flow(factory, instance_id=instance_id)
        assert first["status"] == "waiting", first
        assert first["wait_reason"] == "production_pending"
        second = await execute_business_flow(factory, instance_id=instance_id)
        assert second["status"] == "waiting", second
        async with factory() as session:
            assert instance_id in dict(await list_pending_business_flow_scopes(session, limit=10))
            await select_access_scope(
                session, user_id=actor_id, workspace_id=workspace_id, project_id=project_id,
            )
            run, = list(await session.scalars(select(NodeRun).where(
                NodeRun.input_snapshot["planned_execution"].is_not(None),
                NodeRun.input_snapshot["node_key"].as_string() == "keyframe",
            )))
            assert run.status == "queued"
            assert not list(await session.scalars(select(ProviderOperation)))
            await require_planned_node_run(session, run)
    finally:
        await engine.dispose()
        await _drop_database(dbname)
