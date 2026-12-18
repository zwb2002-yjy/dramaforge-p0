"""Director reconciliation uses existing scoped facts and durable event receipts."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.contracts.director_runtime import ResumeSignal
from app.contracts.domain_events import ExecutionChanged, FormalSelected
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.langgraph_adapter import ENGINE_VERSION, STATE_SCHEMA_VERSION
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.turn_service import DirectorTurnService
from app.events.models import EventLog
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.application.events import append_production_notice
from app.production.service import GraphService
from app.workers import jobs
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.unit.test_director_turn_service import _seed


@pytest.mark.parametrize(
    "case", ["execution", "formal", "different_actor", "different_candidate", "foreign_run"],
)
async def test_worker_reconciles_only_matching_persisted_scope_and_event_once(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    project, user, shot = await _seed(session)
    run_project, run_owner, run_shot = (
        await _seed(session) if case == "foreign_run" else (project, user, shot)
    )
    graph_service = GraphService(session)
    graph = await graph_service.create_graph(
        project_id=run_project.id, scope_type="shot", scope_entity_id=run_shot.id,
        template_key="fixture-reconcile", created_by=run_owner.id,
        definition={"nodes": ["video"], "edges": []},
    )
    assert graph.current_version_id is not None
    materialized = await graph_service.materialize_definition(version_id=graph.current_version_id)
    formal = case in {"formal", "different_candidate"}
    artifact = None
    if formal:
        artifact = Artifact(
            project_id=run_project.id, artifact_type="video", storage_state="available",
            object_key="fixture/reconcile.mp4", content_hash="a" * 64, mime_type="video/mp4",
        )
        session.add(artifact)
        await session.flush()
    node = NodeRun(
        project_id=run_project.id,
        graph_version_id=materialized.version.id,
        graph_node_id=materialized.nodes["video"].id,
        idempotency_key="original-run",
        input_hash="b" * 64,
        status="completed" if formal else "failed",
        input_snapshot={
            "stage": "video", "shot_id": str(run_shot.id),
            "workbench_plan": {"expected_shot_version": run_shot.version},
        },
        result_artifact_id=artifact.id if artifact is not None else None,
        created_by=run_owner.id,
    )
    session.add(node)
    await session.flush()

    turn, _ = await DirectorTurnService(session).create_or_get(
        project=project, actor=user, scope_type="shot", scope_entity_id=shot.id,
        request_key=f"reconcile:{case}", context_snapshot={"shot_version": shot.version},
    )
    control = await DirectorRuntimeControlService(session).bind(
        project_id=project.id, turn_id=turn.id,
        engine_version=ENGINE_VERSION, state_schema_version=STATE_SCHEMA_VERSION,
    )
    original_status = "awaiting_user" if formal else "awaiting_execution"
    turn.status = original_status
    turn.wait_reason = "confirm_candidate" if formal else "production"
    turn.runtime_revision = control.revision
    turn.node_run_ids = [str(node.id)]
    original_turn_revision = turn.revision
    original_status_and_result = node.status, node.result_artifact_id

    event_actor_id = user.id
    if case == "different_actor":
        _, other_actor, _ = await _seed(session)
        event_actor_id = other_actor.id
    notice: ExecutionChanged | FormalSelected
    if artifact is not None:
        notice = FormalSelected(
            shot_id=shot.id, shot_version=shot.version, stage="video",
            artifact_id=uuid4() if case == "different_candidate" else artifact.id,
        )
    else:
        notice = ExecutionChanged(shot_id=shot.id, node_run_id=node.id)
    event_id = await append_production_notice(
        session, project_id=project.id, actor_id=event_actor_id, notice=notice,
    )
    await session.commit()

    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: factory)
    expected = {
        "reconciled": int(case in {"execution", "formal"}),
        "unchanged": int(case in {"different_actor", "different_candidate"}),
        "failed": int(case == "foreign_run"),
    }
    assert await jobs.reconcile_waiting_director_turns({}) == expected
    assert await jobs.reconcile_waiting_director_turns({}) == expected

    wakeups = list(await session.scalars(select(DirectorRuntimeWakeup)))
    assert len(wakeups) == expected["reconciled"]
    if wakeups:
        [wakeup] = wakeups
        assert wakeup.project_id == project.id
        assert wakeup.runtime_execution_id == control.runtime_execution_id
        assert wakeup.dedupe_key == f"resume:{control.runtime_execution_id}:{event_id}"
        signal = ResumeSignal.model_validate(wakeup.payload)
        assert signal.scope.project_id == project.id and signal.scope.actor_id == user.id
        assert signal.turn_id == turn.id
        assert signal.reason == ("user_decision" if formal else "production_fact")
        assert signal.signal_id == event_id == signal.reference_id
        assert signal.expected_revision == control.revision
    await session.refresh(turn)
    await session.refresh(control)
    await session.refresh(node)
    assert turn.status == original_status and turn.revision == original_turn_revision
    assert turn.runtime_revision == 1 and control.revision == 1 and control.lease_epoch == 0
    assert (node.status, node.result_artifact_id) == original_status_and_result
    for table, count in ((NodeRun, 1), (EventLog, 1), (ProviderOperation, 0)):
        assert await session.scalar(select(func.count()).select_from(table)) == count
