"""A project research discussion crosses the model boundary only under its own current grant."""

import asyncio
import json
from hashlib import sha256
from io import BytesIO
from uuid import UUID

import httpx
import pytest
from app.access.models import ProjectCreativeProfile
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import AssetVersionReference, ScriptDocument
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.research_models import ResearchResultRevision
from app.assets.source_use import SourceUseService
from app.director.agent_service import DirectorAgentService
from app.director.agent_sources import (
    freeze_media_context_sources,
    read_source_basis,
    require_plan_sources,
    require_source_basis,
)
from app.director.assistant_models import DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.research_discussion import require_discussion_source
from app.director.turn_models import DirectorTurn
from app.execution.models import Artifact
from app.shared.errors import AppError
from app.storage.minio_store import InMemoryObjectStore
from PIL import Image
from sqlalchemy import select, text
from test_director_agent_http_pg import (
    _accept,
    _agent_scope,
    _execute,
    _open_thread,
    _settle,
    _turn_failure,
)
from test_director_agent_http_pg import agent_destinations as agent_destinations
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def _seed_research(agent, store):
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        files = ProjectFileService(db, actor=actor, project_id=project.id, store=store)
        f = await files.upload(
            filename="合成.txt",
            data="这句不可外传的测试原文".encode(),
            mime_type="text/plain",
            request_key="file",
        )
        await files.extract(f.id)
        fragments, _ = await files.list_fragments(f.current_extraction_id, limit=1)
        receipt = await ResearchService(db, actor=actor, project_id=project.id).create_result(
            kind="summary",
            body={"text": "研究结论是岩桥"},
            verification="unverified",
            citations=[CitationInput(file_revision_id=f.id, source_fragment_id=fragments[0].id)],
            request_key="research",
        )
        rev = await db.get(ResearchResultRevision, receipt.revision_id)
        ref = {
            "result_id": str(receipt.result_id),
            "revision_id": str(rev.id),
            "content_hash": rev.content_hash,
        }
        await db.commit()
        return f, receipt, ref


async def _set_file_use(agent, file_revision_id, *, state="declared", allowed_uses=None):
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        result = await SourceUseService(db, actor=actor, project=project).declare(
            file_revision_id=file_revision_id,
            state=state,
            allowed_uses=allowed_uses or [],
            statement="合成测试研究来源",
            request_key=f"file-{state}",
        )
        await db.commit()
        return result


