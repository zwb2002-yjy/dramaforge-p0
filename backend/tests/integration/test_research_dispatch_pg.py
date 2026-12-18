"""Real research acceptance and worker dispatch. Only the model HTTP transport is synthetic."""

import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.project_files import ProjectFileService
from app.assets.research_models import RESEARCH_KINDS
from app.assets.source_use import SourceUseService
from app.director.business_flow_models import DirectorBusinessFlowStepAttempt
from app.director.inbox import receive_production_event
from app.director.invocation_models import DirectorInvocation
from app.director.master_run_models import DirectorMasterRun
from app.director.research_worker import execute_research_analysis
from app.director.text_transport import DirectorTextRuntimeAdapter
from app.director.turn_models import DirectorTurn
from app.director.wakeup import process_director_wakeup
from app.events.models import EventLog, OutboxEvent
from app.production.application.facts import ProductionFacts
from app.providers.model_profiles.orm import ProductionModelProfile
from app.storage.minio_store import InMemoryObjectStore
from pg_support import pytestmark as pytestmark
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database


@pytest.fixture
async def queued(http_agent):
    a = http_agent
    with Session(a.database.engine) as inspect:
        owner = inspect.get(Workspace, a.workspace_id).owner_user_id
    async with a.factory() as session:
        await select_access_scope(
            session, user_id=owner, workspace_id=a.workspace_id, project_id=a.project_id
        )
        session.info["selected_workspace_id"] = a.workspace_id
        actor = await session.get(User, owner)
        project = await session.get(Project, a.project_id)
        service = ProjectFileService(
            session, store=InMemoryObjectStore(), actor=actor, project_id=project.id
        )
        file = await service.upload(
            filename="合成县志.txt",
            data="青石桥每年举行灯会。".encode(),
            mime_type="text/plain",
            request_key="upload",
        )
        await service.extract(file.id)
        fragments, _ = await service.list_fragments(file.current_extraction_id, limit=1)
        await SourceUseService(session, actor=actor, project=project).declare(
            file_revision_id=file.id,
            allowed_uses=["research", "external_processing"],
            statement="合成资料，仅限隔离验收",
            request_key="initial",
        )
        await session.commit()
    base = f"/api/v1/projects/{a.project_id}/file-revisions/{file.id}"
    preview = {"source_extraction_id": str(file.current_extraction_id), "expected_file_version": 1}
    read = await a.client.post(base + "/analysis-preview", headers=a.headers, json=preview)
    assert read.status_code == 200 and read.json()["blockers"] == [], read.text
    body = {
        "preview": preview,
        "preview_fingerprint": read.json()["preview_fingerprint"],
        "request_key": str(uuid4()),
    }
    first = await a.client.post(
        base + "/analyses",
        headers=a.headers,
        json={**body, "request_key": " " + body["request_key"] + " "},
    )
    assert first.status_code == 202, first.text
    replay = await a.client.post(base + "/analyses", headers=a.headers, json=body)
    assert replay.status_code == 202 and first.json() == replay.json()
    assert first.json()["master_run_id"] and first.json()["flow_instance_id"]
    flow = await a.client.get(
        f"/api/v1/projects/{a.project_id}/director/business-flows/{first.json()['flow_instance_id']}",
        headers=a.headers,
    )
    assert flow.status_code == 200, flow.text
    assert flow.json()["definition_key"] == "research_import_v1"
    assert flow.json()["status"] == "waiting"
    assert not a.chat.requests
    return a, owner, file, fragments[0].id, UUID(first.json()["turn_id"]), body


