"""Research and formal story fixtures for Director PostgreSQL tests."""

import json
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import AssetVersionReference, ScriptDocument
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.research_models import ResearchResultRevision
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key
from app.execution.models import Artifact
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.slots import ModelSlot
from app.storage import minio_store
from app.storage.minio_store import MinioObjectStore
from app.workers import director
from PIL import Image
from sqlalchemy import select
from tests.fixtures.director_http_pg import (
    _accept,
    _agent_scope,
    _open_thread,
    _settle,
    _turn_failure,
)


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


async def _licensed_still(db, actor, project, store, *, size=(32, 32)):
    image = BytesIO()
    Image.new("RGB", size, "#204060").save(image, format="PNG")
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
        width=size[0],
        height=size[1],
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


async def _read_formal(agent, thread, key, name, arguments, *, text=None, reply="已核对正式版本。"):
    calls = _formal_reader(agent, name, arguments, text=text, reply=reply)
    incoming = await _accept(agent, thread, {"content": "读取实际采用的内容", "request_key": key})
    result = (await _settle(agent, thread, incoming))["turn"]
    assert result["status"] == "completed" and len(calls) == 2, await _turn_failure(agent, result)
    return result