@pytest.mark.parametrize("change", ["none", "revoke", "new_revision", "unlink"])
async def test_discussion_requires_the_exact_current_research_and_eligible_sources(
    http_agent, change
):
    a = http_agent
    store = InMemoryObjectStore()
    f, receipt, ref = await _seed_research(a, store)
    thread = (
        await a.client.post(a.threads_path, headers=a.headers, json={"scope_type": "project"})
    ).json()
    msg = {"content": "解释所选研究", "research_ref": ref, "request_key": "research-discussion"}
    path = f"{a.threads_path}/{thread['id']}"
    denied = await a.client.post(path + "/messages", headers=a.headers, json=msg)
    assert denied.status_code == 422 and not a.chat.requests
    await _set_file_use(a, f.id, allowed_uses=["research", "external_processing"])
    acc = await _accept(a, thread["id"], msg)
    calls = []

    async def upstream(request):
        payload = json.loads(request.content)
        calls.append(payload)
        messages = payload["messages"]
        if len(calls) == 1:
            assert messages[-1]["role"] == "tool" and "研究结论是岩桥" in messages[-1]["content"]
            assert "这句不可外传的测试原文" not in str(messages)
        else:
            assert "研究结论是岩桥" not in str(messages) and "研究答复专属" not in str(messages)
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "研究答复专属" if len(calls) == 1 else "普通答复",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    a.chat.handle = upstream
    if change != "none":
        async with a.factory() as db:
            actor, project = await _agent_scope(a, db)
            if change == "revoke":
                await SourceUseService(db, actor=actor, project=project).declare(
                    file_revision_id=f.id,
                    allowed_uses=[],
                    statement="撤回",
                    state="revoked",
                    request_key="revoke",
                )
            if change == "new_revision":
                await ResearchService(db, actor=actor, project_id=project.id).append_revision(
                    receipt.result_id,
                    expected_version=2,
                    base_revision_id=receipt.revision_id,
                    body={"text": "新判断"},
                    verification="user_asserted",
                    citations=[],
                    request_key="edit",
                )
            if change == "unlink":
                await ProjectFileService(
                    db, actor=actor, project_id=project.id, store=store
                ).unlink(f.file_id, expected_version=1)
            await db.commit()
    state = await _settle(a, thread["id"], acc)
    if change != "none":
        assert state["turn"]["status"] == "stale" and calls == [], state
        return
    assert state["turn"]["status"] == "completed", state
    assert len(calls) == 1
    async with a.factory() as db:
        actor, project = await _agent_scope(a, db)
        turn = await db.get(DirectorTurn, UUID(acc["turn_id"]))
        assert turn is not None
        basis = read_source_basis(turn.response_summary["source_basis"])
        with pytest.raises(AppError) as creation_denied:
            await freeze_media_context_sources(
                db,
                basis=basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(thread["id"]),
            )
        assert creation_denied.value.details["code"] == "SOURCE_USE_BLOCKED"
    again = await _accept(a, thread["id"], msg, expected_status=200)
    assert again["turn_id"] == acc["turn_id"]
    saved = (await a.client.get(path)).json()["messages"]
    assert saved[0]["research_ref"] == ref and saved[-1]["content"] == "研究答复专属"
    assert saved[-1]["research_ref"] == ref
    # The Agent fixture seeds a bare project directly. Normal project creation
    # also inserts this empty creative profile before a user can save a direction.
    async with a.factory() as db:
        await _agent_scope(a, db)
        db.add(ProjectCreativeProfile(project_id=a.project_id, start_type="FREE"))
        await db.commit()
    direction_path = f"/api/v1/projects/{a.project_id}/creative-direction"
    headers = {**a.headers, "X-Workspace-Id": str(a.workspace_id)}
    current_read = await a.client.get(direction_path, headers=headers)
    assert current_read.status_code == 200, current_read.text
    current = current_read.json()
    decision = {
        "expected_profile_version": current["profile_version"],
        "direction": "先讲石桥的来历",
        "comparison": {
            "options": [
                {"direction": "石桥来历", "reason": "沿地景组织线索", "cultural_basis": "所选研究"},
                {"direction": "人物游记", "reason": "人物带动叙事", "cultural_basis": "游人为虚构"},
            ],
            "selected_index": 0,
            "source_message_id": saved[0]["id"],
        },
    }
    # A user question cannot be presented as the Director's source response.
    assert (await a.client.post(direction_path, headers=headers, json=decision)).status_code == 404
    decision["comparison"]["source_message_id"] = saved[-1]["id"]
    confirmed = await a.client.post(direction_path, headers=headers, json=decision)
    assert confirmed.status_code == 200, confirmed.text
    assert (await a.client.get(direction_path, headers=headers)).json()["comparison"] == (
        decision["comparison"]
    )
    assert len(calls) == 1
    other = await _accept(a, thread["id"], {"content": "切换普通话题", "request_key": "regular"})
    assert (await _settle(a, thread["id"], other))["turn"]["status"] == "completed"
    assert len(calls) == 2


def _chat_text(request, text):
    body = json.loads(request.content)
    return httpx.Response(
        200,
        json={
            "model": body["model"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": text,
                    },
                }
            ],
        },
    )


def _chat_tool(request, name, arguments):
    body = json.loads(request.content)
    tools = {tool["function"]["name"] for tool in body.get("tools", [])}
    assert name in tools, f"Agent did not offer {name} in {sorted(tools)}"
    return httpx.Response(
        200,
        json={
            "model": body["model"],
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": name,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ],
                    },
                }
            ],
        },
    )


