"""A project research discussion crosses the model boundary only under its own current grant."""

import asyncio
import json
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.models import ProjectCreativeProfile
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import (
    AssetVersionReference,
    ProjectFileRevision,
    Scene,
    ScriptDocument,
    Shot,
)
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.research_models import ResearchResultRevision
from app.assets.source_permissions import SourcePermissions
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.director.agent_sources import (
    formal_story_source_basis,
    freeze_media_context_sources,
    read_source_basis,
    require_plan_sources,
    require_source_basis,
)
from app.director.assistant_models import DirectorToolCall
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key
from app.director.context_assembler import ContextAssembler
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.model_calls import AgentModelCalls
from app.director.research_discussion import require_discussion_source
from app.director.runtime.models import DirectorRuntimeWakeup
from app.director.story_media_sources import read_story_media_sources, require_story_media_sources
from app.director.turn_models import DirectorTurn
from app.execution.models import Artifact
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.slots import ModelSlot
from app.shared.errors import AppError
from app.shared.story_provenance import FormalStoryReadRef
from app.storage import minio_store
from app.storage.minio_store import InMemoryObjectStore, MinioObjectStore
from app.workers import director
from PIL import Image
from sqlalchemy import func, select, text
from test_director_agent_http_pg import (
    _accept,
    _agent_scope,
    _execute,
    _open_thread,
    _settle,
    _turn_failure,
)
from test_director_agent_http_pg import agent_destinations as agent_destinations
from test_director_agent_http_pg import formal_checkpoint as formal_checkpoint
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def _seed_research(agent, store, *, key="research", result_text="研究结论是岩桥"):
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        files = ProjectFileService(db, actor=actor, project_id=project.id, store=store)
        f = await files.upload(
            filename="合成.txt" if key == "research" else f"合成-{key}.txt",
            data=(
                "这句不可外传的测试原文" if key == "research" else f"私有测试原文 {key}"
            ).encode(),
            mime_type="text/plain",
            request_key="file" if key == "research" else f"{key}-file",
        )
        await files.extract(f.id)
        fragments, _ = await files.list_fragments(f.current_extraction_id, limit=1)
        receipt = await ResearchService(db, actor=actor, project_id=project.id).create_result(
            kind="summary",
            body={"text": result_text},
            verification="unverified",
            citations=[CitationInput(file_revision_id=f.id, source_fragment_id=fragments[0].id)],
            request_key=key,
        )
        rev = await db.get(ResearchResultRevision, receipt.revision_id)
        ref = {
            "result_id": str(receipt.result_id),
            "revision_id": str(rev.id),
            "content_hash": rev.content_hash,
        }
        await db.commit()
        return f, receipt, ref


