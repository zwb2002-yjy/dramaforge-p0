"""R4a durable Director turn lifecycle, bounds, and recovery."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.api.director_turn_list import list_turn_summaries
from app.assets.models import Episode, Scene, Shot
from app.director.agent_sources import read_formal_story_refs
from app.director.story_proposal import get_or_create_project_thread
from app.director.text_transport import DirectorTextRuntimeAdapter
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.events.models import EventLog
from app.execution.models import NodeRun
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import media_execution_hash
from app.shared.security import hash_password
from app.shared.story_provenance import (
    SHOT_SUGGESTION_DISCARDED_EVENT,
    SHOT_SUGGESTION_SAVED_EVENT,
    SHOT_SUGGESTION_SELECTED_EVENT,
    DetachedShotReadRef,
    ShotSuggestionDesignSaved,
    ShotSuggestionDraftRef,
    StoryEntityVersion,
)
from app.workbench.shot_service import ShotDesignService
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _seed(session: AsyncSession) -> tuple[Project, User, Shot]:
    user = User(
        email=f"turn-{uuid4().hex}@example.com",
        display_name="Turn owner",
        password_hash=hash_password("x"),
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name=f"P-{uuid4().hex[:8]}",
        aspect_ratio="9:16",
        budget_limit=0,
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
        synopsis="",
    )
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id,
        scene_id=scene.id,
        shot_number=1,
        version=1,
        visual_description="A saved shot",
        image_prompt="saved image prompt",
        video_prompt="saved video prompt",
    )
    session.add(shot)
    await session.flush()
    return project, user, shot


@pytest.mark.asyncio
async def test_create_is_idempotent_and_claim_is_revision_atomic(session: AsyncSession) -> None:
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    context = {"shot_id": str(shot.id), "shot_version": shot.version}
    turn, created = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:one",
        context_snapshot=context,
        input_versions={"shot": shot.version},
        intent_snapshot={"goal": "analyze saved shot"},
        max_steps=2,
    )
    replay, replay_created = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:one",
        context_snapshot=context,
    )
    assert created is True
    assert replay_created is False
    assert replay.id == turn.id
    with pytest.raises(ConflictError) as reused:
        await service.create_or_get(
            project=project,
            actor=user,
            scope_type="shot",
            scope_entity_id=shot.id,
            request_key="director-cycle:one",
            context_snapshot={**context, "shot_version": shot.version + 1},
        )
    assert reused.value.details["code"] == "DIRECTOR_REQUEST_KEY_REUSED"

    claimed = await service.claim(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
    )
    assert claimed.status == "thinking"
    assert claimed.step_count == 1
    assert claimed.revision == 2
    with pytest.raises(ConflictError) as duplicate_claim:
        await service.claim(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=1,
        )
    assert duplicate_claim.value.details["code"] == "DIRECTOR_TURN_CLAIM_CONFLICT"


@pytest.mark.asyncio
async def test_recovery_fails_unknown_text_submission_once_without_media_write(
    session: AsyncSession,
) -> None:
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    turn, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:unknown",
        context_snapshot={"shot_version": shot.version},
    )
    await service.claim(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
    )
    await service.compare_and_set(
        turn=turn,
        expected_statuses=("thinking",),
        target_status="thinking",
        updates={"transport_status": "submission_started", "wait_reason": "text_model"},
    )

    recovered = await service.recover_interrupted(
        project_id=project.id,
        turn_id=turn.id,
    )
    recovered_revision = recovered.revision
    assert recovered.status == "failed"
    assert recovered.transport_status == "unknown_submission"
    assert recovered.wait_reason == "text_submission_unknown"
    assert "automatic replay is forbidden" in str(recovered.last_error)
    second = await service.recover_interrupted(project_id=project.id, turn_id=turn.id)
    assert second.revision == recovered_revision
    assert (await session.execute(select(NodeRun))).scalars().all() == []


@pytest.mark.asyncio
async def test_recovery_stales_unbound_turn_without_legacy_coordination(
    session: AsyncSession,
) -> None:
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    turn, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:unbound",
        context_snapshot={"shot_version": shot.version},
    )

    recovered = await service.recover_interrupted(
        project_id=project.id,
        turn_id=turn.id,
    )
    assert recovered.status == "stale"
    assert recovered.wait_reason == "runtime_binding_missing"
    assert "legacy coordination is not resumed" in str(recovered.last_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["awaiting_execution", "awaiting_user"])
async def test_worker_reconciliation_stales_unbound_turn_without_replaying_production(
    session: AsyncSession, monkeypatch, status: str
) -> None:
    from unittest.mock import AsyncMock

    from app.director.runtime.reconcile import DirectorRuntimeFactReconciler
    from app.workers import jobs

    project, user, shot = await _seed(session)
    turn, _ = await DirectorTurnService(session).create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key=f"worker-unbound:{status}",
        context_snapshot={"shot_version": shot.version},
    )
    turn.status = status
    turn.node_run_ids = [str(uuid4())]
    revision = turn.revision
    await session.commit()
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: factory)
    runtime_reconcile = AsyncMock()
    monkeypatch.setattr(DirectorRuntimeFactReconciler, "reconcile", runtime_reconcile)

    result = await jobs.reconcile_waiting_director_turns({})
    assert result == {"reconciled": 1, "unchanged": 0, "failed": 0}
    await session.refresh(turn)
    assert turn.status == "stale"
    assert turn.wait_reason == "runtime_binding_missing"
    assert turn.revision == revision + 1
    runtime_reconcile.assert_not_awaited()
    assert (await session.execute(select(NodeRun))).scalars().all() == []

    second = await jobs.reconcile_waiting_director_turns({})
    assert second == {"reconciled": 0, "unchanged": 0, "failed": 0}
    await session.refresh(turn)
    assert turn.revision == revision + 1


@pytest.mark.asyncio
async def test_deadline_and_step_limit_are_readable_terminal_stops(session: AsyncSession) -> None:
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    expired, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:expired",
        context_snapshot={"kind": "expired"},
        deadline=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(ConflictError) as deadline_error:
        await service.claim(
            project_id=project.id,
            turn_id=expired.id,
            expected_revision=expired.revision,
        )
    assert deadline_error.value.details["wait_reason"] == "deadline_exceeded"
    await session.refresh(expired)
    assert expired.status == "failed"

    exhausted = DirectorTurn(
        workspace_id=project.workspace_id,
        project_id=project.id,
        actor_id=user.id,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:exhausted",
        context_hash="f" * 64,
        request_summary={"max_steps": 1},
        status="queued",
        step_count=1,
        deadline=datetime.now(UTC) + timedelta(hours=1),
    )
    session.add(exhausted)
    await session.flush()
    with pytest.raises(ConflictError) as step_error:
        await service.claim(
            project_id=project.id,
            turn_id=exhausted.id,
            expected_revision=exhausted.revision,
        )
    assert step_error.value.details["wait_reason"] == "step_limit_reached"


@pytest.mark.asyncio
async def test_user_shot_save_marks_active_turn_stale_and_late_state_cannot_revive(
    session: AsyncSession,
) -> None:
    project, user, shot = await _seed(session)
    turns = DirectorTurnService(session)
    turn, _ = await turns.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:user-edit",
        context_snapshot={"shot_version": shot.version},
    )
    await turns.claim(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
    )
    updated = await ShotDesignService(
        session, save_effects_factory=DirectorTurnService,
    ).update_shot_design(
        project_id=project.id,
        shot_id=shot.id,
        actor=user,
        expected_version=shot.version,
        video_prompt="new user-owned video prompt",
    )
    await session.refresh(turn)
    assert updated.video_prompt == "new user-owned video prompt"
    assert turn.status == "stale"
    assert turn.wait_reason == "context_changed"
    with pytest.raises(ValidationAppError):
        await DirectorTextRuntimeAdapter(session).mark_awaiting_user(turn)
    await session.refresh(turn)
    assert turn.status == "stale"
    assert updated.video_prompt == "new user-owned video prompt"


@pytest.mark.asyncio
async def test_stop_and_read_preserve_links_and_do_not_cancel_media(session: AsyncSession) -> None:
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    turn, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="director-cycle:stop",
        context_snapshot={"shot_version": shot.version},
    )
    turn.node_run_ids = [str(uuid4())]
    turn.dispatched_command_key = "workbench:existing-command"
    await session.flush()
    stopped = await service.stop(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
    )
    assert stopped.status == "cancelled"
    assert stopped.wait_reason == "user_stopped"
    assert stopped.node_run_ids == turn.node_run_ids
    [listed] = await list_turn_summaries(
        session,
        project_id=project.id,
        scope_type="shot",
        scope_entity_id=shot.id,
        limit=10,
    )
    assert listed.id == turn.id
    assert listed.status == "cancelled" and listed.wait_reason == "user_stopped"
    assert [str(run_id) for run_id in listed.node_run_ids] == turn.node_run_ids
    same = await service.stop(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=stopped.revision,
    )
    assert same.revision == stopped.revision


@pytest.mark.asyncio
async def test_independent_worker_runs_director_restart_recovery(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from app.contracts.agent import MAX_AGENT_DEADLINE_SECONDS
    from app.workers import director
    from app.workers.default import WorkerSettings as ProductionWorker
    from app.workers.jobs import (
        JOB_FUNCTIONS,
        reconcile_waiting_director_turns,
        recover_interrupted_director_turns,
    )
    from arq.worker import func

    assert recover_interrupted_director_turns not in JOB_FUNCTIONS
    assert reconcile_waiting_director_turns not in JOB_FUNCTIONS
    assert not getattr(ProductionWorker, "cron_jobs", [])
    assert recover_interrupted_director_turns in director.WorkerSettings.functions
    assert reconcile_waiting_director_turns in director.WorkerSettings.functions
    agent_job = next(
        job for registered in director.WorkerSettings.functions
        if (job := func(registered)).coroutine is director.execute_agent_turn
    )
    assert (agent_job.timeout_s or director.WorkerSettings.job_timeout) > MAX_AGENT_DEADLINE_SECONDS
    assert reconcile_waiting_director_turns in [
        job.coroutine for job in director.WorkerSettings.cron_jobs
    ]
    recovery = AsyncMock()
    monkeypatch.setattr(director, "recover_interrupted_director_turns", recovery)
    await ProductionWorker.on_startup({})
    recovery.assert_not_awaited()
    ctx = {"redis": object()}
    await director.WorkerSettings.on_startup(ctx)
    recovery.assert_awaited_once_with(ctx)
    assert isinstance(ctx["director_consumer"], director.DirectorEventConsumer)


async def _decision_turn(session: AsyncSession):
    project, user, shot = await _seed(session)
    context = {"shot": str(shot.id), "version": shot.version, "instruction": "restrained"}
    service = DirectorTurnService(session)
    turn, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="decision:one",
        context_snapshot=context,
        input_versions={"shot": shot.version},
    )
    turn.status = "awaiting_user"
    turn.request_summary = {"task": "shot_director_suggestion", "max_steps": 4}
    turn.output_snapshot = {
        "base_shot_version": shot.version,
        "suggested_director_state": {"mood": "quiet"},
        "suggested_image_prompt": "new image",
        "suggested_video_prompt": "new video",
    }
    turn.output_hash = media_execution_hash(turn.output_snapshot)
    turn.transport_status = "succeeded"
    from app.director.runtime.versions import WORKFLOW_STEPS, engine_version

    turn.engine_version = engine_version(WORKFLOW_STEPS)
    turn.state_schema_version = WORKFLOW_STEPS
    turn.runtime_execution_id = uuid4()
    turn.runtime_revision = 1
    await session.flush()
    return project, user, shot, turn, context


@pytest.mark.asyncio
async def test_detached_suggestion_decision_is_durable_and_leaves_design_unsaved(
    session: AsyncSession,
):
    project, _user, shot, turn, _context = await _decision_turn(session)
    service = DirectorTurnService(session)
    revision = turn.revision
    result = await service.record_user_decision(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=revision,
        decision="accept",
        accepted_operation_indices=[0],
    )
    await session.commit()
    await session.refresh(turn)
    audit = turn.response_summary["user_decision"]
    assert audit["accepted_operation_indices"] == [0]
    assert audit["rejected_operation_indices"] == []
    await service.assert_context_not_rejected(project_id=project.id, context_hash=turn.context_hash)
    assert turn.wait_reason == "runtime_decision_pending"
    assert shot.version == 1
    assert shot.image_prompt == "saved image prompt"
    assert shot.video_prompt == "saved video prompt"
    assert shot.formal_video_artifact_id is None
    revision_before_replay = result.revision
    replay = await service.record_user_decision(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=revision,
        decision="accept",
        accepted_operation_indices=[0],
    )
    assert replay.revision == revision_before_replay
    with pytest.raises(ConflictError, match="different explicit decision"):
        await service.record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="reject",
            accepted_operation_indices=[],
        )
    assert list((await session.execute(select(NodeRun))).scalars()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("save", [True, False])
async def test_detached_design_save_and_discard_keep_original_decision(
    session: AsyncSession, save: bool,
) -> None:
    project, user, shot, turn, _context = await _decision_turn(session)
    thread = await get_or_create_project_thread(session, project_id=project.id, actor=user)
    turn.thread_id = thread.id
    turn.response_summary = {"source_basis": {"version": "agent_source_basis_v1", "origins": []}}
    await session.flush()
    turns = DirectorTurnService(session)
    initial_turn_revision = turn.revision
    accepted = await turns.record_user_decision(
        project_id=project.id, turn_id=turn.id, expected_revision=initial_turn_revision,
        decision="accept", accepted_operation_indices=[0],
    )
    accepted_revision = accepted.revision
    decision = accepted.response_summary["user_decision"]
    replayed = await turns.record_user_decision(
        project_id=project.id, turn_id=turn.id, expected_revision=initial_turn_revision,
        decision="accept", accepted_operation_indices=[0],
    )
    assert replayed.revision == accepted_revision
    assert turn.output_hash is not None
    ref = ShotSuggestionDraftRef(turn_id=turn.id, output_hash=turn.output_hash)
    wrong = ShotSuggestionDraftRef(turn_id=turn.id, output_hash="a" * 64)
    design = ShotDesignService(session, save_effects_factory=DirectorTurnService)
    for supplied, code in (
        (None, "SHOT_SUGGESTION_DRAFT_REQUIRED"), (wrong, "SHOT_SUGGESTION_DRAFT_STALE"),
    ):
        with pytest.raises(ConflictError) as refused:
            await design.update_shot_design(
                project_id=project.id, shot_id=shot.id, actor=user, expected_version=1,
                image_prompt="new image", suggestion=supplied,
            )
        assert refused.value.details["code"] == code
    assert shot.version == 1 and shot.image_prompt == "saved image prompt"

    if save:
        workflow, _ = await turns.create_or_get(
            project=project, actor=user, scope_type="shot", scope_entity_id=shot.id,
            request_key="other-workflow", context_snapshot={"shot_version": shot.version},
        )
        original_workflow_revision = workflow.revision
        save_receipt = select(EventLog.event_id).where(
            EventLog.project_id == project.id, EventLog.aggregate_id == shot.id,
            EventLog.event_type == SHOT_SUGGESTION_SAVED_EVENT,
        )
        async with session.begin_nested() as savepoint:
            await design.update_shot_design(
                project_id=project.id, shot_id=shot.id, actor=user, expected_version=1,
                image_prompt="new image", video_prompt="saved video prompt", suggestion=ref,
            )
            await session.refresh(workflow)
            assert shot.version == 2
            assert workflow.status == "stale"
            assert workflow.revision == original_workflow_revision + 1
            assert await session.scalar(save_receipt) is not None
            await savepoint.rollback()

        await session.refresh(shot)
        await session.refresh(workflow)
        assert shot.version == 1 and shot.image_prompt == "saved image prompt"
        assert workflow.status == "queued" and workflow.revision == original_workflow_revision
        assert await session.scalar(save_receipt) is None
        await design.update_shot_design(
            project_id=project.id, shot_id=shot.id, actor=user, expected_version=1,
            image_prompt="new image", video_prompt="saved video prompt", suggestion=ref,
        )
    await session.refresh(turn)
    for _ in range(2):
        await turns.discard_selected_shot_suggestion(
            project_id=project.id, turn_id=turn.id, actor_id=user.id,
            expected_revision=turn.revision,
        )
    await session.commit()
    events = list(await session.scalars(select(EventLog).where(
        EventLog.project_id == project.id, EventLog.aggregate_id == shot.id,
    )))
    terminal = SHOT_SUGGESTION_SAVED_EVENT if save else SHOT_SUGGESTION_DISCARDED_EVENT
    assert len(events) == 2 and {event.event_type for event in events} == {
        SHOT_SUGGESTION_SELECTED_EVENT, terminal,
    }
    [selected] = [event for event in events if event.event_type == SHOT_SUGGESTION_SELECTED_EVENT]
    [finished] = [event for event in events if event.event_type == terminal]
    assert finished.payload["selection_event_id"] == str(selected.event_id)
    assert turn.response_summary["user_decision"] == decision
    member = StoryEntityVersion(kind="shot", id=shot.id, version=shot.version)
    refs = await read_formal_story_refs(
        session, project=project, actor_id=user.id, members=[member],
    )
    if save:
        assert shot.version == 2 and shot.image_prompt == "new image"
        saved = ShotSuggestionDesignSaved.model_validate(finished.payload)
        assert saved.target == member and saved.ref == ref
        assert saved.prompt_hashes == {"image_prompt": media_execution_hash(shot.image_prompt)}
        [source] = refs
        assert isinstance(source, DetachedShotReadRef) and source.save_event_id == finished.event_id
    else:
        assert shot.version == 1 and shot.image_prompt == "saved image prompt"
        assert not refs


@pytest.mark.asyncio
async def test_rejection_closes_inflight_siblings_and_blocks_new_key_same_context(session):
    project, user, shot, turn, context = await _decision_turn(session)
    service = DirectorTurnService(session)
    sibling, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="decision:sibling",
        context_snapshot=context,
    )
    await service.record_user_decision(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
        decision="reject",
        accepted_operation_indices=[],
    )
    await session.commit()
    await session.refresh(sibling)
    assert sibling.status == "stale"
    assert turn.status == "awaiting_user"
    with pytest.raises(ConflictError) as rejected:
        await service.create_or_get(
            project=project,
            actor=user,
            scope_type="shot",
            scope_entity_id=shot.id,
            request_key="decision:new-key",
            context_snapshot=context,
        )
    assert rejected.value.details["code"] == "DIRECTOR_CONTEXT_REJECTED"
    changed, created = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="decision:changed",
        context_snapshot={**context, "instruction": "wide"},
    )
    assert created and changed.status == "queued"


@pytest.mark.asyncio
async def test_unbound_detached_decision_is_rejected(session: AsyncSession):
    project, _user, _shot, turn, _context = await _decision_turn(session)
    turn.engine_version = None
    turn.state_schema_version = None
    turn.runtime_execution_id = None
    turn.runtime_revision = None
    await session.flush()
    with pytest.raises(ValidationAppError) as blocked:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="reject",
            accepted_operation_indices=[],
        )
    assert blocked.value.details["code"] == "DIRECTOR_RUNTIME_BINDING_REQUIRED"


@pytest.mark.asyncio
@pytest.mark.parametrize("indices", [[], [1], [-1], [0, 0], [True]])
async def test_invalid_decision_indices_fail_before_mutation(session, indices):
    project, _user, _shot, turn, _context = await _decision_turn(session)
    with pytest.raises(ValidationAppError) as invalid:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="accept",
            accepted_operation_indices=indices,
        )
    assert invalid.value.details["code"] == "DIRECTOR_DECISION_INVALID"
    assert "user_decision" not in turn.response_summary


@pytest.mark.asyncio
async def test_accept_rechecks_canonical_shot_version(session):
    project, _user, shot, turn, _context = await _decision_turn(session)
    shot.version += 1
    await session.flush()
    with pytest.raises(ConflictError) as stale:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="accept",
            accepted_operation_indices=[0],
        )
    assert stale.value.details["code"] == "DIRECTOR_DECISION_STALE"
    assert "user_decision" not in turn.response_summary


@pytest.mark.asyncio
async def test_claim_after_reload_uses_database_deadline_predicate(session):
    project, user, shot = await _seed(session)
    service = DirectorTurnService(session)
    turn, _ = await service.create_or_get(
        project=project,
        actor=user,
        scope_type="shot",
        scope_entity_id=shot.id,
        request_key="claim:reload",
        context_snapshot={"shot": str(shot.id)},
    )
    await session.commit()
    await session.refresh(turn)
    # SQLite reloads DateTime without a tz offset. SQL must evaluate the
    # deadline predicate, not SQLAlchemy's Python identity-map evaluator.
    claimed = await service.claim(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
    )
    assert claimed.status == "thinking"
    assert claimed.step_count == 1


@pytest.mark.asyncio
async def test_text_decision_cannot_replace_a_production_confirmation(session):
    project, _user, _shot, turn, _context = await _decision_turn(session)
    turn.node_run_ids = [str(uuid4())]
    await session.flush()
    with pytest.raises(ValidationAppError) as unsupported:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="reject",
            accepted_operation_indices=[],
        )
    assert unsupported.value.details["code"] == "DIRECTOR_DECISION_UNSUPPORTED"
    assert turn.status == "awaiting_user"


@pytest.mark.asyncio
async def test_retired_recommendation_history_cannot_record_a_new_decision(session):
    project, _user, shot, turn, _context = await _decision_turn(session)
    turn.request_summary = {"task": "shot_director_recommendation", "max_steps": 4}
    turn.output_snapshot = {
        "base_shot_version": shot.version,
        "typed_operations": [{"op": "historical_recommendation"}],
    }
    await session.flush()
    with pytest.raises(ValidationAppError) as blocked:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="accept",
            accepted_operation_indices=[0],
        )
    assert blocked.value.details["code"] == "DIRECTOR_DECISION_UNSUPPORTED"
    assert "user_decision" not in turn.response_summary


@pytest.mark.asyncio
async def test_accept_does_not_trust_a_cached_shot_from_an_earlier_transaction(session):
    from sqlalchemy import update

    project, _user, shot, turn, _context = await _decision_turn(session)
    await session.commit()
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    async with factory() as concurrent:
        await concurrent.execute(update(Shot).where(Shot.id == shot.id).values(version=2))
        await concurrent.commit()
    assert shot.version == 1
    with pytest.raises(ConflictError) as stale:
        await DirectorTurnService(session).record_user_decision(
            project_id=project.id,
            turn_id=turn.id,
            expected_revision=turn.revision,
            decision="accept",
            accepted_operation_indices=[0],
        )
    assert stale.value.details["code"] == "DIRECTOR_DECISION_STALE"
    assert "user_decision" not in turn.response_summary