async def _seed_film(agent, store, *, image_binding=None):
    script = (
        "# Episode 1 — 试片\n## Scene 1 — Old bridge / day\n"
        "### Shot 1 — wide\nVisual: 桥亭保护提案词\nDuration: 2\n"
        "### Shot 2 — wide\nVisual: Original visual 2\nDuration: 2"
    )
    episode = {"episode_number": 1, "title": "桥亭", "story_markdown": script}
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        project.work_type, project.planned_episode_count = "single_comic", 1
        db.add(
            ScriptDocument(
                project_id=project.id,
                imported_by=actor.id,
                filename="bridge.md",
                raw_text=script,
                content_hash=sha256(script.encode()).hexdigest(),
            )
        )
        if image_binding is not None:
            await db.commit()
            episode["clips"] = [
                {
                    "source": {"kind": "generated_media", "generation_key": "bridge-frame"},
                    "duration_seconds": 2,
                    "subtitle": "桥亭试片。",
                }
            ]
            episode["generations"] = [
                {
                    "key": "bridge-frame",
                    "draft_shot": {"scene_number": 1, "shot_number": 1},
                    "selection_rule": "approved_plan_technical_selection_v1",
                    "execution": {
                        "stage": "image_keyframe",
                        "mode_id": "text_to_image",
                        "prompt": "由研究转述而来的一束石桥灯影",
                        "requested_binding_id": str(image_binding),
                        "output": {"aspect_ratio": "16:9"},
                    },
                }
            ]
            return {"title": "试片", "episodes": [episode]}

        image = BytesIO()
        Image.new("RGB", (32, 32), "#204060").save(image, format="PNG")
        stored = await store.put_bytes(
            object_key="research-pg/still.png", data=image.getvalue(), mime_type="image/png"
        )
        artifact = Artifact(
            project_id=project.id,
            artifact_type="image",
            storage_state="available",
            mime_type="image/png",
            content_hash=stored.content_hash,
            byte_size=stored.byte_size,
            object_key=stored.object_key,
            width=32,
            height=32,
        )
        db.add(artifact)
        await db.flush()
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=artifact.id,
            allowed_uses=["creation", "export"],
            statement="许可试片剪辑与导出",
            request_key="film-still",
        )
        receipt = await AssetFromArtifactService(db).create_with_receipt(
            project_id=project.id,
            actor=actor,
            request_key="film-still-adopt",
            request=AssetFromArtifactRequest(kind="image", name="静图", artifact_id=artifact.id),
        )
        reference = (await db.scalars(
            select(AssetVersionReference).where(
                AssetVersionReference.asset_version_id == receipt.asset_version_id,
            )
        )).one()
        await db.commit()
    episode["clips"] = [
        {
            "duration_seconds": 2,
            "source": {
                "kind": "asset_version",
                "asset_id": str(receipt.asset_id),
                "asset_version_id": str(receipt.asset_version_id),
                "asset_version_reference_id": str(reference.id),
            },
        }
    ]
    return {"title": "试片", "episodes": [episode]}


