"""Typed DirectorTurn reads plus LangGraph-only mutation HTTP surface."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.config import clear_settings_cache, get_settings
from app.director.turn_models import DirectorTurn
from app.main import create_app
from app.shared.base import Base
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture
def api() -> Iterator[tuple[TestClient, Any]]:
    clear_settings_cache()
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def prepare() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(prepare())

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app = create_app(get_settings())
    app.dependency_overrides[get_session] = override_session
    with TestClient(app) as client:
        yield client, factory
    app.dependency_overrides.clear()
    asyncio.run(engine.dispose())


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _register(client: TestClient) -> str:
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"turn-api-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Turn API owner",
        },
    )
    assert response.status_code in {200, 201}, response.text
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    return workspace_id


def _project(client: TestClient, workspace_id: str, name: str) -> str:
    response = client.post(
        "/api/v1/projects",
        headers={CSRF_HEADER: _csrf(client)},
        json={
            "work_type": "serial_comic",
            "name": name,
            "aspect_ratio": "9:16",
            "workspace_id": workspace_id,
        },
    )
    assert response.status_code in {200, 201}, response.text
    return str(response.json()["id"])


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _seed_turn(factory: Any, *, workspace_id: str, project_id: str) -> DirectorTurn:
    async def seed() -> DirectorTurn:
        from app.access.models import Workspace

        async with factory() as session:
            workspace = await session.get(Workspace, UUID(workspace_id))
            assert workspace is not None
            turn = DirectorTurn(
                workspace_id=workspace.id,
                project_id=UUID(project_id),
                actor_id=workspace.owner_user_id,
                scope_type="shot",
                scope_entity_id=uuid4(),
                request_key=f"turn-api:{uuid4().hex}",
                context_hash="a" * 64,
                input_versions={"shot": 3},
                intent_snapshot={"goal": "inspect"},
                model_resolution={"model_id": "controlled-model"},
                transport_status="succeeded",
                output_hash="b" * 64,
                output_snapshot={"summary": "safe result"},
                status="awaiting_user",
                wait_reason="proposal_decision",
                proposal_id=None,
                dispatched_command_key="command:existing",
                node_run_ids=[str(uuid4())],
                step_count=1,
                schema_repair_count=1,
            )
            session.add(turn)
            await session.commit()
            await session.refresh(turn)
            session.expunge(turn)
            return turn

    return _run(seed())


def test_turn_read_list_are_scoped_and_typed(
    api: tuple[TestClient, Any],
) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _project(client, workspace_id, "Turn project")
    other_project_id = _project(client, workspace_id, "Other project")
    turn = _seed_turn(factory, workspace_id=workspace_id, project_id=project_id)

    listed = client.get(f"/api/v1/projects/{project_id}/director/turns")
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [str(turn.id)]
    assert "model_resolution" not in listed.json()[0]
    assert "output_snapshot" not in listed.json()[0]
    assert "request_summary" not in listed.json()[0]
    assert listed.json()[0]["node_run_ids"] == turn.node_run_ids
    assert listed.json()[0]["thread_id"] is None
    assert listed.json()[0]["turn_kind"] == "workflow"
    assert listed.json()[0]["origin_agent_turn_id"] is None

    read = client.get(f"/api/v1/projects/{project_id}/director/turns/{turn.id}")
    assert read.status_code == 200
    assert read.json()["status"] == "awaiting_user"
    assert read.json()["model_resolution"]["model_id"] == "controlled-model"
    assert read.json()["schema_repair_count"] == 1
    assert read.json()["output_snapshot"] == {"summary": "safe result"}
    cross_project = client.get(
        f"/api/v1/projects/{other_project_id}/director/turns/{turn.id}"
    )
    assert cross_project.status_code == 404


def test_turn_http_omits_internal_source_grants_and_keeps_the_user_request(api) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _project(client, workspace_id, "Protected turn")
    source_project = _project(client, workspace_id, "Unrelated source")
    turn = _seed_turn(factory, workspace_id=workspace_id, project_id=project_id)
    source_file, source_subject, source_revision, public_link = (str(uuid4()) for _ in range(4))
    proof = {"project": source_project, "file": source_file,
             "revisions": {source_subject: source_revision}}
    request = {
        "task": "shot_director_suggestion", "source_admissions": [proof],
        "request": {"content": "Keep the phrase source_basis.", "link_id": public_link},
    }
    response = {"actual_model": "fixture", "source_basis": proof, "tool_source_bases": {"a": proof}}

    async def seed() -> None:
        async with factory() as session:
            row = await session.get(DirectorTurn, turn.id)
            assert row is not None
            row.intent_snapshot = {"user_instruction": "Keep the bridges", "source_basis": proof}
            row.request_summary = request
            row.response_summary = response
            await session.commit()

    _run(seed())
    listed = client.get(f"/api/v1/projects/{project_id}/director/turns")
    assert listed.status_code == 200, listed.text
    [summary] = listed.json()
    assert summary["source_evidence_redacted"] is True
    assert summary["user_instruction"] == "Keep the bridges"
    assert summary["task"] == "shot_director_suggestion"
    assert "Keep the phrase source_basis." not in listed.text
    assert public_link not in listed.text
    result = client.get(f"/api/v1/projects/{project_id}/director/turns/{turn.id}")
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["source_evidence_redacted"] is True
    assert data["request_summary"]["request"] == request["request"]
    assert data["intent_snapshot"] == {"user_instruction": "Keep the bridges"}
    assert data["response_summary"] == {"actual_model": "fixture"}
    assert data["context_hash"] == turn.context_hash and data["output_hash"] == turn.output_hash
    for identity in (source_project, source_file, source_subject, source_revision):
        assert identity not in result.text

    async def check_original() -> None:
        async with factory() as session:
            row = await session.get(DirectorTurn, turn.id)
            assert row is not None and row.request_summary == request
            assert row.response_summary == response and row.intent_snapshot["source_basis"] == proof

    _run(check_original())


def test_legacy_turn_mutation_routes_are_not_served(api: tuple[TestClient, Any]) -> None:
    client, factory = api
    workspace_id = _register(client)
    project_id = _project(client, workspace_id, "Retired turn mutation")
    turn = _seed_turn(factory, workspace_id=workspace_id, project_id=project_id)
    headers = {CSRF_HEADER: _csrf(client)}
    base = f"/api/v1/projects/{project_id}/director/turns/{turn.id}"

    assert (
        client.post(
            f"{base}/stop", headers=headers,
            json={"expected_revision": 1, "request_key": "agent-stop-on-workflow"},
        ).status_code
        == 404
    )
    assert client.post(
        f"{base}/resume",
        headers=headers,
        json={"expected_revision": 1, "event_key": "retired"},
    ).status_code == 404
    assert client.post(
        f"{base}/decision",
        headers=headers,
        json={"expected_revision": 1, "decision": "reject"},
    ).status_code == 404


def test_runtime_stop_is_accepted_before_first_step(api):
    from app.director.runtime.models import DirectorRuntimeControl, DirectorRuntimeWakeup
    from app.director.runtime.versions import WORKFLOW_STEPS, engine_version
    from sqlalchemy import select

    client, factory = api
    workspace_id = _register(client)
    project_id = _project(client, workspace_id, "Pre-checkpoint runtime stop")
    turn = _seed_turn(factory, workspace_id=workspace_id, project_id=project_id)
    execution_id = uuid4()

    async def bind_runtime():
        async with factory() as session:
            row = await session.get(DirectorTurn, turn.id)
            assert row is not None
            row.status = "queued"
            row.wait_reason = None
            row.engine_version = engine_version(WORKFLOW_STEPS)
            row.state_schema_version = WORKFLOW_STEPS
            row.runtime_execution_id = execution_id
            row.runtime_revision = None
            session.add(DirectorRuntimeControl(
                runtime_execution_id=execution_id,
                project_id=row.project_id,
                turn_id=row.id,
                engine_version=engine_version(WORKFLOW_STEPS),
                state_schema_version=WORKFLOW_STEPS,
                status="active",
            ))
            await session.commit()

    _run(bind_runtime())
    request_id = uuid4()
    url = f"/api/v1/projects/{project_id}/director/runtime/turns/{turn.id}/stop"
    response = client.post(
        url,
        headers={CSRF_HEADER: _csrf(client)},
        json={
            "request_id": str(request_id),
            "expected_runtime_revision": None,
            "expected_turn_revision": turn.revision,
        },
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "cancelled"
    assert response.json()["runtime_revision"] is None

    async def assert_stop_journal():
        async with factory() as session:
            control = await session.get(DirectorRuntimeControl, execution_id)
            assert control is not None
            assert control.status == "stopped"
            wakeup = await session.scalar(select(DirectorRuntimeWakeup).where(
                DirectorRuntimeWakeup.runtime_execution_id == execution_id,
                DirectorRuntimeWakeup.kind == "stop",
            ))
            assert wakeup is not None
            assert wakeup.payload["request_id"] == str(request_id)
            assert wakeup.payload["expected_revision"] == 1

    _run(assert_stop_journal())


def test_runtime_detached_decision_persists_fact_and_wakeup(api):
    from app.director.runtime.models import DirectorRuntimeControl, DirectorRuntimeWakeup
    from app.director.runtime.versions import WORKFLOW_STEPS, engine_version
    from sqlalchemy import select

    client, factory = api
    workspace_id = _register(client)
    project_id = _project(client, workspace_id, "Runtime detached decision")
    turn = _seed_turn(factory, workspace_id=workspace_id, project_id=project_id)
    execution_id = uuid4()

    async def bind_runtime():
        async with factory() as session:
            row = await session.get(DirectorTurn, turn.id)
            assert row is not None
            row.request_summary = {"task": "shot_director_suggestion", "max_steps": 4}
            row.output_snapshot = {
                "base_shot_version": 3,
                "suggested_director_state": {},
            }
            row.node_run_ids = []
            row.dispatched_command_key = None
            row.engine_version = engine_version(WORKFLOW_STEPS)
            row.state_schema_version = WORKFLOW_STEPS
            row.runtime_execution_id = execution_id
            row.runtime_revision = 2
            session.add(DirectorRuntimeControl(
                runtime_execution_id=execution_id,
                project_id=row.project_id,
                turn_id=row.id,
                engine_version=engine_version(WORKFLOW_STEPS),
                state_schema_version=WORKFLOW_STEPS,
                status="waiting",
            ))
            await session.commit()

    _run(bind_runtime())
    signal_id = uuid4()
    response = client.post(
        f"/api/v1/projects/{project_id}/director/runtime/turns/{turn.id}/decision",
        headers={CSRF_HEADER: _csrf(client)},
        json={
            "expected_revision": turn.revision,
            "expected_runtime_revision": 2,
            "signal_id": str(signal_id),
            "decision": "reject",
            "accepted_operation_indices": [],
        },
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "awaiting_user"
    assert response.json()["wait_reason"] == "runtime_decision_pending"

    async def read_wakeup():
        async with factory() as session:
            wakeup = await session.scalar(select(DirectorRuntimeWakeup).where(
                DirectorRuntimeWakeup.runtime_execution_id == execution_id,
                DirectorRuntimeWakeup.kind == "resume",
            ))
            assert wakeup is not None
            assert wakeup.payload["signal_id"] == str(signal_id)
            assert wakeup.payload["reference_id"] == str(turn.id)

    _run(read_wakeup())