async def _set_file_use(agent, file_revision_id, *, state="declared", allowed_uses=None, key=None):
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        result = await SourceUseService(db, actor=actor, project=project).declare(
            file_revision_id=file_revision_id,
            state=state,
            allowed_uses=allowed_uses or [],
            statement="合成测试研究来源",
            request_key=key or f"file-{state}",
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
    async with a.factory() as db:
        actor, _ = await _agent_scope(a, db)
        await SourcePermissions(db, actor).put("project_file", f.file_id, allow_ai=False)
        await db.commit()
    denied = await a.client.post(path + "/messages", headers=a.headers, json=msg)
    assert denied.status_code == 422 and not a.chat.requests
    async with a.factory() as db:
        actor, _ = await _agent_scope(a, db)
        await SourcePermissions(db, actor).put("project_file", f.file_id, allow_ai=True)
        await db.commit()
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


async def _licensed_still(db, actor, project, store):
    image = BytesIO()
    Image.new("RGB", (32, 32), "#204060").save(image, format="PNG")
    stored = await store.put_bytes(
        object_key=f"projects/{project.id}/research-pg/still.png",
        data=image.getvalue(),
        mime_type="image/png",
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
    reference = (
        await db.scalars(
            select(AssetVersionReference).where(
                AssetVersionReference.asset_version_id == receipt.asset_version_id,
            )
        )
    ).one()
    return {
        "kind": "asset_version",
        "asset_id": str(receipt.asset_id),
        "asset_version_id": str(receipt.asset_version_id),
        "asset_version_reference_id": str(reference.id),
    }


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

        source = await _licensed_still(db, actor, project, store)
        await db.commit()
    episode["clips"] = [
        {
            "duration_seconds": 2,
            "source": source,
        }
    ]
    return {"title": "试片", "episodes": [episode]}


@dataclass
class FormalStoryWorld:
    agent: object
    other_project: object
    store: MinioObjectStore
    thread: str
    source_turn: str
    source_file: UUID
    plan: str
    attempt: UUID
    episode: str
    scene: str
    shots: list[str]
    edit: dict


@pytest.fixture
async def formal_story_world(http_agent, agent_destinations, formal_checkpoint, monkeypatch):
    """A real single-episode N13 story and timeline in the app-role database."""
    origin = http_agent
    created = await origin.client.post(
        "/api/v1/projects",
        headers=origin.headers,
        json={
            "workspace_id": str(origin.workspace_id),
            "name": f"Formal story {uuid4().hex[:8]}",
            "aspect_ratio": "16:9",
            "work_type": "single_comic",
            "planned_episode_count": 1,
            "creative_goal": "核对采用的石桥故事及其来源",
            "audience": "测试观看者",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(origin, project_id=UUID(created.json()["id"]))
    store = MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    async with agent.factory() as db:
        await _agent_scope(origin, db)
        previous = (
            await db.scalars(
                select(ProductionModelProfile).where(
                    ProductionModelProfile.project_id == origin.project_id,
                )
            )
        ).one()
        actor, project = await _agent_scope(agent, db)
        await ProjectDataPolicy(db, actor=actor, project=project).set_allow_external_cloud(
            allow_external_cloud=True,
        )
        db.add(
            ProductionModelProfile(
                workspace_id=agent.workspace_id,
                project_id=agent.project_id,
                name="Formal test Director",
                created_by=actor.id,
                updated_by=actor.id,
                bindings={
                    **previous.bindings,
                    str(ModelSlot.PLANNING_STORYBOARD): previous.bindings[
                        str(ModelSlot.PLANNING_SCRIPT)
                    ],
                },
            )
        )
        licensed = await _licensed_still(db, actor, project, store)
        await db.commit()
    file, _, research = await _seed_research(
        agent, store, key="formal-primary", result_text="FORMAL-PG-ORIGINAL-RESEARCH"
    )
    thread = await _open_thread(agent, project_scope=True)
    story = (
        "# Episode 1 — FORMAL-PG-EPISODE\nFORMAL-PG-EPISODE-BODY\n"
        "## Scene 1 — Bridge / day\nFORMAL-PG-SCENE\n"
        "### Shot 1 — wide\nVisual: FORMAL-PG-SHOT-ONE\nDialogue: Stone bridge one.\n"
        "### Shot 2 — medium\nVisual: FORMAL-PG-SHOT-TWO\nDialogue: Stone bridge two."
    )
    film = {
        "title": "石桥正式试片",
        "episodes": [
            {
                "episode_number": 1,
                "title": "石桥",
                "story_markdown": story,
                "clips": [
                    {"source": licensed, "duration_seconds": 2, "subtitle": "FORMAL-PG-CAPTION"}
                ],
            }
        ],
    }

    async def propose(request):
        payload = json.loads(request.content)
        assert "FORMAL-PG-ORIGINAL-RESEARCH" in str(payload["messages"])
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            {
                "complete_film": film,
                "max_provider_calls": 0,
            },
        )

    agent.chat.handle = propose
    acceptance = await _accept(
        agent,
        thread,
        {
            "content": "采用这项研究制作短片",
            "request_key": "formal-primary-plan",
            "intent": "create_goal",
            "research_ref": research,
        },
    )
    drafted = (await _settle(agent, thread, acceptance))["turn"]
    assert drafted["status"] == "completed" and drafted["plan_id"], await _turn_failure(
        agent, drafted
    )
    project_path = f"/api/v1/projects/{agent.project_id}"
    run_path = f"{project_path}/director/master-runs/{drafted['master_run_id']}"
    proposal = await agent.client.get(f"{run_path}/plans/{drafted['plan_id']}")
    assert proposal.status_code == 200, proposal.text
    plan = proposal.json()
    decision = await agent.client.post(
        f"{project_path}/director/proposals/{plan['proposal_id']}/apply",
        headers=agent.headers,
        json={"decisions": [{"item_id": plan["decision_ref"], "decision": "accepted"}]},
    )
    assert decision.status_code == 200 and decision.json()["accepted"] == [plan["decision_ref"]], (
        decision.text
    )
    plan_id = UUID(plan["id"])
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        flows = {
            flow.flow_key: flow.id
            for flow in await db.scalars(
                select(DirectorBusinessFlowInstance).where(
                    DirectorBusinessFlowInstance.plan_id == plan_id,
                )
            )
        }
    for key in (STORY_FLOW_KEY, film_episode_key(1)):
        await director.execute_business_flow({}, str(flows[key]))
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        steps = {
            step.action_key: step
            for step in await db.scalars(
                select(DirectorBusinessFlowStepAttempt).where(
                    DirectorBusinessFlowStepAttempt.plan_id == plan_id,
                )
            )
        }
        apply = steps["complete_film.apply_story"]
        save = steps["complete_film.save_edit"]
        assert apply.status == save.status == "succeeded"
        assert apply.receipt_ref["proposal_item_ids"]
        episode = apply.receipt_ref["episodes"]["1"]
        [scene] = episode["scene_ids"]
    goal = await agent.client.get(run_path)
    assert goal.status_code == 200, goal.text
    closed = await agent.client.post(
        f"{run_path}/cancel",
        headers=agent.headers,
        json={"expected_revision": goal.json()["revision"]},
    )
    assert closed.status_code == 200 and closed.json()["status"] == "cancelled", closed.text
    return FormalStoryWorld(
        agent,
        origin,
        store,
        thread,
        acceptance["turn_id"],
        file.id,
        plan["id"],
        apply.id,
        episode["episode_id"],
        scene,
        episode["shot_ids"],
        save.receipt_ref,
    )


async def _scoped_thread(agent, kind, scope_id):
    response = await agent.client.post(
        agent.threads_path,
        headers=agent.headers,
        json={"scope_type": kind, "scope_entity_id": scope_id},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _formal_reader(agent, name, arguments, *, text=None, reply="已核对正式版本。"):
    calls = []

    async def read(request):
        body = json.loads(request.content)
        calls.append(body["messages"])
        if len(calls) == 1:
            return _chat_tool(request, name, arguments)
        tool = json.loads(body["messages"][-1]["content"])
        assert (tool["ok"], tool.get("data") is not None) == (text is not None, text is not None)
        if text is not None:
            assert text in str(tool["data"])
        assert "FORMAL-PG-ORIGINAL-RESEARCH" not in str(body["messages"])
        return _chat_text(request, reply)

    agent.chat.handle = read
    return calls


async def test_current_ai_permission_fences_formal_copies_and_the_cloud_marker(formal_story_world):
    world = formal_story_world
    agent = world.agent
    path = f"/api/v1/projects/{agent.project_id}"
    copied = await agent.client.post(f"{path}/scenes/{world.scene}/copy", headers=agent.headers)
    assert copied.status_code == 201, copied.text
    copy_path = f"{path}/scenes/{copied.json()['id']}"
    split_args = {"at_shot_number": 2, "location_name": "材料分场", "time_of_day": "day"}
    preview = await agent.client.post(
        f"{copy_path}/split-preview", headers=agent.headers, json=split_args,
    )
    split = await agent.client.post(f"{copy_path}/split", headers=agent.headers, json={
        **split_args, "preview_fingerprint": preview.json()["preview_fingerprint"],
    })
    assert split.status_code == 201, split.text
    derived = split.json()["id"]
    await _read_formal(
        agent, world.thread, "ai-source-allowed", "scene_get", {"scene_id": derived},
        text="FORMAL-PG-SCENE",
    )

    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        source = await db.get(ProjectFileRevision, world.source_file)
        original = await db.get(DirectorTurn, UUID(world.source_turn))
        research_ref = original.intent_snapshot["research"]["ref"]
        scene = await db.get(Scene, UUID(derived))
        shot = (await db.scalars(select(Shot).where(Shot.scene_id == scene.id))).one()
        frozen = await read_story_media_sources(
            db, project=project, actor_id=actor.id, shot_id=shot.id, semantic={
                "scene_id": str(scene.id), "scene_version": scene.version,
                "shot_id": str(shot.id), "shot_version": shot.version,
            },
        )
        assert frozen
        await require_story_media_sources(db, project=project, actor_id=actor.id, raw=frozen)
        await db.commit()
    async with agent.factory() as db:
        actor, _ = await _agent_scope(agent, db)
        await SourcePermissions(db, actor).put("project_file", source.file_id, allow_ai=False)
        await db.commit()

    calls = []

    async def no_provider(request):
        calls.append(json.loads(request.content))
        pytest.fail("Protected context must be stopped before the model request")

    agent.chat.handle = no_provider
    incoming = f"{agent.threads_path}/{world.thread}/messages"
    refused = await agent.client.post(incoming, headers=agent.headers, json={
        "content": "核对已归档的资料", "request_key": "archived-direct",
        "research_ref": research_ref,
    })
    assert refused.status_code == 422 and calls == []
    for target in (world.scene, copied.json()["id"], derived):
        observed = _formal_reader(agent, "scene_get", {"scene_id": target})
        pending = await _accept(agent, world.thread, {
            "content": "读取指定的场景", "request_key": f"archived-{target}",
        })
        await _settle(agent, world.thread, pending)
        assert observed and "FORMAL-PG-SCENE" not in str(observed)
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        with pytest.raises(AppError):
            await require_story_media_sources(db, project=project, actor_id=actor.id, raw=frozen)

    # With the source enabled again, the independent cloud switch still stops the POST.
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        await SourcePermissions(db, actor).put("project_file", source.file_id, allow_ai=True)
        await ProjectDataPolicy(db, actor=actor, project=project).set_allow_external_cloud(
            allow_external_cloud=False,
        )
        await db.commit()
    agent.chat.handle = no_provider
    refused = await agent.client.post(incoming, headers=agent.headers, json={
        "content": "核对资料", "request_key": "cloud-closed", "research_ref": research_ref,
    })
    assert refused.status_code == 422 and "EGRESS_EXTERNAL_CLOUD_DISABLED" in refused.text
    assert calls == []


async def _read_formal(agent, thread, key, name, arguments, *, text=None, reply="已核对正式版本。"):
    calls = _formal_reader(agent, name, arguments, text=text, reply=reply)
    incoming = await _accept(agent, thread, {"content": "读取实际采用的内容", "request_key": key})
    result = (await _settle(agent, thread, incoming))["turn"]
    assert result["status"] == "completed" and len(calls) == 2, await _turn_failure(agent, result)
    return result


@pytest.mark.parametrize(
    ("location", "allow_external"), [("external", False), ("external", True), ("local", False)],
)
async def test_library_tool_text_is_rechecked_at_the_remote_model_marker(
    http_agent, agent_destinations, location, allow_external,
):
    agent = http_agent
    if location == "local":
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            profile = (await db.scalars(select(ProductionModelProfile).where(
                ProductionModelProfile.project_id == agent.project_id,
            ))).one()
            slot = str(ModelSlot.PLANNING_SCRIPT)
            profile.bindings = {**profile.bindings, slot: {
                **profile.bindings[slot], "model_id": agent_destinations[1][1]["model_id"],
            }}
            await db.commit()
    can_send = location == "local" or allow_external
    marker = "Stone Gable Conservation Notes"
    created = await agent.client.post("/api/v1/knowledge/entries", headers=agent.headers, json={
        "workspace_id": str(agent.workspace_id), "kind": "summary", "title": "馆藏手记",
        "body": {"text": marker}, "request_key": "remote-library-source",
        "allowed_uses": ["research", "external_processing"] if allow_external else ["research"],
    })
    assert created.status_code == 201, created.text
    entry_id = created.json()["entry_id"]
    requests = []

    async def model(request):
        body = json.loads(request.content)
        requests.append(body["messages"])
        if len(requests) == 1:
            assert marker not in str(body["messages"])
            return _chat_tool(request, "knowledge_read_chunk", {
                "doc_id": entry_id, "chunk_range": {"start": 0, "end": 0},
            })
        assert can_send and marker in str(body["messages"])
        return _chat_text(request, "已核对馆藏手记。")

    agent.chat.handle = model
    thread = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread, {
        "content": "阅读馆藏手记", "request_key": "library-read",
    })
    turn_id = UUID(accepted["turn_id"])
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert len(requests) == (2 if can_send else 1), await _turn_failure(agent, turn)
    assert turn["status"] == ("completed" if can_send else "stale"), (
        await _turn_failure(agent, turn)
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        calls = list(await db.scalars(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == turn_id,
        )))
        assert len(calls) == 1 and calls[0].result["ok"] is True
        assert marker in str(calls[0].result["data"])
        invoked = list(await db.scalars(select(DirectorInvocation.invocation_key).where(
            DirectorInvocation.turn_id == turn_id,
            DirectorInvocation.invocation_key.startswith("agent:model:"),
        )))
        expected = ["agent:model:1", "agent:model:2"] if can_send else ["agent:model:1"]
        assert sorted(invoked) == expected


@pytest.mark.asyncio
async def test_formal_story_pg_retains_origins_across_threads_and_edits(formal_story_world):
    world = formal_story_world
    agent = world.agent
    path = f"/api/v1/projects/{agent.project_id}"
    shot_id = world.shots[0]
    same = await _read_formal(
        agent,
        world.thread,
        "formal-same-thread",
        "scene_get",
        {"scene_id": world.scene},
        text="FORMAL-PG-SCENE",
    )
    scene_thread = await _scoped_thread(agent, "scene", world.scene)
    page = await _read_formal(
        agent,
        scene_thread,
        "formal-scene-page",
        "shots_list",
        {"scene_id": world.scene, "limit": 2},
        text="FORMAL-PG-SHOT-TWO",
    )
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        saved = await db.get(DirectorTurn, UUID(page["turn_id"]))
        tool = saved.response_summary["tool_source_bases"]["shots_list"]
        refs = tool["formal_story_reads"]
        assert {item["observed"]["id"] for item in refs} == set(world.shots)
        assert {(item["plan_id"], item["attempt_id"]) for item in refs} == {
            (world.plan, str(world.attempt))
        }
        forged = FormalStoryReadRef.model_validate({**refs[0], "attempt_id": str(uuid4())})
        forged_basis = await formal_story_source_basis(
            db,
            project=project,
            actor_id=actor.id,
            refs=[forged],
        )
        assert forged_basis.origins and forged_basis.origins[0].formal_read == forged
        with pytest.raises(AppError) as denied:
            await require_source_basis(
                db,
                basis=forged_basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(scene_thread),
                model_resolution=dict(saved.model_resolution),
            )
        assert denied.value.details["code"] == "CONTEXT_SOURCE_UNPROVEN"
        invocation = (
            await db.scalars(
                select(DirectorInvocation).where(
                    DirectorInvocation.turn_id == saved.id,
                    DirectorInvocation.invocation_key == "agent:model:2",
                )
            )
        ).one()
        assert all(
            binding["formal_read"]["plan_id"] == world.plan
            for binding in invocation.request_snapshot["source_basis"]["origins"]
        )
    public_tool = await agent.client.get(f"{path}/director/turns/{same['turn_id']}/tools")
    assert public_tool.status_code == 200, public_tool.text
    assert str(world.source_file) not in public_tool.text

    copy = await agent.client.post(f"{path}/scenes/{world.scene}/copy", headers=agent.headers)
    assert copy.status_code == 201, copy.text
    copied_scene = copy.json()["id"]
    copied_shots = (await agent.client.get(f"{path}/scenes/{copied_scene}/workspace")).json()[
        "shots"
    ]
    assert copied_scene != world.scene and all(
        shot["id"] not in world.shots for shot in copied_shots
    )
    split_body = {"at_shot_number": 2, "location_name": "石桥分场", "time_of_day": "day"}
    preview = await agent.client.post(
        f"{path}/scenes/{copied_scene}/split-preview", headers=agent.headers, json=split_body
    )
    assert preview.status_code == 200, preview.text
    split = await agent.client.post(
        f"{path}/scenes/{copied_scene}/split",
        headers=agent.headers,
        json={**split_body, "preview_fingerprint": preview.json()["preview_fingerprint"]},
    )
    assert split.status_code == 201, split.text
    split_id = split.json()["id"]
    assert split_id not in {world.scene, copied_scene}
    derived_thread = await _scoped_thread(agent, "scene", split_id)
    derived = await _read_formal(
        agent,
        derived_thread,
        "formal-split-page",
        "scene_get",
        {"scene_id": split_id},
        text="FORMAL-PG-SCENE",
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        observed = await db.get(DirectorTurn, UUID(derived["turn_id"]))
        [receipt] = observed.response_summary["tool_source_bases"]["scene_get"][
            "formal_story_reads"
        ]
        assert receipt["observed"]["id"] == split_id and receipt["applied"]["id"] == world.scene
        assert len(receipt["derivation_event_ids"]) == 2
    copied_shot_thread = await _scoped_thread(agent, "shot", copied_shots[1]["id"])
    await _read_formal(
        agent,
        copied_shot_thread,
        "formal-copy-shot",
        "shot_get",
        {"shot_id": copied_shots[1]["id"]},
        text="FORMAL-PG-SHOT-TWO",
    )

    foreign_thread = await _open_thread(world.other_project, project_scope=True)
    await _read_formal(
        world.other_project, foreign_thread, "formal-foreign-shot", "shot_get", {"shot_id": shot_id}
    )

    # A real second licensed source contributes to a normal AI prompt proposal.
    second_file, _, second_source = await _seed_research(
        agent, world.store, key="formal-secondary", result_text="FORMAL-PG-SECONDARY-RESEARCH"
    )
    await _set_file_use(
        agent,
        second_file.id,
        allowed_uses=["research", "external_processing"],
        key="formal-secondary-grant",
    )

    async def second_reply(request):
        assert "FORMAL-PG-SECONDARY-RESEARCH" in str(json.loads(request.content)["messages"])
        return _chat_text(request, "FORMAL-PG-SECONDARY-INTERPRETATION")

    agent.chat.handle = second_reply
    secondary = await _accept(
        agent,
        world.thread,
        {
            "content": "讨论第二条资料",
            "request_key": "formal-secondary-read",
            "research_ref": second_source,
        },
    )
    assert (await _settle(agent, world.thread, secondary))["turn"]["status"] == "completed"

    async def propose_edit(request):
        body = json.loads(request.content)
        assert "FORMAL-PG-SECONDARY-INTERPRETATION" in str(body["messages"])
        last = body["messages"][-1]
        if last["role"] != "tool":
            return _chat_tool(request, "shot_get", {"shot_id": shot_id})
        read = json.loads(last["content"])
        assert read["ok"] and "FORMAL-PG-SHOT-ONE" in str(read["data"])
        return _chat_tool(
            request,
            "shot_prompt_propose",
            {
                "shot_id": shot_id,
                "expected_version": read["data"]["version"],
                "image_prompt": "FORMAL-PG-AI-EDIT",
                "rationale": "按第二条资料修正画面提示。",
            },
        )

    agent.chat.handle = propose_edit
    edit = await _accept(
        agent, world.thread, {"content": "按资料提出新的画面提示", "request_key": "formal-ai-edit"}
    )
    proposed = (await _settle(agent, world.thread, edit))["turn"]
    assert proposed["status"] == "completed" and proposed["proposal_ids"], await _turn_failure(
        agent, proposed
    )
    [proposal_id] = proposed["proposal_ids"]
    [item_id] = proposed["proposal_item_ids"]
    applied = await agent.client.post(
        f"{path}/director/proposals/{proposal_id}/apply",
        headers=agent.headers,
        json={"decisions": [{"item_id": item_id, "decision": "accepted"}]},
    )
    assert applied.status_code == 200 and applied.json()["accepted"] == [item_id], applied.text
    # Read the page in the original scene scope, joining Plan and ordinary AI ancestry.
    reply = "FORMAL-PG-PROTECTED-REPLY"
    changed = await _read_formal(
        agent,
        scene_thread,
        "formal-page-after-edit",
        "shots_list",
        {"scene_id": world.scene},
        text="FORMAL-PG-AI-EDIT",
        reply=reply,
    )
    history_calls = []

    async def history_reply(request):
        messages = json.loads(request.content)["messages"]
        history_calls.append(messages)
        return _chat_text(request, "请重新读取当前正式内容。")

    agent.chat.handle = history_reply
    before_legacy = await _accept(
        agent,
        scene_thread,
        {"content": "核对当前来源", "request_key": "formal-history-before-legacy"},
    )
    assert (await _settle(agent, scene_thread, before_legacy))["turn"]["status"] == "completed"
    assert reply in str(history_calls[0])
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        saved = await db.get(DirectorTurn, UUID(changed["turn_id"]))
        sources = saved.response_summary["source_basis"]["origins"]
        assert {item["turn_id"] for item in sources} == {world.source_turn, secondary["turn_id"]}
        read = saved.response_summary["tool_source_bases"]["shots_list"]
        assert any(item.get("proposal_item_id") == item_id for item in read["formal_story_reads"])

        # Simulate a retained old receipt missing only the provenance envelope.
        # The genuine published tool result and the actual accepted decisions stay intact.
        saved.response_summary = {**saved.response_summary, "tool_source_bases": {}}
        await db.commit()
    continued = await _accept(
        agent, scene_thread, {"content": "继续核对", "request_key": "formal-legacy"}
    )
    assert (await _settle(agent, scene_thread, continued))["turn"]["status"] == "completed"
    assert len(history_calls) == 2 and reply not in str(history_calls[1])


@pytest.mark.parametrize("change", ["withdrawal", "shot_version"])
async def test_formal_read_pg_rechecks_current_proofs_at_the_text_marker(
    formal_story_world,
    monkeypatch,
    change,
):
    world = formal_story_world
    agent = world.agent
    shot_id = world.shots[0]
    thread = await _scoped_thread(agent, "scene", world.scene)
    calls = _formal_reader(agent, "shot_get", {"shot_id": shot_id}, text="FORMAL-PG-SHOT-ONE")
    accepted = await _accept(
        agent, thread, {"content": "读取镜头并回答", "request_key": "formal-marker"}
    )
    turn_id = UUID(accepted["turn_id"])
    before = AgentModelCalls.model_step
    changed = False

    async def at_marker(service, current_id, lease, model, messages, tools, step, **kwargs):
        nonlocal changed
        if current_id == turn_id and step == 2:
            async with agent.factory() as db:
                await _agent_scope(agent, db)
                persisted = (
                    await db.scalars(
                        select(DirectorToolCall).where(
                            DirectorToolCall.turn_id == turn_id,
                            DirectorToolCall.call_id == "shot_get",
                        )
                    )
                ).one()
                assert persisted.result["ok"] is True
                assert "FORMAL-PG-SHOT-ONE" in str(persisted.result["data"])
                shot = await db.get(Shot, UUID(shot_id))
                version = shot.version
            if change == "withdrawal":
                await _set_file_use(
                    agent, world.source_file, state="revoked", key="formal-marker-revoke"
                )
            else:
                response = await agent.client.patch(
                    f"/api/v1/projects/{agent.project_id}/shots/{shot_id}/design",
                    headers=agent.headers,
                    json={
                        "expected_version": version,
                        "image_prompt": "Owner saved a later version",
                    },
                )
                assert response.status_code == 200, response.text
                assert response.json()["version"] > version
            changed = True
        return await before(service, current_id, lease, model, messages, tools, step, **kwargs)

    monkeypatch.setattr(AgentModelCalls, "model_step", at_marker)
    result = (await _settle(agent, thread, accepted))["turn"]
    assert changed and len(calls) == 1
    assert (result["status"], result["stop_reason"]) == ("stale", "context_stale"), (
        await _turn_failure(agent, result)
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        [phase] = list(
            await db.scalars(
                select(DirectorInvocation.invocation_key).where(
                    DirectorInvocation.turn_id == turn_id,
                )
            )
        )
        assert phase == "agent:model:1"


async def test_formal_text_bridge_scope_and_detached_save_pg(formal_story_world):
    world = formal_story_world
    agent = world.agent
    path = f"/api/v1/projects/{agent.project_id}"
    shot_id = world.shots[0]
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        shot = await db.get(Shot, UUID(shot_id))
        version = shot.version
        original_prompt = shot.image_prompt
    session_id = world.edit["edit_session_id"]
    edit_path = f"{path}/edit-sessions/{session_id}"
    edit = await agent.client.get(edit_path)
    assert edit.status_code == 200, edit.text
    [clip] = edit.json()["timeline"]["clips"]
    assert clip["subtitle"] == "FORMAL-PG-CAPTION"

    captured = []
    story_request = {"request_key": "formal-fixed-story", "brief": "按已采用的石桥故事建议下一稿"}
    shot_request = {
        "request_key": "formal-fixed-shot",
        "user_instruction": "修改光线",
        "scene_id": world.scene,
        "shot_id": shot_id,
        "expected_shot_version": version,
    }
    edit_request = {
        "request_key": "formal-fixed-edit",
        "expected_session_version": world.edit["timeline_version"],
        "user_instruction": "核对并建议字幕",
    }
    story_url = f"{path}/story/proposals/generate"
    shot_url = f"{path}/director/shots/{shot_id}/suggestion"
    edit_url = f"{edit_path}/director-suggestion"
    story_output = {
        "episode_number": 1,
        "title": "建议草稿",
        "synopsis": "正式方案的草稿备选",
        "scenes": [
            {
                "scene_number": 1,
                "location_name": "石桥",
                "time_of_day": "day",
                "synopsis": "草案场景",
                "shots": [
                    {
                        "shot_number": 1,
                        "shot_type": "wide",
                        "visual": "草案镜头",
                        "dialogue": "",
                        "camera_move": "static",
                    }
                ],
            }
        ],
    }
    shot_output = {
        "base_shot_version": version,
        "suggested_image_prompt": "FORMAL-PG-DETACHED-PROMPT",
        "suggested_video_prompt": shot.video_prompt,
        "suggested_director_state": {},
        "change_summary": "修改原镜头光线。",
    }
    edit_output = {
        "base_session_version": world.edit["timeline_version"],
        "plan": {
            "operations": [
                {
                    "operation": "set_clip_subtitle",
                    "clip_id": clip["id"],
                    "subtitle": "建议字幕",
                }
            ]
        },
        "rationale": "保留正式事实",
        "benefit": "字幕清楚",
        "cost": "需要确认",
        "risk": "字幕修改",
        "impact": "当前剪辑",
    }

    def respond(expected, output):
        async def structured(request):
            payload = json.loads(request.content)
            captured.append(payload["messages"])
            assert expected in str(payload["messages"])
            assert "FORMAL-PG-ORIGINAL-RESEARCH" not in str(payload["messages"])
            assert str(world.source_file) not in request.content.decode()
            return _chat_text(request, json.dumps(output, ensure_ascii=False))

        return structured

    cases = (
        (story_url, story_request, "FORMAL-PG-EPISODE-BODY", story_output, "story"),
        (shot_url, shot_request, "FORMAL-PG-SHOT-ONE", shot_output, "shot"),
        (edit_url, edit_request, "FORMAL-PG-CAPTION", edit_output, "edit_session"),
    )
    results = {}
    for endpoint, request, expected, output, scope in cases:
        agent.chat.handle = respond(expected, output)
        response = await agent.client.post(endpoint, headers=agent.headers, json=request)
        assert response.status_code in {200, 201}, response.text
        assert str(world.source_file) not in response.text
        results[scope] = response.json()
    assert len(captured) == 3
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        for scope in results:
            turn = (
                await db.scalars(
                    select(DirectorTurn).where(
                        DirectorTurn.project_id == agent.project_id,
                        DirectorTurn.scope_type == scope,
                        DirectorTurn.turn_kind == "workflow",
                    )
                )
            ).one()
            invocation = (
                await db.scalars(
                    select(DirectorInvocation).where(
                        DirectorInvocation.turn_id == turn.id,
                        DirectorInvocation.status == "completed",
                    )
                )
            ).one()
            assert {
                origin["turn_id"]
                for origin in invocation.request_snapshot["source_basis"]["origins"]
            } == {world.source_turn}
            refs = invocation.request_snapshot["formal_source_reads"]
            assert refs and {ref["plan_id"] for ref in refs} == {world.plan}
            if scope == "story":
                assert world.episode in {ref["observed"]["id"] for ref in refs}
        shot = await db.get(Shot, UUID(shot_id))
        assert (shot.version, shot.image_prompt) == (version, original_prompt)

    evidence = results["shot"]["director_evidence"]
    turn_url = f"{path}/director/turns/{evidence['turn_id']}"
    before_start = await agent.client.get(turn_url)
    assert before_start.status_code == 200, before_start.text
    execution = UUID(before_start.json()["runtime_execution_id"])

    async def drive_wakeup(kind):
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            pending = (
                await db.scalars(
                    select(DirectorRuntimeWakeup).where(
                        DirectorRuntimeWakeup.runtime_execution_id == execution,
                        DirectorRuntimeWakeup.kind == kind,
                        DirectorRuntimeWakeup.completed_at.is_(None),
                    )
                )
            ).one()
        executed = await director.execute_director_runtime_wakeup({}, str(pending.id))
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            receipt = await db.get(DirectorRuntimeWakeup, pending.id)
            assert (
                executed and receipt.completed_at is not None and receipt.dead_letter_at is None
            ), (
                kind,
                receipt.attempt_count,
                receipt.last_error,
            )

    await drive_wakeup("start")
    ready = await agent.client.get(turn_url)
    assert ready.status_code == 200, ready.text
    decision = ready.json()
    assert decision["status"] == "awaiting_user"
    assert decision["runtime_revision"] > 0
    accepted = await agent.client.post(
        f"{path}/director/runtime/turns/{evidence['turn_id']}/decision",
        headers=agent.headers,
        json={
            "signal_id": str(uuid4()),
            "expected_revision": decision["revision"],
            "expected_runtime_revision": decision["runtime_revision"],
            "decision": "accept",
            "accepted_operation_indices": [0],
        },
    )
    assert accepted.status_code == 202, accepted.text
    await drive_wakeup("resume")
    save_url = f"{path}/shots/{shot_id}/design"
    draft_ref = {"turn_id": evidence["turn_id"], "output_hash": decision["output_hash"]}
    save_payload = {
        "expected_version": version,
        "image_prompt": shot_output["suggested_image_prompt"],
    }
    for supplied, code in (
        ({}, "SHOT_SUGGESTION_DRAFT_REQUIRED"),
        ({"suggestion": {**draft_ref, "output_hash": "0" * 64}}, "SHOT_SUGGESTION_DRAFT_STALE"),
    ):
        denied = await agent.client.patch(
            save_url, headers=agent.headers, json={**save_payload, **supplied}
        )
        assert denied.status_code == 409 and denied.json()["details"]["code"] == code, denied.text
    saved = await agent.client.patch(
        save_url, headers=agent.headers, json={**save_payload, "suggestion": draft_ref}
    )
    assert saved.status_code == 200 and saved.json()["version"] == version + 1, saved.text
    assert saved.json()["image_prompt"] == shot_output["suggested_image_prompt"]
    reader = await _scoped_thread(agent, "shot", shot_id)
    read = await _read_formal(
        agent,
        reader,
        "formal-detached-read",
        "shot_get",
        {"shot_id": shot_id},
        text=shot_output["suggested_image_prompt"],
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        stored = await db.get(DirectorTurn, UUID(read["turn_id"]))
        refs = stored.response_summary["tool_source_bases"]["shot_get"]["formal_story_reads"]
        assert any(ref.get("draft") == draft_ref for ref in refs)
        sent = select(func.count(DirectorInvocation.id)).where(
            DirectorInvocation.project_id == agent.project_id,
            DirectorInvocation.submission_started_at.is_not(None),
        )
        before = await db.scalar(sent)
    await _set_file_use(agent, world.source_file, state="revoked", key="formal-fixed-writes-revoke")
    agent.chat.handle = lambda _request: pytest.fail(
        "Revoked formal text reached external transport"
    )
    for endpoint, request, _, _, scope in cases:
        denied_request = {**request, "request_key": f"formal-revoked-{scope}"}
        if scope == "shot":
            denied_request["expected_shot_version"] = saved.json()["version"]
        denied = await agent.client.post(endpoint, headers=agent.headers, json=denied_request)
        assert denied.status_code in {409, 422}, denied.text
        details = denied.json()["details"]
        assert details.get("transport_error_code", details.get("code")) == (
            "RESEARCH_CONTEXT_SOURCE_RESTRICTED"
        ), denied.text
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        assert await db.scalar(sent) == before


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
    original = AgentModelCalls.model_step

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

    monkeypatch.setattr(AgentModelCalls, "model_step", revoke_after_read)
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
        guard = ContextAssembler.guard
        original = AgentModelCalls.model_step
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

        monkeypatch.setattr(ContextAssembler, "guard", observe_guard)
        monkeypatch.setattr(AgentModelCalls, "model_step", revoke_before_marker)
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