async def test_plan_read_rechecks_real_research_and_does_not_send_after_revocation(
    http_agent,
    agent_destinations,
    monkeypatch,
):
    agent = http_agent
    store = InMemoryObjectStore()
    file, _, ref = await _seed_research(agent, store)
    film = await _seed_film(agent, store)
    await _set_file_use(
        agent,
        file.id,
        allowed_uses=["research", "external_processing", "creation", "export"],
    )
    thread = await _open_thread(agent, project_scope=True)
    calls = []

    async def discuss(request):
        calls.append(json.loads(request.content))
        assert "研究结论是岩桥" in str(calls[-1]["messages"])
        return _chat_text(request, "使用所选桥梁研究确认方向")

    agent.chat.handle = discuss
    first = await _accept(
        agent,
        thread,
        {
            "content": "从这份研究出发制作一部短片",
            "request_key": "research-goal",
            "intent": "create_goal",
            "research_ref": ref,
        },
    )
    assert (await _settle(agent, thread, first))["turn"]["status"] == "completed"
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        origin = await db.get(DirectorTurn, UUID(first["turn_id"]))
        assert origin is not None and origin.master_run_id is not None
        basis = read_source_basis(origin.response_summary["source_basis"])
        assert [(item.turn_id, item.kind) for item in basis.origins] == [(origin.id, "research")]
        for destination, resolution in agent_destinations:
            proof = await require_discussion_source(
                db,
                project=project,
                actor_id=actor.id,
                snapshot=origin.intent_snapshot["research"],
                resolution=resolution,
            )
            [admission] = await require_source_basis(
                db,
                basis=basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(thread),
                model_resolution=resolution,
            )
            assert proof["egress"]["destination_revision_id"] == str(destination)
            assert admission["source_grants"] == proof["source_grants"]
            assert "研究结论是岩桥" not in str(admission)
        run_id = origin.master_run_id
        await db.commit()

    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        await ProjectDataPolicy(db, actor=actor, project=project).put(
            expected_revision=0,
            mode="allowlisted",
            allowed_destination_revision_ids=[str(agent_destinations[0][0])],
            allowed_purposes=["research_text", "director_text"],
        )
        await db.commit()
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        with pytest.raises(AppError) as destination_denied:
            await require_source_basis(
                db,
                basis=basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(thread),
                model_resolution=agent_destinations[1][1],
            )
        assert destination_denied.value.details["code"] == "EGRESS_DESTINATION_NOT_ALLOWED"

    async def draft(request):
        body = json.loads(request.content)
        calls.append(body)
        assert "使用所选桥梁研究确认方向" in str(body["messages"]), "Derived reply was absent"
        assert "研究结论是岩桥" not in str(body["messages"]), (
            "Original source unexpectedly reattached"
        )
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            {
                "complete_film": film,
                "max_provider_calls": 0,
            },
        )

    agent.chat.handle = draft
    revision = {"intent": "revise_goal", "master_run_id": str(run_id), "expected_run_revision": 1}
    prepared = await _accept(
        agent,
        thread,
        {
            **revision,
            "content": "根据方向拟定计划",
            "request_key": "film-draft",
        },
    )
    drafted = (await _settle(agent, thread, prepared))["turn"]
    assert drafted["status"] == "completed" and drafted["plan_id"], await _turn_failure(
        agent, drafted
    )
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        plan = await db.get(DirectorMasterRunPlan, UUID(drafted["plan_id"]))
        assert plan is not None
        sources = await require_plan_sources(
            db,
            plan=plan,
            project=project,
            actor_id=actor.id,
            thread_id=UUID(thread),
            model_resolution=agent_destinations[0][1],
        )
        assert sources == basis

    pending = await _accept(
        agent,
        thread,
        {
            **revision,
            "content": "重新查看方案的第一段故事",
            "request_key": "film-read",
            "limits": {"model_calls": 2, "tool_calls": 2},
        },
    )
    turn_id = UUID(pending["turn_id"])
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        turn = await db.get(DirectorTurn, turn_id)
        assert turn is not None
        [base] = turn.intent_snapshot["film_revision_bases"]
        assert base["plan_id"] == str(plan.id) and base["plan_hash"] == plan.plan_hash

    async def read(request):
        calls.append(json.loads(request.content))
        return _chat_tool(
            request,
            "project_film_plan_section_get",
            {
                "base": base,
                "section": "story",
                "episode_number": 1,
            },
        )

    agent.chat.handle = read
    original = DirectorAgentService._model_step

    async def revoke_after_read(service, id_, lease, model, messages, tools, step, **kwargs):
        if id_ == turn_id and step == 2:
            async with agent.factory() as db:
                await _agent_scope(agent, db)
                receipt = (await db.scalars(
                    select(DirectorToolCall).where(
                        DirectorToolCall.turn_id == turn_id,
                        DirectorToolCall.tool_name == "project_film_plan_section_get",
                    )
                )).one()
                assert receipt.result["ok"] is True
                assert "桥亭保护提案词" in str(receipt.result["data"])
            await _set_file_use(agent, file.id, state="revoked")
        return await original(service, id_, lease, model, messages, tools, step, **kwargs)

    monkeypatch.setattr(DirectorAgentService, "_model_step", revoke_after_read)
    before_read = len(calls)
    halted = (await _settle(agent, thread, pending))["turn"]
    assert halted["status"] == "stale" and halted["stop_reason"] == "context_stale", halted
    assert len(calls) == before_read + 1
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        sent = (await db.scalars(
            select(DirectorInvocation).where(DirectorInvocation.turn_id == turn_id)
        )).one()
        assert sent.invocation_key == "agent:model:1" and sent.status == "completed"
        with pytest.raises(AppError) as withdrawn:
            await require_plan_sources(
                db,
                plan=plan,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(thread),
                model_resolution=agent_destinations[0][1],
            )
        assert withdrawn.value.details["code"] == "RESEARCH_CONTEXT_SOURCE_RESTRICTED"


async def _assert_pg_wait(agent, *, waiter, waiting_pid, holder_pid):
    async with agent.factory() as observer, asyncio.timeout(10):
        while not waiter.done():
            blockers = await observer.scalar(
                text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid}
            )
            if holder_pid in blockers:
                return
            await asyncio.sleep(0.01)
    if waiter.done():
        await waiter
    raise AssertionError("The two application-role transactions must actually wait on PostgreSQL")


