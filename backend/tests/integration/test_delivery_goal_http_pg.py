"""An explicit goal Turn proposes, owner applies, and only real receipts can verify it."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from app.access.models import Project
from app.assets.models import Episode
from app.director.event_consumer import DirectorEventConsumer
from app.director.inbox import DIRECTOR_CONSUMER_ID
from app.director.inbox_models import DirectorInbox
from app.director.master_run_models import DirectorMasterRunControlReceipt
from app.director.proposal_models import DirectorProposal
from app.director.wakeup import process_director_wakeup
from app.events.models import EventLog
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_director_agent_http_pg import _accept, _execute
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def consume_delivery_notice(agent, event_id):
    consumer = DirectorEventConsumer(agent.factory, AsyncMock(), consumer_name="delivery-test")
    inbox_id = await consumer.receive(message_id="1-1", event_id=event_id)
    return await process_director_wakeup(agent.factory, inbox_id=inbox_id)


async def process_delivery_notices(agent):
    with Session(agent.database.engine) as db:
        events = list(db.scalars(select(EventLog.event_id).where(
            EventLog.project_id == agent.project_id,
            EventLog.event_type.in_((
                "master_run_plan_applied", "master_run_changed", "proposal_decided",
                "project_changed", "delivery_facts_changed",
            )),
            ~select(DirectorInbox.id).where(
                DirectorInbox.event_id == EventLog.event_id,
                DirectorInbox.consumer_id == DIRECTOR_CONSUMER_ID,
            ).exists(),
        ).order_by(EventLog.occurred_at, EventLog.id)))
    for event_id in events:
        assert await consume_delivery_notice(agent, event_id), event_id
    return events


async def replace_delivery_plan(agent, path, paused, plan):
    proposal_path = f"/api/v1/projects/{agent.project_id}/director/proposals"
    assert "replan" in paused["available_actions"]
    request = {
        "expected_revision": paused["revision"],
        "current_plan_id": plan["id"],
        "goal": "核对修订后的交付",
        "change_reason": "作品安排已变为三集",
        "scope": "keep",
    }

    async def propose(body):
        return await agent.client.post(path + "/plans", headers=agent.headers, json=body)

    stale = await propose({**request, "expected_revision": paused["revision"] - 1})
    assert stale.status_code == 409, stale.text
    preserved = await propose(request)
    assert preserved.status_code == 201, preserved.text
    preserved_plan = preserved.json()
    assert preserved_plan["delivery_check"] == plan["delivery_check"]
    assert (await propose(request)).json() == preserved_plan
    assert (await agent.client.get(path)).json() == paused
    with Session(agent.database.engine) as db:
        proposals = list(db.scalars(select(DirectorProposal).where(
            DirectorProposal.project_id == agent.project_id,
        )))
        assert {str(proposal.id) for proposal in proposals} == {
            plan["proposal_id"], preserved_plan["proposal_id"],
        }
        project = db.get(Project, agent.project_id)
        project.planned_episode_count = 3
        project.version += 1
        db.commit()

    async def accept(candidate):
        return await agent.client.post(
            f"{proposal_path}/{candidate['proposal_id']}/apply",
            headers=agent.headers,
            json={"decisions": [{"item_id": candidate["decision_ref"], "decision": "accepted"}]},
        )

    stale_result = await accept(preserved_plan)
    assert stale_result.status_code == 200, stale_result.text
    assert stale_result.json()["failed"] and not stale_result.json()["accepted"], stale_result.text
    assert (await agent.client.get(path)).json() == paused
    refreshed = await propose({**request, "scope": "current_delivery"})
    assert refreshed.status_code == 201, refreshed.text
    replacement = refreshed.json()
    assert replacement["decision_status"] == "pending"
    assert replacement["plan_data"]["supersedes_plan_id"] == plan["id"]
    assert replacement["delivery_check"]["planned_episode_count"] == 3
    assert replacement["delivery_check"]["output_slot"]["field"] == "episode_exports"
    assert (await agent.client.get(path)).json() == paused
    applied = await accept(replacement)
    assert applied.json()["accepted"] == [replacement["decision_ref"]], applied.text
    after = (await agent.client.get(path)).json()
    assert after["status"] == "paused" and after["desired_state"] == "pause"
    assert after["current_plan_id"] == replacement["id"] and after["goal"] == request["goal"]
    assert after["revision"] == paused["revision"] + 1
    assert after["control_epoch"] == paused["control_epoch"] + 1
    assert (await agent.client.get(path + "/plans/" + plan["id"])).json() == {
        **plan, "decision_status": "accepted",
    }
    return after["revision"]


@pytest.mark.parametrize("mode", ["existing", "future", "story_apply"])
async def test_delivery_goal_via_project_conversation(http_agent, monkeypatch, mode):
    future = mode != "existing"
    agent = http_agent
    with Session(agent.database.engine) as db:
        project = db.get(Project, agent.project_id)
        project.work_type, project.planned_episode_count = "serial_comic", 2
        if not future:
            db.add(Episode(project_id=project.id, episode_number=2))
        db.commit()
    calls = []

    async def plan_model(request):
        body = json.loads(request.content)
        assert "project_delivery_plan_propose" in {t["function"]["name"] for t in body["tools"]}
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
                                    "id": "plan",
                                    "type": "function",
                                    "function": {
                                        "name": "project_delivery_plan_propose",
                                        "arguments": json.dumps(
                                            {"scope_source": "story_apply"}
                                            if mode == "story_apply"
                                            else {}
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
        json={
            "scope_type": "project",
            "scope_entity_id": str(agent.project_id),
        },
    )
    tid = thread.json()["id"]
    original_request = {
        "intent": "create_goal", "content": "核对两集成片交付", "request_key": "delivery",
    }
    accepted = await _accept(agent, tid, original_request)
    result = await _execute(agent, accepted["turn_id"])
    assert result["status"] == "completed", result
    root = f"/api/v1/projects/{agent.project_id}/director/master-runs"
    listed = await agent.client.get(root)
    assert listed.status_code == 200, listed.text
    goal = listed.json()["items"][0]
    assert goal["status"] == "planning" and goal["current_plan_id"] is None
    path = root + "/" + goal["id"]
    plans = (await agent.client.get(path + "/plans")).json()
    assert len(plans) == 1
    plan = plans[0]
    assert plan["proposal_id"] and plan["decision_ref"]
    assert plan["decision_status"] == "pending"
    check = plan["delivery_check"]
    if future:
        assert check["planned_episode_count"] == 2 and check["output_slot"]["field"] == (
            "episode_ids" if mode == "story_apply" else "episode_exports"
        )
    else:
        assert len(check["targets"]) == 2 and check["output_slot"] is None
    apply = await agent.client.post(
        f"/api/v1/projects/{agent.project_id}/director/proposals/{plan['proposal_id']}/apply",
        headers=agent.headers,
        json={"decisions": [{"item_id": plan["decision_ref"], "decision": "accepted"}]},
    )
    assert apply.json()["accepted"] == [plan["decision_ref"]], apply.text
    current = (await agent.client.get(path)).json()
    assert current["current_plan_id"] == plan["id"] and "verify" not in current["available_actions"]
    assert current["last_verification"] is None
    assert (await agent.client.get(path)).json() == current
    retired = await agent.client.post(
        path + "/verify", headers=agent.headers, json={"expected_revision": current["revision"]},
    )
    assert retired.status_code == 404
    events = await process_delivery_notices(agent)
    assert events and not await consume_delivery_notice(agent, events[-1])
    observed = (await agent.client.get(path)).json()
    verification = observed["last_verification"]
    assert observed["status"] == "waiting" and observed["revision"] == current["revision"] + 1
    assert verification["source"] == "system" and not verification["satisfied"]
    evidence = verification["checks"][-1]["evidence_refs"]
    ranges = verification["checks"][-1]["missing_episode_ranges"]
    assert ranges == ([[1, 2]] if mode == "story_apply" else [[2, 2]] if future else [])
    assert len(evidence) == (0 if mode == "story_apply" else 1 if future else 2) and all(
        p["blockers"] == ["DELIVERY_SESSION_MISSING"] for p in evidence
    )
    with Session(agent.database.engine) as db:
        assert db.scalar(select(DirectorMasterRunControlReceipt).where(
            DirectorMasterRunControlReceipt.project_id == agent.project_id,
        )) is None
    assert len(calls) == 1
    assert "replan" not in observed["available_actions"]
    while_running = await agent.client.post(
        path + "/plans", headers=agent.headers,
        json={
            "expected_revision": observed["revision"], "current_plan_id": plan["id"],
            "goal": "错误时机", "scope": "keep",
        },
    )
    assert while_running.status_code == 409, while_running.text
    revision = observed["revision"]
    for operation, status in (("pause", "paused"), ("resume", "waiting"), ("cancel", "cancelled")):
        command = {"expected_revision": revision, "reason": "Synthetic control"}
        result = await agent.client.post(
            path + "/" + operation, headers=agent.headers, json=command
        )
        assert result.status_code == 200, result.text
        receipt = result.json()
        assert receipt["status"] == status and receipt["reason"] == command["reason"]
        await process_delivery_notices(agent)
        after = (await agent.client.get(path)).json()
        revision = after["revision"]
        if operation == "resume":
            assert revision == receipt["result_revision"] + 1
            assert after["last_verification"]["control_epoch"] == receipt["control_epoch"]
        else:
            assert revision == receipt["result_revision"]
            assert after["last_verification"] is None
        if operation == "pause" and mode == "existing":
            revision = await replace_delivery_plan(agent, path, after, plan)
            replayed = await _accept(agent, tid, original_request, expected_status=200)
            assert replayed["turn_id"] == accepted["turn_id"]
            await _accept(
                agent, tid, {**original_request, "content": "核对修订后的交付"},
                expected_status=409,
            )
    archived = await agent.client.patch(
        path,
        headers=agent.headers,
        json={"expected_revision": revision, "archived": True},
    )
    assert archived.status_code == 200 and archived.json()["archived_at"]
    assert (await agent.client.get(root)).json()["items"] == []
    history = (await agent.client.get(root, params={"include_archived": True})).json()["items"]
    assert len(history) == 1 and history[0]["id"] == goal["id"]
    assert len(calls) == 1
