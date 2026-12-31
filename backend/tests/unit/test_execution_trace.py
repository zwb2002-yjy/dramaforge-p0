"""P4-10 Execution trace tests (03 §40)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.assets.models import Episode, Scene, Shot
from app.contracts.production_facts import DiagnosticScope, ExecutionDiagnosticsInput
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.production.trace import build_execution_trace
from app.shared.errors import NotFoundError
from app.shared.security import hash_password
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _seed_run_with_trace(
    session: AsyncSession,
) -> tuple[Project, NodeRun, User]:
    user = User(
        email=f"trace-{uuid4().hex}@example.com",
        display_name="Trace",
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
    from app.production.service import GraphService

    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id,
        scope_type="shot",
        scope_entity_id=uuid4(),
        template_key="trace-graph",
        created_by=user.id,
        definition={"nodes": [{"key": "video", "type": "video"}], "edges": []},
    )
    assert graph.current_version_id is not None
    materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
    version = await graphs.publish(version_id=materialized.version.id, published_by=user.id)
    node = materialized.nodes["video"]
    run = NodeRun(
        project_id=project.id,
        graph_version_id=version.id,
        graph_node_id=node.id,
        idempotency_key=f"trace:{uuid4().hex}",
        input_hash="a" * 64,
        status="queued",
        input_snapshot={
            "node_key": "video",
            "workbench_plan": {
                "semantic_intent": {"intent": "shot_video"},
                "prompt": "formal keyframe + prompt",
                "capability": "video.image_to_video",
                "resolved_model": {
                    "resolved_model_id": "agnes/agnes-video-v2.0",
                    "provider_model_binding_id": str(uuid4()),
                    "manifest_hash": "c" * 64,
                    "invoke_model_value": "agnes-video-v2.0",
                },
                "planned_references": [
                    {
                        "purpose": "first_frame",
                        "role": "first_frame",
                        "delivery": "exact",
                        "artifact_id": str(uuid4()),
                    }
                ],
                "accepted_approximations": ["camera_language"],
            },
        },
        created_by=user.id,
    )
    session.add(run)
    await session.flush()
    operation = ProviderOperation(
        node_run_id=run.id,
        attempt_no=1,
        purpose="primary",
        operation_kind="video.generate",
        actual_provider="agnes",
        actual_model="agnes-video-v2.0",
        request_fingerprint="d" * 64,
        request_summary={
            "effective_request_redacted": {"prompt": "..."},
            "translation_report": {"transformations": []},
        },
    )
    session.add(operation)
    await session.flush()
    artifact = Artifact(
        project_id=project.id,
        artifact_type="video",
        storage_state="stored",
        object_key=f"obj/{uuid4().hex}",
        content_hash="e" * 64,
        mime_type="video/mp4",
        byte_size=2,
        produced_by_run_id=run.id,
    )
    session.add(artifact)
    await session.flush()
    run.result_artifact_id = artifact.id
    run.status = "completed"
    await session.flush()
    return project, run, user


@pytest.mark.asyncio
async def test_trace_returns_full_secret_free_trace(session: AsyncSession) -> None:
    project, run, _user = await _seed_run_with_trace(session)
    trace = await build_execution_trace(
        session,
        project_id=project.id,
        run_id=run.id,
    )
    assert trace.status == "completed"
    assert trace.node_key == "video"
    assert trace.director_intent == {"intent": "shot_video"}
    assert trace.prompt == "formal keyframe + prompt"
    assert trace.capability == "video.image_to_video"
    assert trace.actual_provider == "agnes"
    assert trace.actual_model == "agnes-video-v2.0"
    assert trace.operation_status == "created"  # ProviderOperation's stored default
    assert trace.effective_request_redacted["effective_request_redacted"] == {"prompt": "..."}
    assert trace.approximations == ["camera_language"]
    assert len(trace.resolved_asset_versions) == 1
    assert trace.artifact is not None
    assert trace.artifact["artifact_type"] == "video"
    payload = trace.model_dump(mode="json")
    forbidden = ("api_key", "authorization", "ciphertext", "password", "bearer", "secret")

    def walk(value: object) -> list[str]:
        hits: list[str] = []
        if isinstance(value, dict):
            for key, child in value.items():
                normalized = str(key).casefold().replace("-", "_")
                if any(frag in normalized for frag in forbidden):
                    hits.append(key)
                hits.extend(walk(child))
        elif isinstance(value, list):
            for child in value:
                hits.extend(walk(child))
        return hits

    assert walk(payload) == []


@pytest.mark.asyncio
async def test_trace_raises_for_unknown_run(session: AsyncSession) -> None:
    project, _run, _user = await _seed_run_with_trace(session)
    with pytest.raises(NotFoundError):
        await build_execution_trace(
            session,
            project_id=project.id,
            run_id=uuid4(),
        )


@pytest.mark.asyncio
async def test_trace_exposes_stored_http_evidence_and_does_not_invent_it_for_history(session):
    from sqlalchemy import select

    project, run, _ = await _seed_run_with_trace(session)
    op = (
        await session.scalars(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
        )
    ).one()
    op.response_summary = {
        "submission_diagnostics": {
            "phase": "response_received",
            "endpoint": "https://api.agnes-ai.cn/v1/videos",
            "duration_ms": 145,
            "http_status": 503,
            "response_request_id": "12345678-1234-1234-1234-123456789abc",
            "response_error": "Old private prompt fragment",
        }
    }
    run.status = "failed"
    run.error_code = "PROVIDER_CREATE_FAILED"
    run.error_summary = "Agnes video HTTP 503; no task ID: Old private prompt fragment"
    await session.flush()
    trace = await build_execution_trace(session, project_id=project.id, run_id=run.id)
    assert (
        trace.submission_diagnostics.response_request_id == "12345678-1234-1234-1234-123456789abc"
    )
    assert trace.submission_diagnostics.http_status == 503
    assert trace.submission_diagnostics.response_error == "Provider returned HTTP 503"
    assert "Old private prompt fragment" not in trace.model_dump_json()
    assert "Old private prompt fragment" in run.error_summary  # No rewrite of stored evidence.
    assert (
        op.response_summary["submission_diagnostics"]["response_error"]
        == "Old private prompt fragment"
    )
    assert trace.error_code == "PROVIDER_CREATE_FAILED"
    op.response_summary = {"create_http_status": 503}
    await session.flush()
    historical = await build_execution_trace(session, project_id=project.id, run_id=run.id)
    assert historical.submission_diagnostics is None


@pytest.mark.asyncio
async def test_trace_exposes_unknown_submission_for_manual_reconciliation(
    session: AsyncSession,
) -> None:
    """The read model must let the UI say "unknown", never invite a blind retry."""
    from sqlalchemy import select

    project, run, _user = await _seed_run_with_trace(session)
    operation = (
        await session.execute(
            select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
        )
    ).scalar_one()
    operation.status = "unknown_submission"
    await session.flush()

    trace = await build_execution_trace(session, project_id=project.id, run_id=run.id)

    assert trace.operation_status == "unknown_submission"


@pytest.mark.asyncio
async def test_trace_without_provider_operation_reports_no_operation_status(
    session: AsyncSession,
) -> None:
    from sqlalchemy import delete

    project, run, _user = await _seed_run_with_trace(session)
    await session.execute(delete(ProviderOperation).where(ProviderOperation.node_run_id == run.id))
    await session.flush()

    trace = await build_execution_trace(session, project_id=project.id, run_id=run.id)

    assert trace.operation_status is None
    assert trace.actual_provider is None


@pytest.mark.asyncio
async def test_trace_without_plan_snapshot_is_graceful(session: AsyncSession) -> None:
    project, run, _user = await _seed_run_with_trace(session)
    run.input_snapshot = {}
    await session.flush()
    trace = await build_execution_trace(
        session,
        project_id=project.id,
        run_id=run.id,
    )
    assert trace.director_intent == {}
    assert trace.prompt is None
    assert trace.resolved_asset_versions == []
    assert trace.actual_provider == "agnes"  # still from ProviderOperation


async def _diagnostic_fixture(session: AsyncSession):
    project, run, actor = await _seed_run_with_trace(session)
    episode = Episode(project_id=project.id, episode_number=1)
    session.add(episode)
    await session.flush()
    scene = Scene(episode_id=episode.id, scene_number=1, location_name="Bridge", time_of_day="day")
    session.add(scene)
    await session.flush()
    shot = Shot(
        project_id=project.id, scene_id=scene.id, shot_number=1,
        visual_description="Stone bridge",
    )
    session.add(shot)
    await session.flush()
    run.input_snapshot = {**run.input_snapshot, "shot_id": str(shot.id)}
    await session.flush()
    scope = DiagnosticScope(
        actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        scope_type="shot", scope_entity_id=shot.id,
    )
    return run, shot, scope


async def test_diagnostics_are_frozen_bounded_metadata_and_never_write(session: AsyncSession):
    run, shot, scope = await _diagnostic_fixture(session)
    operation = (await session.scalars(select(ProviderOperation).where(
        ProviderOperation.node_run_id == run.id,
    ))).one()
    operation.status = "unknown_submission"
    operation.error_code = "PROVIDER_RATE_LIMITED"
    operation.error_summary = "PRIVATE provider message Bearer secret"
    operation.request_summary = {
        "prompt": "PRIVATE request", "url": "https://private/?token=secret",
    }
    operation.capability_manifest_hash = "f" * 64
    run.error_summary = "PRIVATE run error"
    run.status = "failed"
    await session.flush()
    statements = []
    connection = await session.connection()

    def record(_connection, _cursor, statement, *_args):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        result = await ProductionRunFacts(session).diagnostics(
            scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, node_run_id=run.id),
        )
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)
    item = result.items[0]
    assert item.node_run_id == run.id and item.operation_id == operation.id
    assert item.operation_outcome_unknown and item.error_category == "rate_limited"
    assert item.model and item.model.source == "provider_operation"
    assert item.model.model == "agnes-video-v2.0" and item.model.manifest_hash == "f" * 64
    assert "PRIVATE" not in result.model_dump_json() and "secret" not in result.model_dump_json()
    assert not {"INSERT", "UPDATE", "DELETE"}.intersection(statements)
    assert operation.error_summary == "PRIVATE provider message Bearer secret"
    await session.delete(operation)
    await session.flush()
    planned = (await ProductionRunFacts(session).diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, node_run_id=run.id),
    )).items[0]
    assert planned.operation_id is None and planned.operation_status is None
    assert planned.model and planned.model.source == "frozen_plan"
    assert planned.model.manifest_hash == "c" * 64


@pytest.mark.parametrize(
    ("provider_code", "category"),
    [
        ("PROVIDER_UNAVAILABLE", "provider_unavailable"),
        ("PROVIDER_PAYMENT_REQUIRED", "payment_required"),
        ("PRIVATE payload", "unclassified"),
        ({"unexpected": True}, "unclassified"),
    ],
)
async def test_create_diagnostics_classify_only_known_provider_codes(
    session: AsyncSession, provider_code: object, category: str,
) -> None:
    run, shot, scope = await _diagnostic_fixture(session)
    operation = (await session.scalars(select(ProviderOperation).where(
        ProviderOperation.node_run_id == run.id,
    ))).one()
    run.status = operation.status = "failed"
    run.error_code = operation.error_code = "PROVIDER_CREATE_FAILED"
    operation.response_summary = {
        "provider_error_code": provider_code,
        "create_error": "PRIVATE payload",
    }
    await session.flush()

    diagnostics = await ProductionRunFacts(session).diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, node_run_id=run.id),
    )
    [item] = diagnostics.items
    assert item.error_code == "PROVIDER_CREATE_FAILED"
    assert item.error_category == category
    assert not item.operation_outcome_unknown
    assert "PRIVATE" not in diagnostics.model_dump_json()

async def test_diagnostics_filter_shot_before_limiting_and_bind_page_cursor(session: AsyncSession):
    run, shot, scope = await _diagnostic_fixture(session)
    now = datetime.now(UTC)
    run.created_at = now - timedelta(days=2)
    second = NodeRun(
        project_id=run.project_id, graph_version_id=run.graph_version_id,
        graph_node_id=run.graph_node_id, attempt_no=2, idempotency_key=f"diagnostic:{uuid4()}",
        input_hash="b" * 64, status="queued", created_by=scope.actor_id,
        input_snapshot={"shot_id": str(shot.id), "node_key": "video"},
        created_at=now - timedelta(days=1),
    )
    noise = [NodeRun(
        project_id=run.project_id, graph_version_id=run.graph_version_id,
        graph_node_id=run.graph_node_id, attempt_no=index + 3,
        idempotency_key=f"diagnostic:{uuid4()}", input_hash="c" * 64, status="queued",
        created_by=scope.actor_id, input_snapshot={"shot_id": str(uuid4()), "node_key": "video"},
        created_at=now,
    ) for index in range(2001)]
    session.add_all([second, *noise])
    await session.flush()
    port = ProductionRunFacts(session)
    first = await port.diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, limit=1),
    )
    assert [item.node_run_id for item in first.items] == [second.id]
    assert first.next_before_run_id == second.id
    last = await port.diagnostics(scope=scope, request=ExecutionDiagnosticsInput(
        shot_id=shot.id, limit=1, before_run_id=first.next_before_run_id,
    ))
    assert [item.node_run_id for item in last.items] == [run.id] and last.next_before_run_id is None
    for arguments in ({"before_run_id": noise[0].id}, {"node_run_id": noise[0].id}):
        with pytest.raises(NotFoundError):
            await port.diagnostics(
                scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, **arguments),
            )


async def test_trace_scene_trace_and_diagnostics_publish_the_same_run_fact(
    session: AsyncSession,
) -> None:
    """One stored run must look identical on all three read surfaces.

    They are projections of ``trace_query.node_run_fact``; this test fails if one
    of them starts deriving a status, an outcome flag or an error fact on its own.
    """
    from app.production.trace_query import load_shot_execution_traces

    run, shot, scope = await _diagnostic_fixture(session)
    operation = (await session.scalars(select(ProviderOperation).where(
        ProviderOperation.node_run_id == run.id,
    ))).one()
    operation.status = "unknown_submission"
    operation.error_code = "PROVIDER_SUBMISSION_UNKNOWN"
    run.status = "failed"
    run.error_code = "PROVIDER_SUBMISSION_UNKNOWN"
    run.error_summary = "PRIVATE provider prose"
    await session.flush()

    trace = await build_execution_trace(session, project_id=run.project_id, run_id=run.id)
    diagnostic = (await ProductionRunFacts(session).diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id, node_run_id=run.id),
    )).items[0]
    scene_trace = (await load_shot_execution_traces(
        session, project_id=run.project_id, shot_id=shot.id,
    ))[0]

    assert trace.status == diagnostic.status == scene_trace.status == "failed"
    assert trace.operation_status == diagnostic.operation_status == "unknown_submission"
    assert trace.operation_outcome_unknown and diagnostic.operation_outcome_unknown
    assert scene_trace.operation_outcome_unknown
    assert trace.error_code == diagnostic.error_code == scene_trace.error_code
    assert scene_trace.error_summary == trace.error_summary
    assert diagnostic.result_artifact_id == scene_trace.result_artifact_id
    assert "PRIVATE" not in diagnostic.model_dump_json()


async def test_diagnostics_report_review_gate_without_inventing_visual_quality(
    session: AsyncSession,
):
    from app.execution.models import GraphNode

    run, shot, scope = await _diagnostic_fixture(session)
    port = ProductionRunFacts(session)
    request = ExecutionDiagnosticsInput(shot_id=shot.id, node_run_id=run.id)
    absent = (await port.diagnostics(scope=scope, request=request)).items[0].review
    assert absent and absent.blocked_reason == "REVIEW_DECISION_MISSING"
    evidence = Artifact(
        project_id=run.project_id, artifact_type="document", storage_state="available",
        object_key=f"review/{uuid4()}", content_hash="a" * 64,
        mime_type="application/json", byte_size=2,
    )
    node = GraphNode(
        graph_version_id=run.graph_version_id, node_key="video_drift_review",
        node_type="video_review", display_name="Review", cacheable=False,
    )
    session.add_all([evidence, node])
    await session.flush()
    review = NodeRun(
        project_id=run.project_id, graph_version_id=run.graph_version_id, graph_node_id=node.id,
        idempotency_key=f"review:{uuid4()}", input_hash="d" * 64, status="completed",
        created_by=scope.actor_id, result_artifact_id=evidence.id,
        input_snapshot={
            "shot_id": str(shot.id), "upstream_artifact_id": str(run.result_artifact_id),
        },
        output_summary={
            "status": "needs_human", "samples": ["PRIVATE frame"], "reason": "PRIVATE reason",
        },
    )
    session.add(review)
    await session.flush()
    result = (await port.diagnostics(scope=scope, request=request)).items[0].review
    assert result and result.review_node_run_id == review.id
    assert result.machine_status == "needs_human"
    assert result.blocked_reason == "REVIEW_AWAITING_HUMAN"
    assert not result.visual_quality_evaluated and not result.applies
    assert "PRIVATE" not in result.model_dump_json()


async def _completed_run_with_artifact(
    session: AsyncSession, *, run: NodeRun, shot_id: UUID, scope: DiagnosticScope,
    created_at: datetime, attempt_no: int,
) -> NodeRun:
    artifact = Artifact(
        project_id=run.project_id, artifact_type="video", storage_state="stored",
        object_key=f"trace-batch/{uuid4()}", content_hash=f"{attempt_no:x}" * 64,
        mime_type="video/mp4", byte_size=2,
    )
    session.add(artifact)
    await session.flush()
    completed = NodeRun(
        project_id=run.project_id, graph_version_id=run.graph_version_id,
        graph_node_id=run.graph_node_id, attempt_no=attempt_no,
        idempotency_key=f"trace-batch:{uuid4()}", input_hash=f"{attempt_no:x}" * 64,
        status="completed", created_by=scope.actor_id, created_at=created_at,
        input_snapshot={"shot_id": str(shot_id), "node_key": "video"},
        result_artifact_id=artifact.id,
    )
    session.add(completed)
    await session.flush()
    artifact.produced_by_run_id = completed.id
    await session.flush()
    return completed


async def test_diagnostics_read_a_page_of_reviews_through_one_batch_admission(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every run on the page must share one admission read, not one query each."""
    from app.production import trace_query

    run, shot, scope = await _diagnostic_fixture(session)
    now = datetime.now(UTC)
    page = [run, *[
        await _completed_run_with_artifact(
            session, run=run, shot_id=shot.id, scope=scope,
            created_at=now + timedelta(minutes=offset), attempt_no=offset + 1,
        )
        for offset in (1, 2)
    ]]
    batch_calls: list[list[tuple]] = []
    real_batch = trace_query.evaluate_artifact_admissions

    async def counting_batch(session, *, project_id, targets):
        batch_calls.append(list(targets))
        return await real_batch(session, project_id=project_id, targets=targets)

    monkeypatch.setattr(trace_query, "evaluate_artifact_admissions", counting_batch)
    result = await ProductionRunFacts(session).diagnostics(
        scope=scope, request=ExecutionDiagnosticsInput(shot_id=shot.id),
    )
    assert len(batch_calls) == 1
    assert len(batch_calls[0]) == len(page)
    reviews = {item.node_run_id: item.review for item in result.items}
    assert set(reviews) == {item.id for item in page}
    for review in reviews.values():
        assert review is not None and review.kind == "video_drift"
        assert review.blocked_reason == "REVIEW_DECISION_MISSING" and not review.applies
