"""The typed film goal keeps proposal and control boundaries through HTTP."""

import json
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from app.access.models import Project, Workspace
from app.assets.models import ScriptDocument
from app.director.event_consumer import DirectorEventConsumer
from app.director.inbox import DIRECTOR_CONSUMER_ID
from app.director.inbox_models import DirectorInbox
from app.director.wakeup import process_director_wakeup
from app.events.models import EventLog
from app.execution.models import NodeRun
from app.production.application.facts import ProductionFacts
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.fixtures.director_http_pg import _accept, _execute
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database


async def consume_delivery_notice(agent, event_id):
    consumer = DirectorEventConsumer(agent.factory, AsyncMock(), consumer_name="delivery-test")
    inbox_id = await consumer.receive(message_id="1-1", event_id=event_id)
    return await process_director_wakeup(
        agent.factory, inbox_id=inbox_id, production_read_factory=ProductionFacts,
    )


async def process_delivery_notices(agent):
    with Session(agent.database.engine) as db:
        events = list(
            db.scalars(
                select(EventLog.event_id)
                .where(
                    EventLog.project_id == agent.project_id,
                    EventLog.event_type.in_(
                        (
                            "master_run_plan_applied",
                            "master_run_changed",
                            "proposal_decided",
                            "project_changed",
                            "delivery_facts_changed",
                        )
                    ),
                    ~select(DirectorInbox.id)
                    .where(
                        DirectorInbox.event_id == EventLog.event_id,
                        DirectorInbox.consumer_id == DIRECTOR_CONSUMER_ID,
                    )
                    .exists(),
                )
                .order_by(EventLog.occurred_at, EventLog.id)
            )
        )
    for event_id in events:
        assert await consume_delivery_notice(agent, event_id), event_id
    return events