@pytest.mark.parametrize(
    "mode", ["normal", "incomplete", "invalid", "unknown", "revoked", "detached", "drift"],
)
async def test_queued_research_at_submission(queued, mode):
    a, owner, file, fragment, turn, decision = queued
    requests = []

    async def upstream(request):
        body = json.loads(request.content)
        requests.append(body)
        assert "青石桥" in str(body["messages"])
        if mode == "unknown":
            raise httpx.ReadTimeout("synthetic ambiguous submission", request=request)
        data = {
            "outcomes": {
                k: {"outcome": "none", "source_fragment_ids": [str(fragment)]}
                for k in RESEARCH_KINDS
            },
            "findings": [],
        }
        if mode == "incomplete":
            data["outcomes"]["summary"].update(outcome="incomplete", reason_code="input_missing")
        content = "{" if mode == "invalid" else json.dumps(data)
        return httpx.Response(
            200,
            json={
                "id": "synthetic",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    a.chat.handle = upstream
    async with a.factory() as db:
        await select_access_scope(
            db, user_id=owner, workspace_id=a.workspace_id, project_id=a.project_id
        )
        db.info["selected_workspace_id"] = a.workspace_id
        actor = await db.get(User, owner)
        if mode in {"revoked", "drift"}:
            await SourceUseService(
                db, actor=actor, project=await db.get(Project, a.project_id)
            ).declare(
                file_revision_id=file.id,
                allowed_uses=["research", "external_processing"],
                state="revoked" if mode == "revoked" else "declared",
                statement="更新许可",
                request_key="changed",
            )
        if mode == "detached":
            await ProjectFileService(
                db, actor=actor, project_id=a.project_id, store=InMemoryObjectStore()
            ).unlink(file.file_id, expected_version=1)
        await db.commit()
    results = await asyncio.gather(
        *(execute_research_analysis(a.factory, turn_id=turn) for _ in range(2))
    )
    await execute_research_analysis(a.factory, turn_id=turn)
    path = f"/api/v1/projects/{a.project_id}/file-revisions/{file.id}/analyses"
    receipt = await a.client.post(
        path,
        headers=a.headers,
        json={**decision, "request_key": " " + decision["request_key"] + " "},
    )
    assert receipt.status_code == 202 and receipt.json()["turn_id"] == str(turn)
    changed = {**decision, "preview": {**decision["preview"], "expected_file_version": 99}}
    assert (await a.client.post(path, headers=a.headers, json=changed)).status_code == 409
    project_director = f"/api/v1/projects/{a.project_id}/director"
    flow_path = f"{project_director}/business-flows/{receipt.json()['flow_instance_id']}"
    flow = (await a.client.get(flow_path, headers=a.headers)).json()
    step, = (await a.client.get(flow_path + "/steps", headers=a.headers)).json()["items"]
    attempt, = (
        await a.client.get(f"{flow_path}/steps/{step['id']}/attempts", headers=a.headers)
    ).json()["items"]
    if mode == "normal":
        assert flow["status"] == step["status"] == attempt["status"] == "succeeded"
        assert [ref["kind"] for ref in step["result_refs"]] == ["research_analysis"]
    elif mode == "unknown":
        assert flow["wait_reason"] == step["wait_reason"] == "unknown_submission"
        assert attempt["status"] == "unknown_submission" and attempt["unresolved_external"]
        retry = await a.client.post(
            path, headers=a.headers, json={**decision, "request_key": str(uuid4())},
        )
        assert retry.status_code == 409 and retry.json()["code"] == "RESEARCH_REQUEST_OUTSTANDING"
    else:
        assert flow["status"] == step["status"] == attempt["status"] == "failed"
        if mode == "incomplete":
            assert attempt["error_code"] == "RESEARCH_ANALYSIS_INCOMPLETE"
            assert step["result_refs"][0]["kind"] == "research_analysis"
    with Session(a.database.engine) as inspect:
        saved = inspect.get(DirectorTurn, turn)
        invocations = list(
            inspect.scalars(select(DirectorInvocation).where(DirectorInvocation.turn_id == turn))
        )
        if mode in {"revoked", "detached", "drift"}:
            assert not requests and not invocations and saved.status == "failed", results
        else:
            assert len(requests) == len(invocations) == 1, (results, saved.last_error)
            assert invocations[0].request_snapshot["egress_admission"]["purpose"] == "research_text"
            if mode in {"normal", "incomplete"}:
                assert saved.status == "completed" and invocations[0].status == "completed", results
                assert sum(r["status"] == "published" for r in results) == 1
            else:
                expected = "failed" if mode == "invalid" else "unknown_submission"
                assert saved.status == "failed" and invocations[0].status == expected


async def test_fixed_research_goal_pauses_before_worker_claim_and_keeps_original_turn(queued):
    a, _owner, file, _fragment, turn, decision = queued
    receipt = await a.client.post(
        f"/api/v1/projects/{a.project_id}/file-revisions/{file.id}/analyses",
        headers=a.headers, json=decision,
    )
    goal_path = (
        f"/api/v1/projects/{a.project_id}/director/master-runs/{receipt.json()['master_run_id']}"
    )
    goal = (await a.client.get(goal_path, headers=a.headers)).json()
    pause = await a.client.post(
        goal_path + "/pause", headers=a.headers, json={"expected_revision": goal["revision"]},
    )
    assert pause.status_code == 200, pause.text
    result = await execute_research_analysis(a.factory, turn_id=turn)
    assert result == {"status": "skipped", "reason": "research_goal_inactive"}
    assert not a.chat.requests
    with Session(a.database.engine) as inspect:
        assert inspect.get(DirectorTurn, turn).status == "queued"
    resumed = await a.client.post(
        goal_path + "/resume",
        headers=a.headers,
        json={"expected_revision": pause.json()["result_revision"]},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "waiting"


@pytest.mark.parametrize("operation", ["pause", "cancel", "pause_resume_in_flight"])
@pytest.mark.parametrize("outcome", ["completed", "unknown_submission"])
async def test_research_control_after_upstream_accepts_preserves_the_original_receipt(
    queued, operation, outcome,
):
    a, owner, file, fragment, turn_id, decision = queued
    accepted_path = f"/api/v1/projects/{a.project_id}/file-revisions/{file.id}/analyses"
    receipt = (await a.client.post(accepted_path, headers=a.headers, json=decision)).json()
    director = f"/api/v1/projects/{a.project_id}/director"
    goal = f"{director}/master-runs/{receipt['master_run_id']}"
    flow = f"{director}/business-flows/{receipt['flow_instance_id']}"
    observed, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def step_snapshot():
        response = await a.client.get(flow + "/steps", headers=a.headers)
        assert response.status_code == 200, response.text
        [item] = response.json()["items"]
        return item

    async def apply_control(action, revision):
        result = await a.client.post(
            f"{goal}/{action}", headers=a.headers, json={"expected_revision": revision},
        )
        assert result.status_code == 200, result.text
        return result.json()

    async def transport(request):
        body = json.loads(request.content)
        calls.append(body["model"])
        assert "青石桥" in str(body["messages"])
        observed.set()
        await asyncio.wait_for(release.wait(), 20)
        if outcome == "unknown_submission":
            raise httpx.ReadTimeout("synthetic response lost after submission", request=request)
        return httpx.Response(200, json={
            "id": "accepted-research-request",
            "model": body["model"],
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps({
                    "outcomes": {
                        kind: {"outcome": "none", "source_fragment_ids": [str(fragment)]}
                        for kind in RESEARCH_KINDS
                    },
                    "findings": [],
                })},
            }],
        })

    a.chat.handle = transport
    worker = asyncio.create_task(execute_research_analysis(a.factory, turn_id=turn_id))
    try:
        await asyncio.wait_for(observed.wait(), 15)
        original_goal = (await a.client.get(goal, headers=a.headers)).json()
        before = await step_snapshot()
        with Session(a.database.engine) as inspect:
            original_invocation, = inspect.scalars(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == turn_id,
            )).all()
            assert original_invocation.status == "submission_started"
            original_invocation_id = original_invocation.id
            original_attempt, = inspect.scalars(select(DirectorBusinessFlowStepAttempt).where(
                DirectorBusinessFlowStepAttempt.step_id == UUID(before["id"]),
            )).all()
            attempt_id = original_attempt.id
            assert original_attempt.control_epoch == original_goal["control_epoch"]
        first = await apply_control(
            "cancel" if operation == "cancel" else "pause", original_goal["revision"],
        )
        assert first["control_epoch"] == original_goal["control_epoch"] + 1
        control = first
        if operation == "pause_resume_in_flight":
            control = await apply_control("resume", first["result_revision"])
            assert control["control_epoch"] == first["control_epoch"] + 1
        stopped_step = await step_snapshot()
    finally:
        release.set()
        result = await asyncio.wait_for(worker, 20)

    with Session(a.database.engine) as inspect:
        settled, = inspect.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == turn_id,
        )).all()
        attempt, = inspect.scalars(select(DirectorBusinessFlowStepAttempt).where(
            DirectorBusinessFlowStepAttempt.step_id == UUID(before["id"]),
        )).all()
        saved_goal = inspect.get(DirectorMasterRun, UUID(receipt["master_run_id"]))
        assert settled.id == original_invocation_id and settled.status == outcome, result
        assert attempt.id == attempt_id and attempt.control_epoch == original_goal["control_epoch"]
        assert attempt.unresolved_external is (outcome == "unknown_submission")
        assert saved_goal is not None and saved_goal.control_epoch == control["control_epoch"]
        assert saved_goal.status == control["status"], result
        events = inspect.scalars(select(EventLog).where(
            EventLog.project_id == a.project_id, EventLog.aggregate_id == turn_id,
            EventLog.event_type == "research_analysis_settled",
        )).all()
        if operation == "pause_resume_in_flight":
            [event] = events
            assert event.payload["notice"]["control_epoch"] == control["control_epoch"]
            persisted = inspect.scalar(select(OutboxEvent).where(
                OutboxEvent.event_id == event.event_id,
            ))
            assert persisted is not None and persisted.topic == "production.facts.v1"
            event_id = event.event_id
        else:
            assert not events
    after = await step_snapshot()
    assert (after["status"], after["revision"], after["result_refs"]) == (
        stopped_step["status"], stopped_step["revision"], stopped_step["result_refs"],
    )

    if operation == "pause":
        now = (await a.client.get(goal, headers=a.headers)).json()
        await apply_control("resume", now["revision"])
    elif operation == "pause_resume_in_flight":
        async with a.factory() as db:
            await select_access_scope(
                db, user_id=owner, workspace_id=a.workspace_id, project_id=a.project_id,
            )
            inbox = await receive_production_event(db, project_id=a.project_id, event_id=event_id)
            await db.commit()
        assert await process_director_wakeup(
            a.factory, inbox_id=inbox, production_read_factory=ProductionFacts,
        )
        assert not await process_director_wakeup(
            a.factory, inbox_id=inbox, production_read_factory=ProductionFacts,
        )
    if operation != "cancel":
        latest = await step_snapshot()
        if outcome == "completed":
            assert latest["status"] == "succeeded"
            assert latest["result_refs"][0]["id"] == result["analysis_id"]
        else:
            assert latest["status"] == "waiting_execution"
            assert latest["wait_reason"] == "unknown_submission"
    else:
        now = (await a.client.get(goal, headers=a.headers)).json()
        assert now["status"] == "cancelled"
        assert after["status"] == "cancelled"
    again = await a.client.post(accepted_path, headers=a.headers, json=decision)
    assert again.status_code == 202 and again.json() == receipt
    if outcome == "unknown_submission":
        other = await a.client.post(
            accepted_path, headers=a.headers, json={**decision, "request_key": str(uuid4())},
        )
        assert other.status_code == 409 and other.json()["code"] == "RESEARCH_REQUEST_OUTSTANDING"
    await execute_research_analysis(a.factory, turn_id=turn_id)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "change", ["revoke_before", "revoke_after", "egress", "model", "unlink", "reparse"]
)
async def test_changes_at_real_research_dispatch_boundary(queued, change, monkeypatch):
    a, owner, file, fragment, turn, _decision = queued
    at_boundary, proceed = asyncio.Event(), asyncio.Event()
    calls = []
    original = DirectorTextRuntimeAdapter._dispatch

    async def boundary(adapter, **kwargs):
        if change != "revoke_after":
            at_boundary.set()
            await asyncio.wait_for(proceed.wait(), 15)
        return await original(adapter, **kwargs)

    monkeypatch.setattr(DirectorTextRuntimeAdapter, "_dispatch", boundary)

    async def respond(request):
        calls.append(request)
        if change == "revoke_after":
            at_boundary.set()
            await asyncio.wait_for(proceed.wait(), 15)
        content = json.dumps(
            {
                "outcomes": {
                    k: {"outcome": "none", "source_fragment_ids": [str(fragment)]}
                    for k in RESEARCH_KINDS
                },
                "findings": [],
            }
        )
        return httpx.Response(
            200,
            json={
                "model": "mock",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            },
        )

    a.chat.handle = respond
    worker = asyncio.create_task(execute_research_analysis(a.factory, turn_id=turn))
    try:
        await asyncio.wait_for(at_boundary.wait(), 15)
        async with a.factory() as writer:
            await select_access_scope(
                writer, user_id=owner, workspace_id=a.workspace_id, project_id=a.project_id
            )
            writer.info["selected_workspace_id"] = a.workspace_id
            actor, project = await writer.get(User, owner), await writer.get(Project, a.project_id)
            if change == "egress":
                await ProjectDataPolicy(writer, actor=actor, project=project).put(
                    expected_revision=0,
                    mode="local_only",
                    allowed_destination_revision_ids=[],
                    allowed_purposes=[],
                )
            elif change == "model":
                profile = await writer.scalar(
                    select(ProductionModelProfile)
                    .where(ProductionModelProfile.project_id == a.project_id)
                    .with_for_update()
                )
                profile.version += 1
            elif change == "reparse":
                from app.assets.project_files import current_processor_profile

                await ProjectFileService(
                    writer, actor=actor, project_id=a.project_id, store=InMemoryObjectStore()
                ).accept_extraction(
                    file.id,
                    action="reparse",
                    request_key="reparse",
                    expected_file_version=1,
                    expected_attempt=file.attempt,
                    expected_extraction_id=file.current_extraction_id,
                    processor_profile_revision=current_processor_profile(),
                )
            elif change == "unlink":
                await ProjectFileService(
                    writer, actor=actor, project_id=a.project_id, store=InMemoryObjectStore()
                ).unlink(file.file_id, expected_version=1)
            else:
                await SourceUseService(writer, actor=actor, project=project).declare(
                    file_revision_id=file.id,
                    allowed_uses=[],
                    state="revoked",
                    statement="撤回合成资料",
                    request_key="revoke",
                )
            if change == "revoke_before":
                pid = await writer.scalar(text("select pg_backend_pid()"))
                proceed.set()
                async with asyncio.timeout(10):
                    while True:
                        with Session(a.database.engine) as inspect:
                            if inspect.scalar(
                                text(
                                    "select exists(select 1 from pg_stat_activity "
                                    "where :pid=any(pg_blocking_pids(pid)))"
                                ),
                                {"pid": pid},
                            ):
                                break
                        await asyncio.sleep(0.03)
                assert not calls
            await writer.commit()
    finally:
        proceed.set()
        result = await asyncio.wait_for(worker, 15)
    await execute_research_analysis(a.factory, turn_id=turn)
    with Session(a.database.engine) as inspect:
        records = list(
            inspect.scalars(select(DirectorInvocation).where(DirectorInvocation.turn_id == turn))
        )
    if change == "revoke_after":
        assert result["status"] == "published" and len(calls) == len(records) == 1
    else:
        assert result["status"] == "failed" and not calls and not records