@pytest.mark.parametrize("first", ["marker", "revocation"])
async def test_research_revocation_orders_with_actual_submission_marker(
    http_agent,
    agent_destinations,
    monkeypatch,
    first,
):
    agent = http_agent
    file, _, ref = await _seed_research(agent, InMemoryObjectStore())
    await _set_file_use(agent, file.id, allowed_uses=["research", "external_processing"])
    thread = await _open_thread(agent, project_scope=True)
    source = await _accept(
        agent,
        thread,
        {
            "content": "解释岩桥",
            "research_ref": ref,
            "request_key": "race-origin",
        },
    )

    async def discuss(request):
        return _chat_text(request, "岩桥原创派生答复")

    agent.chat.handle = discuss
    assert (await _settle(agent, thread, source))["turn"]["status"] == "completed"
    pending = await _accept(agent, thread, {"content": "续谈", "request_key": "race-follow-up"})
    turn_id = UUID(pending["turn_id"])
    requests = []

    async def follow_up(request):
        body = json.loads(request.content)
        requests.append(body)
        assert "岩桥原创派生答复" in str(body["messages"])
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            invocation = (await db.scalars(
                select(DirectorInvocation).where(
                    DirectorInvocation.turn_id == turn_id,
                )
            )).one()
            assert invocation.status == "submission_started"
        return _chat_text(request, "沿原请求完成答复")

    agent.chat.handle = follow_up

    async def revoke(db):
        actor, project = await _agent_scope(agent, db)
        return await SourceUseService(db, actor=actor, project=project).declare(
            file_revision_id=file.id,
            state="revoked",
            allowed_uses=[],
            statement="测试真实撤回",
            request_key="race-withdrawal",
        )

    if first == "marker":
        started = asyncio.Queue()
        unlocked = asyncio.Event()
        original = InvocationService.start

        async def hold_marker(service, **kwargs):
            result = await original(service, **kwargs)
            assert result
            started.put_nowait(await service._session.scalar(text("SELECT pg_backend_pid()")))
            await asyncio.wait_for(unlocked.wait(), timeout=10)
            return result

        monkeypatch.setattr(InvocationService, "start", hold_marker)
        worker = asyncio.create_task(_execute(agent, pending["turn_id"]))
        writers = asyncio.Queue()

        async def withdraw():
            async with agent.factory() as db:
                writers.put_nowait(await db.scalar(text("SELECT pg_backend_pid()")))
                result = await revoke(db)
                await db.commit()
                return result.state

        writer = None
        try:
            holder = await asyncio.wait_for(started.get(), timeout=10)
            writer = asyncio.create_task(withdraw())
            await _assert_pg_wait(
                agent,
                waiter=writer,
                holder_pid=holder,
                waiting_pid=await asyncio.wait_for(writers.get(), timeout=10),
            )
            assert not requests
            unlocked.set()
            assert (await asyncio.wait_for(worker, timeout=15))["status"] == "completed"
            assert await asyncio.wait_for(writer, timeout=10) == "revoked"
        finally:
            unlocked.set()
            tasks = [task for task in (worker, writer) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert len(requests) == 1
        replay = await _execute(agent, pending["turn_id"])
        assert replay["status"] == "completed" and len(requests) == 1
    else:
        waiting = asyncio.Queue()
        guard = DirectorAgentService._guard
        original = DirectorAgentService._model_step
        at_marker = asyncio.Event()

        async def observe_guard(service, session, id_, lease):
            if id_ == turn_id and at_marker.is_set():
                waiting.put_nowait(await session.scalar(text("SELECT pg_backend_pid()")))
            return await guard(service, session, id_, lease)

        async def revoke_before_marker(service, id_, *args, **kwargs):
            if id_ != turn_id:
                return await original(service, id_, *args, **kwargs)
            async with agent.factory() as db:
                withdrawal = await revoke(db)
                assert withdrawal.state == "revoked"
                holder = await db.scalar(text("SELECT pg_backend_pid()"))
                at_marker.set()
                worker = asyncio.create_task(original(service, id_, *args, **kwargs))
                try:
                    await _assert_pg_wait(
                        agent,
                        waiter=worker,
                        holder_pid=holder,
                        waiting_pid=await asyncio.wait_for(waiting.get(), timeout=10),
                    )
                    await db.commit()
                    return await asyncio.wait_for(worker, timeout=10)
                finally:
                    if not worker.done():
                        worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

        monkeypatch.setattr(DirectorAgentService, "_guard", observe_guard)
        monkeypatch.setattr(DirectorAgentService, "_model_step", revoke_before_marker)
        halted = (await _settle(agent, thread, pending))["turn"]
        assert halted["status"] == "stale" and halted["stop_reason"] == "context_stale", halted
        assert not requests
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            assert (
                await db.scalar(
                    select(DirectorInvocation.id).where(
                        DirectorInvocation.turn_id == turn_id,
                    )
                )
                is None
            )