async def test_complete_film_goal_via_project_conversation(http_agent, monkeypatch):
    agent = http_agent
    script = (
        "# Episode 1 — Bridge\n## Scene 1 — Bridge\n"
        "### Shot 1 — wide\nVisual: Original visual 1\n"
        "### Shot 2 — medium\nVisual: Original visual 2"
    )
    with Session(agent.database.engine) as db:
        project = db.get(Project, agent.project_id)
        project.work_type, project.planned_episode_count = "single_comic", 1
        owner = db.get(Workspace, agent.workspace_id).owner_user_id
        db.add(
            ScriptDocument(
                project_id=project.id,
                imported_by=owner,
                filename="bridge.md",
                raw_text=script,
                content_hash=sha256(script.encode()).hexdigest(),
            )
        )
        db.commit()
    film = {
        "title": "Bridge",
        "episodes": [
            {
                "episode_number": 1,
                "title": "Bridge",
                "story_markdown": script,
                "clips": [
                    {
                        "source": {
                            "kind": "public_material",
                            "publication_id": str(uuid4()),
                            "publication_item_id": str(uuid4()),
                            "public_asset_link_id": str(uuid4()),
                        },
                        "duration_seconds": 2,
                    }
                ],
            }
        ],
    }

    async def licensed_source_fixture(*args, **kwargs):
        # The asset suite covers licensing; this fixture isolates the real HTTP plan state machine.
        return {"schema_version": 2, "clips": []}

    monkeypatch.setattr(
        "app.director.master_run_film_scope.freeze_timeline", licensed_source_fixture,
    )
    calls = []

    async def plan_model(request):
        body = json.loads(request.content)
        (tool,) = [
            item["function"]
            for item in body["tools"]
            if item["function"]["name"] == "project_delivery_plan_propose"
        ]
        parameters = tool["parameters"]
        # Exactly one path is permitted: a new detailed plan, a compact saved
        # story plan, or a revision. The other two keys must be absent.
        choices = {"complete_film", "saved_film", "revision"}
        assert set(parameters["properties"]) == choices | {
            "max_model_calls", "max_tool_calls", "max_provider_calls",
        }
        assert len(parameters["oneOf"]) == len(choices)
        for branch in parameters["oneOf"]:
            [selected] = branch["required"]
            assert selected in choices
            assert {
                item["required"][0] for item in branch["not"]["anyOf"]
            } == choices - {selected}
        calls.append(request.url.path)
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
                                    "id": "film-plan",
                                    "type": "function",
                                    "function": {
                                        "name": "project_delivery_plan_propose",
                                        "arguments": json.dumps(
                                            {"complete_film": film, "max_provider_calls": 0}
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    monkeypatch.setattr(agent.chat, "handle", plan_model)
    thread = await agent.client.post(
        agent.threads_path,
        headers=agent.headers,
        json={"scope_type": "project", "scope_entity_id": str(agent.project_id)},
    )
    tid = thread.json()["id"]
    original = {"intent": "create_goal", "content": "制作一段桥边短片", "request_key": "film"}
    accepted = await _accept(agent, tid, original)
    processed = await _execute(agent, accepted["turn_id"])
    assert processed["status"] == "completed", processed
    goals = f"/api/v1/projects/{agent.project_id}/director/master-runs"
    (goal,) = (await agent.client.get(goals)).json()["items"]
    assert goal["status"] == "planning" and goal["current_plan_id"] is None
    path = f"{goals}/{goal['id']}"
    plans = await agent.client.get(f"{path}/plans")
    [plan] = plans.json()
    assert plan["decision_status"] == "pending"
    assert plan["complete_film"]["title"] == film["title"]
    assert plan["complete_film"]["max_provider_calls"] == 0
    assert (await agent.client.get(f"{path}/business-flows")).json()["items"] == []
    assert (
        await agent.client.post(f"{path}/plans", headers=agent.headers, json={})
    ).status_code == 405
    assert (
        await agent.client.post(f"{path}/verify", headers=agent.headers, json={})
    ).status_code == 404

    async def approve(candidate):
        return await agent.client.post(
            f"/api/v1/projects/{agent.project_id}/director/proposals/{candidate['proposal_id']}/apply",
            headers=agent.headers,
            json={"decisions": [{"item_id": candidate["decision_ref"], "decision": "accepted"}]},
        )

    for _ in range(2):
        applied = await approve(plan)
        assert applied.json()["accepted"] == [plan["decision_ref"]], applied.text
    running = (await agent.client.get(path)).json()
    assert running["current_plan_id"] == plan["id"]
    assert "verify" not in running["available_actions"]
    assert running["last_verification"] is None

    async def control(operation, revision):
        response = await agent.client.post(
            f"{path}/{operation}",
            headers=agent.headers,
            json={"expected_revision": revision, "reason": "Synthetic control"},
        )
        assert response.status_code == 200, response.text
        return response.json()

    paused = await control("pause", running["revision"])
    assert paused["status"] == "paused"
    old_revision = paused["result_revision"]

    def base_ref(candidate, kind):
        return {
            "kind": kind,
            "plan_id": candidate["id"],
            "plan_revision": candidate["revision"],
            "plan_hash": candidate["plan_hash"],
            "run_revision": old_revision,
        }

    replacement_body = {
        "expected_run_revision": old_revision,
        "film": {**film, "title": "Bridge at dusk"},
        "base": base_ref(plan, "accepted"),
    }

    async def propose(body):
        return await agent.client.post(
            f"{path}/plans/complete-film",
            headers=agent.headers,
            json=body,
        )

    stale = await propose({**replacement_body, "expected_run_revision": old_revision - 1})
    assert stale.status_code == 409
    missing = await propose({
        key: value for key, value in replacement_body.items() if key != "base"
    })
    assert missing.status_code == 409 and "MASTER_RUN_PLAN_BASE_REQUIRED" in missing.text
    wrong_hash = await propose({
        **replacement_body, "base": {**replacement_body["base"], "plan_hash": "0" * 64},
    })
    assert wrong_hash.status_code == 409 and "MASTER_RUN_PLAN_STALE" in wrong_hash.text
    proposed = await propose(replacement_body)
    assert proposed.status_code == 201, proposed.text
    replacement = proposed.json()
    stale_base = await propose(replacement_body)
    assert stale_base.status_code == 409 and "MASTER_RUN_PLAN_STALE" in stale_base.text
    pending_body = {**replacement_body, "base": base_ref(replacement, "pending")}
    assert (await propose(pending_body)).json() == replacement
    assert replacement["decision_status"] == "pending"
    assert (await agent.client.get(path)).json()["current_plan_id"] == plan["id"]

    with Session(agent.database.engine) as db:
        project = db.get(Project, agent.project_id)
        project.version += 1
        db.commit()
    stale_apply = await approve(replacement)
    assert stale_apply.json()["failed"] and not stale_apply.json()["accepted"], stale_apply.text
    refreshed = await propose(pending_body)
    assert refreshed.status_code == 201, refreshed.text
    refreshed_plan = refreshed.json()
    assert refreshed_plan["id"] != replacement["id"]
    approved = await approve(refreshed_plan)
    assert approved.json()["accepted"] == [refreshed_plan["decision_ref"]], approved.text
    moved = (await agent.client.get(path)).json()
    assert moved["status"] == "paused" and moved["control_epoch"] == paused["control_epoch"] + 1
    assert (
        moved["current_plan_id"] == refreshed_plan["id"] and moved["revision"] == old_revision + 1
    )
    history = (await agent.client.get(f"{path}/plans/{plan['id']}")).json()
    assert history["decision_status"] == "accepted"
    assert history["plan_hash"] == plan["plan_hash"] and history["plan_data"] == plan["plan_data"]
    replayed = await _accept(agent, tid, original, expected_status=200)
    assert replayed["turn_id"] == accepted["turn_id"]
    await _accept(agent, tid, {**original, "content": "改写后的请求"}, expected_status=409)
    resumed = await control("resume", moved["revision"])
    stopped = await control("cancel", resumed["result_revision"])
    assert stopped["status"] == "cancelled"
    assert await control("cancel", resumed["result_revision"]) == stopped
    with Session(agent.database.engine) as db:
        assert db.scalar(select(NodeRun.id).where(NodeRun.project_id == agent.project_id)) is None
    assert len(calls) == 1
