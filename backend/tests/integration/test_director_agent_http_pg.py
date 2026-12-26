"""Authenticated HTTP acceptance -> Director worker -> explicit Proposal Apply on PG.

Only the external text HTTP transport is synthetic.
Authentication, workspace selection, application-role RLS, durable acceptance,
the Outbox fact, the worker adoption (epoch/lease fencing), resolver, adapter,
Agent service, proposal creation and Apply remain the product implementations.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.assets.models import Shot
from app.config import clear_settings_cache, get_settings
from app.director.agent_sources import (
    freeze_media_context_sources,
    read_source_basis,
    require_source_basis,
)
from app.director.agent_tools import ToolExecutor
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.invocation_models import DirectorInvocation
from app.director.master_runs import MasterRunService
from app.director.proposal_bridge import ProposalBridge
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.director.runtime.control import DirectorRuntimeControlService
from app.director.runtime.models import DirectorRuntimeControl
from app.director.runtime.versions import AGENT_LOOP
from app.director.turn_models import DirectorTurn
from app.events.models import OutboxEvent
from app.execution.models import NodeRun, ProviderOperation
from app.providers.litellm_gateway.management import GatewayReference
from app.providers.litellm_gateway.management_service import GatewayModelService
from app.providers.models import ProviderConnection
from app.shared.errors import AppError
from pg_support import pytestmark as pytestmark
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from tests.fixtures.director_http_pg import (
    SUGGESTED_PROMPT,
    HttpAgent,
    _accept,
    _agent_scope,
    _execute,
    _open_thread,
    _public_vision_fixture,
    _settle,
)
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.gateway_model_management import model


async def test_same_response_memory_persists_message_roots_under_pg_rls(http_agent, monkeypatch):
    agent = http_agent
    preference = "偏好安静的叙事节奏"

    async def memory_response(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        if len(agent.chat.requests) == 1:
            content = json.dumps({
                "protocol": "dramaforge_reply_v1", "answer": "记下这个讨论偏好。",
                "memory_update": {"version": 1, "items": [{
                    "kind": "preference", "evidence": [{
                        "source": "current_user", "quote": preference,
                    }],
                }]},
            }, ensure_ascii=False)
        else:
            contexts = [json.loads(message["content"]) for message in body["messages"]
                        if message["role"] == "system" and message["content"].startswith("{")]
            memory = next(
                row["conversation_memory"] for row in contexts if "conversation_memory" in row
            )
            assert memory["items"][0]["quotes"] == [preference]
            content = "仍会参考你的讨论偏好。"
        return httpx.Response(200, json={
            "model": body["model"], "choices": [{
                "finish_reason": "stop", "message": {"role": "assistant", "content": content},
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    monkeypatch.setattr(agent.chat, "handle", memory_response)
    thread_id = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread_id, {"content": preference, "request_key": "pg-memory"})
    completed = await _settle(agent, thread_id, accepted)
    assert completed["turn"]["status"] == "completed", (completed, agent.chat.fixture_errors)
    assert len(agent.chat.requests) == 1
    second = await _accept(
        agent, thread_id, {"content": "继续讨论", "request_key": "pg-memory-read"},
    )
    assert (await _settle(agent, thread_id, second))["turn"]["status"] == "completed"
    assert len(agent.chat.requests) == 2
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        messages = list(await session.scalars(select(DirectorMessage).where(
            DirectorMessage.project_id == agent.project_id,
            DirectorMessage.metadata_json["conversation_memory"].as_string().is_not(None),
        )))
        assert len(messages) == 1
        record = messages[0].metadata_json["conversation_memory"]
        entry = record["entries"][0]
        root = await session.get(DirectorMessage, UUID(entry["roots"][0]["message_id"]))
        invocation = await session.get(DirectorInvocation, UUID(entry["producer_invocation_id"]))
        assert root.role == "user" and root.content == preference
        assert root.turn_id == UUID(accepted["turn_id"]) == invocation.turn_id
        assert invocation.status == "completed"
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
    visible = await agent.client.get(f"{agent.threads_path}/{thread_id}")
    assert visible.status_code == 200
    assert "记下这个讨论偏好。" in visible.text
    assert "producer_invocation_id" not in visible.text


@pytest.mark.parametrize("change", ["promote", "withdraw"])
@pytest.mark.parametrize("during", ["model", "tool"])
async def test_http_rule_changes_fence_inflight_project_turn_on_pg(
    http_agent: HttpAgent, monkeypatch: pytest.MonkeyPatch, change: str, during: str,
) -> None:
    agent = http_agent
    quote = "本镜禁用旧城钟声"
    shot_thread = await _open_thread(agent)
    project_thread = await _open_thread(agent, project_scope=True)

    def reply(body, message, finish_reason="stop"):
        return httpx.Response(200, json={
            "model": body["model"],
            "choices": [{"finish_reason": finish_reason, "message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    async def remember_rule(request):
        body = json.loads(request.content)
        return reply(body, {"role": "assistant", "content": json.dumps({
            "protocol": "dramaforge_reply_v1", "answer": "收到这个镜头的要求。",
            "memory_update": {"version": 1, "items": [{
                "kind": "constraint",
                "evidence": [{"source": "current_user", "quote": quote}],
            }]},
        }, ensure_ascii=False)})

    monkeypatch.setattr(agent.chat, "handle", remember_rule)
    remembered = await _accept(agent, shot_thread, {"content": quote, "request_key": "rule-root"})
    assert (await _settle(agent, shot_thread, remembered))["turn"]["status"] == "completed"
    note_read = await agent.client.get(f"{agent.threads_path}/{shot_thread}")
    assert note_read.status_code == 200, note_read.text
    [note] = note_read.json()["memory"]["items"]
    assert note["promotion_eligible"] and not note["promoted"]
    path = f"{agent.threads_path}/{shot_thread}/memory/{note['id']}/promote"
    if change == "withdraw":
        initial = await agent.client.post(path, headers=agent.headers)
        assert initial.status_code == 200 and initial.json()["items"][0]["promoted"]

    request_key = "project-rule-inflight"
    acceptance = await _accept(agent, project_thread, {
        "content": "查看指定镜头，讨论当前作品。", "request_key": request_key,
    })
    turn_id = UUID(acceptance["turn_id"])
    reached = asyncio.Event()
    release = asyncio.Event()
    bodies = []

    async def read_shot_after_barrier(request):
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) > 1:
            return reply(body, {"role": "assistant", "content": "过期答案不应写回。"})
        if during == "model":
            reached.set()
            await release.wait()
        return reply(body, {"role": "assistant", "content": None, "tool_calls": [{
            "id": "read-before-rule-change", "type": "function",
            "function": {
                "name": "shot_get", "arguments": json.dumps({"shot_id": str(agent.shot_id)}),
            },
        }]}, "tool_calls")

    if during == "tool":
        execute_tool = ProposalBridge.tool_step

        async def read_tool_after_barrier(self, context, lease, call, step):
            value = await execute_tool(self, context, lease, call, step)
            assert value["ok"]
            reached.set()
            await release.wait()
            return value

        monkeypatch.setattr(ProposalBridge, "tool_step", read_tool_after_barrier)

    monkeypatch.setattr(agent.chat, "handle", read_shot_after_barrier)
    running = asyncio.create_task(_execute(agent, str(turn_id)))
    try:
        async with asyncio.timeout(25):
            await reached.wait()
            contexts = [
                json.loads(message["content"]) for message in bodies[0]["messages"]
                if message["role"] == "system" and message["content"].startswith("{")
            ]
            memory = next(row["conversation_memory"] for row in contexts
                          if "conversation_memory" in row)
            assert [item["quotes"][0] for item in memory["items"]] == (
                [quote] if change == "withdraw" else []
            )
            method = "DELETE" if change == "withdraw" else "POST"
            denied = await agent.client.request(method, path)
            assert denied.status_code == 403, denied.text
            outside = await agent.client.request(method, path, headers={
                **agent.headers, "X-Workspace-Id": str(agent.other_workspace_id),
            })
            assert outside.status_code == 404, outside.text
            changed = await agent.client.request(method, path, headers=agent.headers)
            assert changed.status_code == 200, changed.text
            assert changed.json()["items"][0]["promoted"] is (change == "promote")
            release.set()
            result = await running
        assert result["status"] == "stale" and result["stop_reason"] == "context_stale", result
        assert len(bodies) == 1
        recovered = await agent.client.get(
            f"{agent.threads_path}/{project_thread}/requests", params={"request_key": request_key},
        )
        assert recovered.status_code == 200, recovered.text
        saved = recovered.json()["turn"]
        assert saved["status"] == "stale" and saved["assistant_message_id"] is None
        assert saved["proposal_ids"] == []
        async with agent.factory() as session:
            await _agent_scope(agent, session)
            invocations = list(await session.scalars(select(DirectorInvocation).where(
                DirectorInvocation.project_id == agent.project_id,
                DirectorInvocation.turn_id == turn_id,
            )))
            assert len(invocations) == 1 and invocations[0].status == "completed"
            assert await session.scalar(select(func.count(DirectorToolCall.id)).where(
                DirectorToolCall.turn_id == turn_id,
            )) == (1 if during == "tool" else 0)
            assert await session.scalar(select(func.count(NodeRun.id)).where(
                NodeRun.project_id == agent.project_id,
            )) == 0
            assert await session.scalar(select(func.count(DirectorProposal.id)).where(
                DirectorProposal.project_id == agent.project_id,
            )) == 0
            assert await session.scalar(
                select(func.count(ProviderOperation.id))
                .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
                .where(NodeRun.project_id == agent.project_id)
            ) == 0
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_authenticated_agent_proposal_and_explicit_apply_are_one_current_chain(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    thread_id = await _open_thread(agent)
    path = f"{agent.threads_path}/{thread_id}/messages"
    body = {
        "content": "Read the selected shot and propose a faithful image prompt.",
        "request_key": "http-propose-once",
    }
    response = await agent.client.post(path, json=body, headers=agent.headers)
    assert response.status_code == 202, response.text
    acceptance = response.json()
    assert acceptance["status"] == "queued"
    assert acceptance["request_key"] == body["request_key"]
    assert acceptance["accepted_revision"] == 1
    assert acceptance["user_message_id"]
    assert agent.chat.requests == []
    assert acceptance["read_url"].endswith("request_key=http-propose-once")
    with Session(agent.database.engine) as session:
        queued = session.get(DirectorTurn, UUID(acceptance["turn_id"]))
        assert queued is not None and queued.status == "queued"
        assert queued.agent_lease_token is None and queued.agent_control_epoch == 0
        bound = session.get(DirectorRuntimeControl, queued.runtime_execution_id)
        assert bound is not None and bound.state_schema_version == AGENT_LOOP
        assert bound.lease_epoch == 0 and bound.checkpoint_ref is None
        message = session.get(DirectorMessage, UUID(acceptance["user_message_id"]))
        assert message is not None and message.turn_id == queued.id
        outbox = list(
            session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.project_id == agent.project_id,
                    OutboxEvent.topic == "director.turn.accepted",
                )
            )
        )
        assert len(outbox) == 1
        assert outbox[0].payload["turn_id"] == acceptance["turn_id"]

    state = await _settle(agent, thread_id, acceptance)
    assert state["acceptance"] == acceptance
    result = state["turn"]
    assert result["status"] == "completed" and len(result["proposal_ids"]) == 1
    assert len(agent.chat.requests) == 2
    proposal_id = result["proposal_ids"][0]
    with Session(agent.database.engine) as session:
        shot = session.get(Shot, agent.shot_id)
        assert shot is not None and shot.image_prompt == "Original image 1" and shot.version == 1
        proposal = session.get(DirectorProposal, UUID(proposal_id))
        assert proposal is not None and proposal.status == "pending"
        items = list(
            session.scalars(
                select(DirectorProposalItem).where(
                    DirectorProposalItem.proposal_id == proposal.id,
                )
            )
        )
        assert len(items) == 1 and items[0].command == "shot.update_image_prompt"
        item_id = str(items[0].id)
        invocation_models = list(
            session.scalars(
                select(DirectorInvocation.model_resolution).where(
                    DirectorInvocation.turn_id == UUID(result["turn_id"]),
                )
            )
        )
        assert len(invocation_models) == 2
        assert invocation_models[0] == invocation_models[1]
        assert invocation_models[0]["text_capabilities"]["tool_calling"] is True
        claimed = session.get(DirectorTurn, UUID(result["turn_id"]))
        assert claimed is not None
        assert "passes" not in claimed.response_summary["context"]
        assert claimed.agent_control_epoch == 0 and claimed.agent_lease_token is None
        control = session.get(DirectorRuntimeControl, claimed.runtime_execution_id)
        assert control is not None and control.lease_epoch == 1 and control.lease_owner is None
        assert control.status == "completed" and control.checkpoint_ref is None
        assert control.revision == claimed.runtime_revision
    turns_path = f"/api/v1/projects/{agent.project_id}/director/turns"
    listing = await agent.client.get(turns_path)
    assert listing.status_code == 200, listing.text
    [listed] = [row for row in listing.json() if row["id"] == result["turn_id"]]
    assert listed["model_pass_count"] == 2
    assert listed["proposal_ids"] == result["proposal_ids"]
    assert "response_summary" not in listed and "intent_snapshot" not in listed
    detail = await agent.client.get(f"{turns_path}/{result['turn_id']}")
    assert detail.status_code == 200, detail.text
    passes = detail.json()["response_summary"]["context"]["passes"]
    assert [row["step"] for row in passes] == [1, 2]
    replay = await agent.client.post(path, json=body, headers=agent.headers)
    assert replay.status_code == 200 and replay.json() == acceptance
    assert len(agent.chat.requests) == 2
    proposal_path = f"/api/v1/projects/{agent.project_id}/director/proposals/{proposal_id}"
    read = await agent.client.get(proposal_path)
    assert read.status_code == 200, read.text
    assert read.json()["scope_type"] == "shot"
    assert read.json()["scope_entity_id"] == str(agent.shot_id)
    assert read.json()["items"][0]["id"] == item_id
    decisions = {"decisions": [{"item_id": item_id, "decision": "accepted"}]}
    denied = await agent.client.post(f"{proposal_path}/apply", json=decisions)
    assert denied.status_code == 403
    wrong_scope = await agent.client.post(
        f"{proposal_path}/apply",
        json=decisions,
        headers={
            **agent.headers,
            "X-Workspace-Id": str(agent.other_workspace_id),
        },
    )
    assert wrong_scope.status_code in {403, 404}, wrong_scope.text
    applied = await agent.client.post(
        f"{proposal_path}/apply",
        json=decisions,
        headers=agent.headers,
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["accepted"] == [item_id] and applied.json()["failed"] == []
    repeated = await agent.client.post(
        f"{proposal_path}/apply",
        json=decisions,
        headers=agent.headers,
    )
    assert repeated.status_code == 200 and repeated.json()["accepted"] == [item_id]
    reviewed = await agent.client.get(proposal_path)
    assert reviewed.status_code == 200 and reviewed.json()["status"] == "applied"
    assert reviewed.json()["items"][0]["status"] == "accepted"
    after_apply_replay = await agent.client.post(path, json=body, headers=agent.headers)
    assert after_apply_replay.status_code == 200
    assert after_apply_replay.json() == acceptance
    with Session(agent.database.engine) as session:
        shot = session.get(Shot, agent.shot_id)
        other = session.get(Shot, agent.other_shot_id)
        assert shot is not None and shot.image_prompt == SUGGESTED_PROMPT and shot.version == 2
        assert shot.video_prompt == "Original video"
        assert shot.visual_description == "Original visual 1"
        assert other is not None and other.version == 1 and other.image_prompt == "Original image 2"
        assert shot.formal_keyframe_artifact_id is None and shot.formal_video_artifact_id is None
        assert (
            session.scalar(
                select(func.count(NodeRun.id)).where(
                    NodeRun.project_id == agent.project_id,
                )
            )
            == 0
        )
        # This module owns its database; a global count also detects orphan operations.
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0
        assert (
            session.scalar(
                select(func.count(DirectorToolCall.id)).where(
                    DirectorToolCall.project_id == agent.project_id,
                )
            )
            == 2
        )
    assert len(agent.chat.requests) == 2


@pytest.mark.asyncio
async def test_explicit_agent_rejection_is_idempotent_and_never_changes_shots(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    with Session(agent.database.engine) as session:
        original_shots = {
            shot.id: {column.key: getattr(shot, column.key) for column in Shot.__table__.columns}
            for shot in session.scalars(select(Shot).where(Shot.project_id == agent.project_id))
        }
    thread_id = await _open_thread(agent)
    message_path = f"{agent.threads_path}/{thread_id}/messages"
    body = {"content": "Suggest a careful image prompt.", "request_key": "reject-proposal"}
    acceptance = await _accept(agent, thread_id, body)
    state = await _settle(agent, thread_id, acceptance)
    assert state["turn"]["status"] == "completed"
    proposal_id = state["turn"]["proposal_ids"][0]
    path = f"/api/v1/projects/{agent.project_id}/director/proposals/{proposal_id}"
    review = await agent.client.get(path)
    assert review.status_code == 200 and review.json()["status"] == "pending"
    item_id = review.json()["items"][0]["id"]
    decision = {"decisions": [{"item_id": item_id, "decision": "rejected"}]}
    for _attempt in range(2):
        rejected = await agent.client.post(f"{path}/apply", json=decision, headers=agent.headers)
        assert rejected.status_code == 200, rejected.text
        assert rejected.json() == {"accepted": [], "rejected": [item_id], "failed": []}
    reviewed = await agent.client.get(path)
    assert reviewed.status_code == 200 and reviewed.json()["status"] == "decided"
    assert reviewed.json()["items"][0]["status"] == "rejected"
    replay = await agent.client.post(message_path, json=body, headers=agent.headers)
    assert replay.status_code == 200 and replay.json() == acceptance
    with Session(agent.database.engine) as session:
        after_shots = {
            shot.id: {column.key: getattr(shot, column.key) for column in Shot.__table__.columns}
            for shot in session.scalars(select(Shot).where(Shot.project_id == agent.project_id))
        }
        assert after_shots == original_shots
        assert (
            session.scalar(
                select(func.count(DirectorProposal.id)).where(
                    DirectorProposal.project_id == agent.project_id,
                )
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count(NodeRun.id)).where(
                    NodeRun.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0
    assert len(agent.chat.requests) == 2


@pytest.mark.asyncio
async def test_real_resolver_stops_before_second_http_after_connection_is_disabled(
    http_agent: HttpAgent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = http_agent
    original_execute = ToolExecutor.execute
    first_invocation: dict[str, object] = {}

    async def disable_after_actual_read(self, **kwargs):
        result = await original_execute(self, **kwargs)
        if kwargs["context"].project_id == agent.project_id and kwargs["name"] == "shot_get":
            assert result.ok and not first_invocation
            assert len(agent.chat.requests) == 1
            with Session(agent.database.engine) as session:
                invocation = session.scalar(
                    select(DirectorInvocation).where(
                        DirectorInvocation.project_id == agent.project_id,
                    )
                )
                assert invocation is not None and invocation.status == "completed"
                first_invocation.update(
                    {
                        "id": invocation.id,
                        "input_hash": invocation.input_hash,
                        "model_resolution": invocation.model_resolution,
                    }
                )
                connection = session.scalar(
                    select(ProviderConnection).where(
                        ProviderConnection.workspace_id == agent.workspace_id,
                    )
                )
                assert connection is not None and connection.enabled
                connection.enabled = False
                session.commit()
        return result

    # Execute the real read and change real configuration at its completion boundary.
    # The resolver, registry, adapter and model validation remain unmodified.
    monkeypatch.setattr(ToolExecutor, "execute", disable_after_actual_read)
    thread_id = await _open_thread(agent)
    body = {"content": "Read the shot before suggesting changes.", "request_key": "binding-changed"}
    acceptance = await _accept(agent, thread_id, body)
    state = await _settle(agent, thread_id, acceptance)
    result = state["turn"]
    assert result["status"] == "stale" and result["stop_reason"] == "context_stale"
    assert result["model_calls"] == 1 and result["tool_calls"] == 1
    assert result["proposal_ids"] == [] and result["assistant_message_id"] is None
    replay = await agent.client.post(
        f"{agent.threads_path}/{thread_id}/messages", json=body, headers=agent.headers
    )
    assert replay.status_code == 200 and replay.json() == acceptance
    assert len(agent.chat.requests) == 1
    with Session(agent.database.engine) as session:
        invocations = list(
            session.scalars(
                select(DirectorInvocation).where(
                    DirectorInvocation.project_id == agent.project_id,
                )
            )
        )
        assert len(invocations) == 1 and first_invocation
        invocation = invocations[0]
        assert invocation.id == first_invocation["id"] and invocation.status == "completed"
        assert invocation.input_hash == first_invocation["input_hash"]
        assert invocation.model_resolution == first_invocation["model_resolution"]
        shot = session.get(Shot, agent.shot_id)
        assert shot is not None and shot.version == 1 and shot.image_prompt == "Original image 1"
        assert (
            session.scalar(
                select(func.count(DirectorProposal.id)).where(
                    DirectorProposal.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count(NodeRun.id)).where(
                    NodeRun.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.asyncio
async def test_real_http_unknown_submission_replays_acceptance_without_new_admission(
    http_agent: HttpAgent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = http_agent
    agent.chat.timeout_after_submission = True
    thread_id = await _open_thread(agent)
    path = f"{agent.threads_path}/{thread_id}/messages"
    body = {"content": "Inspect the selected shot.", "request_key": "http-unknown-submission"}
    acceptance = await _accept(agent, thread_id, body)
    state = await _settle(agent, thread_id, acceptance)
    receipt = state["turn"]
    assert receipt["status"] == "failed" and receipt["stop_reason"] == "unknown_submission"
    assert receipt["model_calls"] == 1 and receipt["tool_calls"] == 0
    assert receipt["assistant_message_id"] is None and receipt["proposal_ids"] == []
    assert len(agent.chat.requests) == 1
    with Session(agent.database.engine) as session:
        invocation = session.scalar(
            select(DirectorInvocation).where(
                DirectorInvocation.project_id == agent.project_id,
            )
        )
        assert invocation is not None and invocation.status == "unknown_submission"
        assert invocation.submission_started_at is not None
        assert invocation.validated_output is None and invocation.output_hash is None
        frozen_identity = {
            "id": invocation.id,
            "input_hash": invocation.input_hash,
            "model_resolution": json.loads(json.dumps(invocation.model_resolution)),
        }
        turn = session.get(DirectorTurn, UUID(receipt["turn_id"]))
        assert turn is not None and turn.transport_status == "unknown_submission"
        assert turn.model_resolution == frozen_identity["model_resolution"]

    # Only new-turn checkpoint eligibility changes. Auth, workspace, binding and keys stay intact.
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    clear_settings_cache()
    assert get_settings().database_url.startswith("sqlite")
    lookup = f"{agent.threads_path}/{thread_id}/requests"
    missing = await agent.client.get(lookup, params={"request_key": "not/accepted ? 中文"})
    assert missing.status_code == 404
    assert missing.json()["details"]["code"] == "AGENT_REQUEST_NOT_FOUND"
    observed = await agent.client.get(lookup, params={"request_key": body["request_key"]})
    assert observed.status_code == 200
    assert observed.json()["acceptance"] == acceptance
    assert observed.json()["turn"] == receipt
    assert len(agent.chat.requests) == 1
    replay = await agent.client.post(path, json=body, headers=agent.headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == acceptance
    assert len(agent.chat.requests) == 1
    with Session(agent.database.engine) as session:
        invocations = list(
            session.scalars(
                select(DirectorInvocation).where(
                    DirectorInvocation.project_id == agent.project_id,
                )
            )
        )
        assert len(invocations) == 1
        invocation = invocations[0]
        assert invocation.id == frozen_identity["id"]
        assert invocation.input_hash == frozen_identity["input_hash"]
        assert invocation.model_resolution == frozen_identity["model_resolution"]
        assert invocation.status == "unknown_submission"
        assert (
            session.scalar(
                select(func.count(DirectorMessage.id)).where(
                    DirectorMessage.project_id == agent.project_id,
                    DirectorMessage.role == "assistant",
                )
            )
            == 0
        )
        for model_type in (DirectorProposal, DirectorToolCall, NodeRun):
            assert (
                session.scalar(
                    select(func.count(model_type.id)).where(
                        model_type.project_id == agent.project_id,
                    )
                )
                == 0
            )
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0


@pytest.mark.asyncio
async def test_explicit_apply_rejects_stale_agent_prompt_without_overwriting_user_edit(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    thread_id = await _open_thread(agent)
    acceptance = await _accept(
        agent,
        thread_id,
        {
            "content": "Suggest a faithful prompt for this shot.",
            "request_key": "stale-proposal",
        },
    )
    state = await _settle(agent, thread_id, acceptance)
    assert state["turn"]["status"] == "completed"
    proposal_id = state["turn"]["proposal_ids"][0]
    path = f"/api/v1/projects/{agent.project_id}/director/proposals/{proposal_id}"
    review = await agent.client.get(path)
    assert review.status_code == 200, review.text
    item_id = review.json()["items"][0]["id"]
    with Session(agent.database.engine) as session:
        shot = session.get(Shot, agent.shot_id)
        assert shot is not None
        shot.image_prompt = "User revised this prompt after reading the suggestion."
        shot.version += 1
        session.commit()
    rejected = await agent.client.post(
        f"{path}/apply",
        json={
            "decisions": [{"item_id": item_id, "decision": "accepted"}],
        },
        headers=agent.headers,
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["accepted"] == [] and len(rejected.json()["failed"]) == 1
    with Session(agent.database.engine) as session:
        shot = session.get(Shot, agent.shot_id)
        item = session.get(DirectorProposalItem, UUID(item_id))
        assert shot is not None and shot.version == 2
        assert shot.image_prompt == "User revised this prompt after reading the suggestion."
        assert item is not None and item.status == "stale"
        assert (
            session.scalar(
                select(func.count(NodeRun.id)).where(
                    NodeRun.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert session.scalar(select(func.count(ProviderOperation.id))) == 0
    assert len(agent.chat.requests) == 2


@pytest.mark.asyncio
async def test_disconnected_acceptance_survives_restart_recovery_and_is_executed_once(
    http_agent: HttpAgent,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP disconnect, worker downtime and a stale lease never lose accepted work."""
    agent = http_agent
    thread_id = await _open_thread(agent)
    body = {"content": "Read the shot after reconnecting.", "request_key": "disconnect-once"}
    acceptance = await _accept(agent, thread_id, body)
    # The client is gone: nothing was executed and no model request was submitted.
    assert agent.chat.requests == []

    # A worker that died while holding the lease is recovered as a terminal Turn.
    with Session(agent.database.engine) as session:
        turn = session.get(DirectorTurn, UUID(acceptance["turn_id"]))
        assert turn is not None
        turn.status = "thinking"
        turn.transport_status = "created"
        control = session.get(DirectorRuntimeControl, turn.runtime_execution_id)
        assert control is not None and control.state_schema_version == AGENT_LOOP
        control.lease_owner, control.lease_epoch = "crashed-worker", 1
        control.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    from app.workers import jobs

    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    from app.director import stream_emitter

    notifications = []

    async def capture_notice(scope, _settings):
        with Session(agent.database.engine) as session:
            committed = session.get(DirectorTurn, scope.turn_id)
            assert committed is not None and committed.status == "failed"
        notifications.append(scope)

    monkeypatch.setattr(stream_emitter, "notify_turn_changed", capture_notice)
    recovered = await jobs.recover_interrupted_director_turns({})
    assert notifications == [stream_emitter.TurnStreamScope(
        agent.workspace_id, agent.project_id, agent.actor_id, UUID(acceptance["turn_id"]),
    )]
    assert recovered["recovered"] == 1
    with Session(agent.database.engine) as session:
        failed = session.get(DirectorTurn, UUID(acceptance["turn_id"]))
        assert failed is not None and failed.status == "failed"
        assert failed.agent_lease_token is None
    # The fenced Turn is never adopted again and the model is never called.
    assert (await _execute(agent, str(acceptance["turn_id"])))["status"] == "failed"
    assert agent.chat.requests == []

    # A fresh accepted request is still discoverable and executed exactly once.
    second = await _accept(
        agent, thread_id, {"content": "Read it now.", "request_key": "disconnect-second"}
    )
    from app.access.work_scopes import list_pending_agent_turn_scopes

    async with agent.factory() as session:
        pending = await list_pending_agent_turn_scopes(session, limit=10)
    assert [turn_id for turn_id, _scope in pending] == [UUID(second["turn_id"])]
    state = await _settle(agent, thread_id, second)
    assert state["turn"]["status"] == "completed"
    assert len(agent.chat.requests) == 2
    with Session(agent.database.engine) as session:
        assert (
            session.scalar(
                select(func.count(DirectorInvocation.id)).where(
                    DirectorInvocation.turn_id == UUID(second["turn_id"]),
                )
            )
            == 2
        )


async def test_v2_worker_renews_an_open_invocation_and_fails_closed_after_heartbeat_loss(
    http_agent: HttpAgent, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = http_agent
    monkeypatch.setenv("DIRECTOR_RUNTIME_LEASE_SECONDS", "45")
    monkeypatch.setenv("DIRECTOR_RUNTIME_HEARTBEAT_SECONDS", "5")
    clear_settings_cache()
    thread = await _open_thread(agent)
    accepted = await _accept(agent, thread, {
        "content": "Read the shot before any new action", "request_key": "heartbeat-pg",
    })
    turn_id = UUID(accepted["turn_id"])
    model_started = asyncio.Event()
    release_model = asyncio.Event()
    renewed = asyncio.Event()
    disconnect = asyncio.Event()
    original_heartbeat = DirectorRuntimeControlService.heartbeat
    original_model = agent.chat.handle
    renewals = []

    async def fail_after_first_renewal(service, lease, *, ttl):
        if renewals:
            disconnect.set()
            raise ConnectionError("synthetic loss while trying to renew")
        next_lease = await original_heartbeat(service, lease, ttl=ttl)
        renewals.append((lease.expires_at, next_lease.expires_at, next_lease.epoch))
        renewed.set()
        return next_lease

    async def blocked_model(request):
        model_started.set()
        await release_model.wait()
        return await original_model(request)

    monkeypatch.setattr(DirectorRuntimeControlService, "heartbeat", fail_after_first_renewal)
    monkeypatch.setattr(agent.chat, "handle", blocked_model)
    running = asyncio.create_task(_execute(agent, str(turn_id)))
    try:
        async with asyncio.timeout(25):
            await model_started.wait()
            with Session(agent.database.engine) as db:
                turn = db.get(DirectorTurn, turn_id)
                deadline = turn.deadline
                control = db.get(DirectorRuntimeControl, turn.runtime_execution_id)
                original_revision = control.revision
                assert turn.agent_lease_token is None and turn.agent_lease_expires_at is None
                assert turn.status == "thinking" and control.lease_epoch == 1
            await renewed.wait()
            previous, expiry, epoch = renewals[0]
            assert expiry > previous + timedelta(seconds=4) and epoch == 1
            await disconnect.wait()
            with Session(agent.database.engine) as db:
                turn = db.get(DirectorTurn, turn_id)
                control = db.get(DirectorRuntimeControl, turn.runtime_execution_id)
                assert turn.deadline == deadline and control.revision == original_revision
                assert control.lease_expires_at == expiry
            release_model.set()
            result = await running
        assert result["status"] == "failed" and result["stop_reason"] == "lease_lost"
        assert len(agent.chat.requests) == 1
        with Session(agent.database.engine) as db:
            turn = db.get(DirectorTurn, turn_id)
            control = db.get(DirectorRuntimeControl, turn.runtime_execution_id)
            assert control.checkpoint_ref is None and control.lease_owner is None
            invocations = list(db.scalars(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == turn_id,
            )))
            assert len(invocations) == 1 and invocations[0].status == "completed"
            assert db.scalar(select(func.count(DirectorToolCall.id)).where(
                DirectorToolCall.turn_id == turn_id,
            )) == 0
    finally:
        release_model.set()
        await asyncio.gather(running, return_exceptions=True)
        clear_settings_cache()


@pytest.mark.asyncio
async def test_same_request_key_returns_original_acceptance_and_conflicts_on_new_input(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    thread_id = await _open_thread(agent)
    body = {"content": "Inspect the shot.", "request_key": "acceptance-identity"}
    first = await _accept(agent, thread_id, body)
    replay = await _accept(agent, thread_id, body, expected_status=200)
    assert replay == first
    assert agent.chat.requests == []
    conflict = await agent.client.post(
        f"{agent.threads_path}/{thread_id}/messages",
        json={"content": "A different instruction.", "request_key": "acceptance-identity"},
        headers=agent.headers,
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["details"]["code"] == "AGENT_REQUEST_KEY_REUSED"
    assert agent.chat.requests == []
    with Session(agent.database.engine) as session:
        assert (
            session.scalar(
                select(func.count(DirectorTurn.id)).where(
                    DirectorTurn.project_id == agent.project_id,
                )
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count(DirectorMessage.id)).where(
                    DirectorMessage.project_id == agent.project_id,
                )
            )
            == 1
        )
        assert (
            session.scalar(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.project_id == agent.project_id,
                    OutboxEvent.topic == "director.turn.accepted",
                )
            )
            == 1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("http_agent", ["chat_text_v1"], indirect=True)
async def test_plain_chat_contract_is_rejected_before_any_model_submission(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    thread_id = await _open_thread(agent)
    response = await agent.client.post(
        f"{agent.threads_path}/{thread_id}/messages",
        json={
            "content": "Inspect the shot",
            "request_key": "plain-chat-rejected",
        },
        headers=agent.headers,
    )
    assert response.status_code == 422, response.text
    assert "DIRECTOR_AGENT_TOOLS_UNAVAILABLE" in response.text
    assert response.json()["details"]["request_accepted"] is False
    assert agent.chat.requests == []
    with Session(agent.database.engine) as session:
        assert (
            session.scalar(
                select(func.count(DirectorInvocation.id)).where(
                    DirectorInvocation.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count(DirectorTurn.id)).where(
                    DirectorTurn.project_id == agent.project_id,
                )
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count(OutboxEvent.id)).where(
                    OutboxEvent.project_id == agent.project_id,
                    OutboxEvent.topic == "director.turn.accepted",
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_real_auth_csrf_and_selected_workspace_block_agent_before_transport(
    http_agent: HttpAgent,
) -> None:
    agent = http_agent
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent.app), base_url="http://testserver"
    ) as anonymous:
        denied = await anonymous.post(agent.threads_path, json={})
        assert denied.status_code == 401
    missing_csrf = await agent.client.post(agent.threads_path, json={})
    assert missing_csrf.status_code == 403
    thread_id = await _open_thread(agent)
    agent.client.headers["X-Workspace-Id"] = str(agent.other_workspace_id)
    wrong_workspace = await agent.client.post(
        f"{agent.threads_path}/{thread_id}/messages",
        json={
            "content": "Read another workspace",
            "request_key": "wrong-workspace",
        },
        headers=agent.headers,
    )
    assert wrong_workspace.status_code in {403, 404}, wrong_workspace.text
    assert agent.chat.requests == []


async def test_confirmed_plan_read_keeps_original_identity_under_pg_rls(http_agent):
    from app.director.assistant_models import DirectorThread
    from app.director.film_revision import FilmPlanSectionInput
    from tests.fixtures.director_master_runs import seed_confirmed_film_plan, seed_master_run_turn

    agent = http_agent
    thread_id = UUID(await _open_thread(agent, project_scope=True))
    async with agent.factory() as session:
        actor, project = await _agent_scope(agent, session)
        thread = await session.get(DirectorThread, thread_id)
        assert thread is not None
        origin = await seed_master_run_turn(session, project, actor, thread)
        service = MasterRunService(session, actor=actor, project=project)
        run = await service.create_for_origin_turn(turn_id=origin.id, goal="查看已确认方案")
        original, film, _ = await seed_confirmed_film_plan(
            session, project=project, user=actor, thread=thread, run=run,
        )
        await session.commit()
        await _agent_scope(agent, session)
        directory = await service.read_confirmed_film_plan(
            run.id, thread_id=thread_id, model_resolution={}, content_bytes=512,
        )
        assert directory.page.base.plan_id == original.id
        await seed_confirmed_film_plan(
            session, project=project, user=actor, thread=thread, run=run,
            revision=2, title="后来的方案",
        )
        await session.commit()
        await _agent_scope(agent, session)
        controls = (run.revision, run.control_epoch, run.status, run.current_plan_id)
        request = FilmPlanSectionInput(
            base=directory.page.base, section="story", episode_number=1,
        )
        result = await service.read_confirmed_film_plan_section(
            run.id, thread_id=thread_id, request=request, model_resolution={}, content_bytes=512,
        )
        assert result.page.base.plan_id == original.id
        assert film.episodes[0].story_markdown.startswith(result.page.items[0].fragment)
        assert len(result.page.items[0].fragment.encode()) <= 512
        with pytest.raises(AppError):
            await service.read_confirmed_film_plan_section(
                run.id, thread_id=uuid4(), request=request, model_resolution={},
            )
        with pytest.raises(AppError):
            async with agent.factory() as other_workspace:
                await select_access_scope(
                    other_workspace, workspace_id=agent.other_workspace_id, user_id=actor.id,
                )
                await MasterRunService(
                    other_workspace, actor=actor, project=project,
                ).read_confirmed_film_plan_section(
                    run.id, thread_id=thread_id, request=request, model_resolution={},
                )
        await _agent_scope(agent, session)
        await session.refresh(run)
        assert (run.revision, run.control_epoch, run.status, run.current_plan_id) == controls
        assert await session.scalar(select(func.count(NodeRun.id))) == 0
        assert await session.scalar(select(func.count(ProviderOperation.id))) == 0
    assert agent.chat.requests == []


async def test_director_reads_original_execution_diagnostics_under_pg_rls(http_agent, monkeypatch):
    from app.contracts.production_facts import DiagnosticScope, ExecutionDiagnosticsInput
    from app.production.application.run_facts import ProductionRunFacts
    from app.production.service import GraphService

    agent = http_agent
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        graphs = GraphService(session)
        graph = await graphs.create_graph(
            project_id=agent.project_id, scope_type="shot", scope_entity_id=agent.shot_id,
            template_key="diagnostic-fixture", created_by=agent.actor_id,
            definition={"nodes": [{"key": "video", "type": "video"}], "edges": []},
        )
        materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
        version = await graphs.publish(
            version_id=materialized.version.id, published_by=agent.actor_id,
        )
        run = NodeRun(
            project_id=agent.project_id, graph_version_id=version.id,
            graph_node_id=materialized.nodes["video"].id,
            idempotency_key=f"diagnostic:{uuid4()}", input_hash="a" * 64, status="failed",
            created_by=agent.actor_id,
            input_snapshot={
                "shot_id": str(agent.shot_id), "node_key": "video", "prompt": "PRIVATE",
            },
            error_code="PROVIDER_RATE_LIMITED", error_summary="PRIVATE response with credential",
        )
        session.add(run)
        await session.flush()
        operation = ProviderOperation(
            node_run_id=run.id, operation_kind="video.generate", actual_provider="synthetic",
            actual_model="frozen-model-v1", request_fingerprint="b" * 64,
            status="unknown_submission", capability_manifest_hash="c" * 64,
            request_summary={"prompt": "PRIVATE prompt", "api_key": "PRIVATE key"},
        )
        session.add(operation)
        await session.commit()
        run_id, operation_id = run.id, operation.id

    async def diagnose(request):
        body = json.loads(request.content)
        agent.chat.requests.append(body)
        if len(agent.chat.requests) == 1:
            assert "shot_execution_diagnostics" in {
                item["function"]["name"] for item in body["tools"]
            }
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "read-diagnostic", "type": "function", "function": {
                    "name": "shot_execution_diagnostics",
                    "arguments": json.dumps({
                        "shot_id": str(agent.shot_id), "node_run_id": str(run_id),
                    }),
                },
            }]}
            reason = "tool_calls"
        else:
            assert len(agent.chat.requests) == 2
            receipt = json.loads(body["messages"][-1]["content"])
            assert receipt["ok"] is True, receipt
            item = receipt["data"]["items"][0]
            assert item["node_run_id"] == str(run_id) and item["operation_id"] == str(operation_id)
            assert item["model"]["model"] == "frozen-model-v1"
            assert item["error_category"] == "rate_limited" and item["operation_outcome_unknown"]
            assert "PRIVATE" not in json.dumps(receipt)
            message = {
                "role": "assistant", "content": "原调用结果未知，需要核对原任务，不能直接重发。",
            }
            reason = "stop"
        return httpx.Response(200, json={
            "model": body["model"], "choices": [{"finish_reason": reason, "message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    monkeypatch.setattr(agent.chat, "handle", diagnose)
    thread_id = await _open_thread(agent)
    accepted = await _accept(agent, thread_id, {
        "content": "这个镜头哪次失败，模型是什么，现在能不能重试？",
        "request_key": "read-diagnostic",
    })
    state = await _settle(agent, thread_id, accepted)
    assert state["turn"]["status"] == "completed", (state, agent.chat.fixture_errors)
    assert len(agent.chat.requests) == 2 and not state["turn"]["proposal_ids"]
    scope = DiagnosticScope(
        actor_id=agent.actor_id, workspace_id=agent.workspace_id, project_id=agent.project_id,
        scope_type="shot", scope_entity_id=agent.shot_id,
    )
    cases = [
        (scope, ExecutionDiagnosticsInput(shot_id=agent.other_shot_id, node_run_id=run_id)),
        (scope.model_copy(update={"actor_id": uuid4()}),
         ExecutionDiagnosticsInput(shot_id=agent.shot_id)),
        (scope.model_copy(update={"workspace_id": agent.other_workspace_id}),
         ExecutionDiagnosticsInput(shot_id=agent.shot_id)),
    ]
    for denied_scope, request in cases:
        async with agent.factory() as session:
            with pytest.raises(AppError):
                await ProductionRunFacts(session).diagnostics(scope=denied_scope, request=request)
    with Session(agent.database.engine) as session:
        assert session.scalar(select(func.count(NodeRun.id)).where(
            NodeRun.project_id == agent.project_id,
        )) == 1
        persisted = session.get(ProviderOperation, operation_id)
        assert persisted.status == "unknown_submission"
        assert persisted.request_summary["api_key"] == "PRIVATE key"
        assert session.scalar(select(func.count(DirectorProposal.id)).where(
            DirectorProposal.project_id == agent.project_id,
        )) == 0


@pytest.mark.parametrize("first", ["source_read", "first_restrictive_declaration"])
async def test_public_media_first_direct_declaration_orders_with_source_read(
    http_agent,
    tmp_path,
    first,
):
    from io import BytesIO

    from app.assets.source_use import SourceUseService
    from app.storage.minio_store import reset_object_store_for_tests
    from PIL import Image
    from tests.fixtures.postgres_locking import _assert_pg_wait

    agent = http_agent
    image = BytesIO()
    Image.new("RGB", (48, 32), "#102030").save(image, format="PNG")
    url, _, version, part, _, _ = await _public_vision_fixture(
        agent,
        reset_object_store_for_tests(),
        image.getvalue(),
        "public_inherited",
        tmp_path,
    )
    assert version == 0
    project_id, artifact_id = (UUID(value) for value in url.split("/")[-3::2])
    source = replace(agent, project_id=project_id, workspace_id=agent.other_workspace_id)
    production_uses = ["creation", "external_processing"]

    async def grants(session, purposes=production_uses, project=agent.project_id):
        return (
            await session.execute(
                text("""
            SELECT * FROM app.public_media_context_source(:project,:link,:item,:digest,
                CAST(:purposes AS text[]),true,:actor,:workspace,:active_project)
        """),
                {
                    "project": project,
                    "link": UUID(part["public_asset_link_id"]),
                    "item": UUID(part["publication_item_id"]),
                    "digest": part["expected_content_hash"],
                    "purposes": purposes,
                    "actor": agent.actor_id, "workspace": agent.workspace_id,
                    "active_project": agent.project_id,
                },
            )
        ).all()

    async def declare(session):
        actor, project = await _agent_scope(source, session)
        return await SourceUseService(session, actor=actor, project=project).declare(
            artifact_id=artifact_id,
            expected_version=0,
            allowed_uses=["library_reference"],
            statement="仅允许库中查看，撤销派生用途",
            request_key="first-restrictive-declaration",
        )

    async with agent.factory() as session:
        await _agent_scope(agent, session)
        for no_admission in ([], ["external_processing"], ["creation"], ["creation", "unknown"]):
            assert not await grants(session, no_admission)
        assert not await grants(session, project=project_id)
        [eligible] = await grants(session)
        assert eligible.artifact_id == artifact_id and eligible.source_project_id == project_id
        await session.commit()

    waiting = asyncio.Queue()
    async with agent.factory() as holder:
        if first == "source_read":
            await _agent_scope(agent, holder)
            assert await grants(holder)

            async def run_waiter():
                async with agent.factory() as session:
                    waiting.put_nowait(await session.scalar(text("SELECT pg_backend_pid()")))
                    row = await declare(session)
                    await session.commit()
                    return row.state
        else:
            await declare(holder)

            async def run_waiter():
                async with agent.factory() as session:
                    await _agent_scope(agent, session)
                    waiting.put_nowait(await session.scalar(text("SELECT pg_backend_pid()")))
                    return await grants(session)

        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        waiter = asyncio.create_task(run_waiter())
        try:
            await _assert_pg_wait(
                agent,
                waiter=waiter,
                holder_pid=holder_pid,
                waiting_pid=await asyncio.wait_for(waiting.get(), timeout=10),
            )
            await holder.commit()
            assert await asyncio.wait_for(waiter, timeout=10) == (
                "declared" if first == "source_read" else []
            )
        finally:
            if not waiter.done():
                waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
    async with agent.factory() as session:
        await _agent_scope(agent, session)
        assert not await grants(session)


@pytest.mark.parametrize("http_agent", ["chat_tools_vision_v1"], indirect=True)
@pytest.mark.parametrize("case", [
    "artifact", "file", "reparsed", "withdrawn",
    "public_image", "public_video", "public_revoked", "public_changed", "public_detached",
    "public_after_decode",
])
async def test_project_vision_preview_and_worker_use_identical_pixels(
    http_agent, monkeypatch, case, tmp_path
):
    import base64
    import hashlib
    import io

    from app.execution.models import Artifact
    from app.storage.minio_store import reset_object_store_for_tests
    from PIL import Image

    agent = http_agent
    store = reset_object_store_for_tests()
    buf = io.BytesIO()
    Image.new("RGB", (1200, 600), "#d93443").save(buf, format="PNG")
    stored = await store.put_bytes(
        object_key=f"fixture/{uuid4()}", data=buf.getvalue(), mime_type="image/png"
    )
    with Session(agent.database.engine) as db:
        media = Artifact(
            project_id=agent.project_id,
            artifact_type="image",
            storage_state="available",
            object_key=stored.object_key,
            content_hash=stored.content_hash,
            mime_type="image/png",
            byte_size=stored.byte_size,
        )
        db.add(media)
        db.flush()
        media_id = str(media.id)
        connection = db.scalar(
            select(ProviderConnection).where(ProviderConnection.workspace_id == agent.workspace_id)
        )
        ref = GatewayReference.model_validate(connection.gateway_ref)
        db.commit()

    # The fixture's manager already holds the exact synthetic upstream configuration.
    async def checked_config(_self, *, workspace_id, actor, connection_id):
        from app.providers.litellm_gateway.management import GatewayConfigurationRead

        assert workspace_id == agent.workspace_id and ref.connection_id == connection_id
        return GatewayConfigurationRead(
            base_url=model().base_url,
            model_id=ref.remote_model_id,
            deployment_id=ref.deployment_id,
            key_revision=ref.key_revision,
            contract_profile=ref.contract_profile,
        )

    monkeypatch.setattr(GatewayModelService, "configuration", checked_config)
    model_id = f"litellm/{ref.connection_id}/{ref.alias}"
    route = await agent.client.post(
        f"/api/v1/workspaces/{agent.workspace_id}/provider-destinations",
        headers=agent.headers,
        json={
            "binding_ref": model_id,
            "expected_revision": 0,
            "expected_configuration_hash": hashlib.sha256(
                json.dumps(
                    ref.execution_reference(), sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest(),
            "processing_location": "external",
            "purposes": ["director_text", "vision_input"],
        },
    )
    assert route.status_code == 201, route.text
    thread = await agent.client.post(
        agent.threads_path,
        headers=agent.headers,
        json={"scope_type": "project", "scope_entity_id": str(agent.project_id)},
    )
    assert thread.status_code == 201, thread.text
    tid = thread.json()["id"]
    artifact = f"/api/v1/projects/{agent.project_id}/artifacts/{media_id}"
    part = {
        "kind": "artifact",
        "artifact_id": media_id,
        "expected_content_hash": stored.content_hash,
    }
    preview_path = artifact + "/vision-preview"
    use_headers = agent.headers
    use_version = 0
    allowed_uses = ["external_processing"]
    public = case.startswith("public_")
    if public:
        artifact, use_headers, use_version, part, item_path, link_id = await _public_vision_fixture(
            agent, store, buf.getvalue(), case, tmp_path,
        )
        preview_path = item_path + "/vision-preview"
        allowed_uses.append("library_reference")
        if case == "public_revoked":
            allowed_uses.append("creation")
    elif case != "artifact":
        from app.access.guard import select_access_scope
        from app.assets.project_files import ProjectFileService
        from app.assets.source_use import SourceUseService

        uploaded = await agent.client.post(
            f"/api/v1/projects/{agent.project_id}/files",
            params={"filename": "灯会.png", "request_key": "image-fixture"},
            headers={**agent.headers, "Content-Type": "image/png"},
            content=buf.getvalue(),
        )
        assert uploaded.status_code == 201, uploaded.text
        rev = UUID(uploaded.json()["revision_id"])
        with Session(agent.database.engine) as db:
            owner_id = db.get(Workspace, agent.workspace_id).owner_user_id
        async with agent.factory() as session:
            await select_access_scope(
                session,
                user_id=owner_id,
                workspace_id=agent.workspace_id,
                project_id=agent.project_id,
            )
            session.info["selected_workspace_id"] = agent.workspace_id
            actor = await session.get(User, owner_id)
            files = ProjectFileService(
                session, actor=actor, project_id=agent.project_id, store=store
            )
            parsed = await files.extract(rev)
            frags, _ = await files.list_fragments(parsed.current_extraction_id)
            fragment = next(f for f in frags if f.extraction_method == "visual_input")
            project = await session.get(Project, agent.project_id)
            assert project is not None
            declaration = await SourceUseService(session, actor=actor, project=project).declare(
                file_revision_id=rev, allowed_uses=["research"],
                statement="合成测试图仅允许研究", request_key="vision-research-only",
            )
            use_version = declaration.result_version
            await session.commit()
        artifact = f"/api/v1/projects/{agent.project_id}/file-revisions/{rev}"
        preview_path = artifact + f"/fragments/{fragment.id}/vision-preview"
        part = {
            "kind": "file",
            "file_revision_id": str(rev),
            "source_fragment_id": str(fragment.id),
            "expected_content_hash": stored.content_hash,
        }
    preview = await agent.client.get(
        preview_path,
        params={
            "expected_content_hash": part["expected_content_hash"], **part.get("transform", {}),
        },
    )
    assert preview.status_code == 200, preview.text[:180] if preview.status_code != 200 else ""
    size = (320, 180) if case == "public_video" else (1024, 512)
    assert Image.open(io.BytesIO(preview.content)).size == size
    body = {"content": "Inspect this picture", "request_key": "vision-one", "media_parts": [part]}
    refused = await agent.client.post(
        f"{agent.threads_path}/{tid}/messages", headers=agent.headers, json=body
    )
    assert refused.status_code == 422 and refused.json()["details"]["code"] == "SOURCE_USE_BLOCKED"
    grant = await agent.client.put(
        artifact + "/source-use",
        headers=use_headers,
        json={
            "expected_version": use_version,
            "state": "declared",
            "allowed_uses": allowed_uses,
            "statement": "合成测试图",
            "request_key": "use-once",
        },
    )
    assert grant.status_code in (200, 201), grant.text
    accepted = await _accept(agent, tid, body)
    assert not agent.chat.requests
    if case == "reparsed":
        from app.assets.project_files import current_processor_profile

        async with agent.factory() as session:
            await select_access_scope(
                session,
                user_id=owner_id,
                workspace_id=agent.workspace_id,
                project_id=agent.project_id,
            )
            session.info["selected_workspace_id"] = agent.workspace_id
            actor = await session.get(User, owner_id)
            files = ProjectFileService(
                session, actor=actor, project_id=agent.project_id, store=store
            )
            item, revision = await files.read_revision(rev)
            await files.accept_extraction(
                rev,
                action="reparse",
                request_key="reparse-vision",
                expected_file_version=item.version,
                expected_attempt=revision.attempt,
                expected_extraction_id=revision.current_extraction_id,
                processor_profile_revision=current_processor_profile(),
            )
            await session.commit()
        assert (
            await agent.client.get(
                preview_path, params={"expected_content_hash": stored.content_hash}
            )
        ).status_code == 404
    if case == "public_detached":
        detached = await agent.client.patch(
            f"/api/v1/projects/{agent.project_id}/public-asset-links/{link_id}",
            headers=agent.headers, json={"expected_version": 1, "attached": False},
        )
        assert detached.status_code == 200
    if case == "public_changed":
        changed = await agent.client.put(artifact + "/source-use", headers=use_headers, json={
            "expected_version": grant.json()["result_version"], "allowed_uses": allowed_uses,
            "state": "declared", "statement": "Changed license statement", "request_key": "changed",
        })
        assert changed.status_code == 200, changed.text
    if case in {"withdrawn", "public_revoked"}:
        withdrawn = await agent.client.put(
            artifact + "/source-use",
            headers=use_headers,
            json={
                "expected_version": grant.json()["result_version"],
                "state": "revoked",
                "allowed_uses": [],
                "request_key": "withdraw",
            },
        )
        assert withdrawn.status_code == 200, withdrawn.text
    if case == "public_after_decode":
        from app.director import turn_lifecycle

        prepare = turn_lifecycle.prepare_vision_frame

        async def change_after_decode(source, media_part, store):
            frame = await prepare(source, media_part, store)
            changed = await agent.client.put(artifact + "/source-use", headers=use_headers, json={
                "expected_version": grant.json()["result_version"], "state": "declared",
                "allowed_uses": ["library_reference"], "statement": "Library only",
                "request_key": "after-decode",
            })
            assert changed.status_code == 200, changed.text
            return frame

        monkeypatch.setattr(turn_lifecycle, "prepare_vision_frame", change_after_decode)
    result = await _execute(agent, accepted["turn_id"])
    if case in {
        "withdrawn", "reparsed", "public_revoked", "public_changed", "public_detached",
        "public_after_decode",
    }:
        expected_status = "stale" if case == "public_after_decode" else "failed"
        assert result["status"] == expected_status and not agent.chat.requests
        with Session(agent.database.engine) as db:
            assert (
                db.scalar(
                    select(func.count(DirectorInvocation.id)).where(
                        DirectorInvocation.turn_id == UUID(accepted["turn_id"])
                    )
                )
                == 0
            )
        return
    assert result["status"] == "completed", result
    assert len(agent.chat.requests) == 2
    for call in agent.chat.requests:
        user = next(m for m in reversed(call["messages"]) if m["role"] == "user")
        assert (
            base64.b64decode(user["content"][1]["image_url"]["url"].split(",")[1], validate=True)
            == preview.content
        )
    repeated = await _accept(agent, tid, body, expected_status=200)
    assert repeated == accepted and len(agent.chat.requests) == 2
    with Session(agent.database.engine) as db:
        entries = db.scalars(
            select(DirectorInvocation).where(
                DirectorInvocation.turn_id == UUID(accepted["turn_id"])
            )
        ).all()
        assert len(entries) == 2
        for entry in entries:
            assert (
                entry.request_snapshot["media_parts"][0]["content_hash"]
                == hashlib.sha256(preview.content).hexdigest()
            )
            assert "data:image" not in json.dumps(entry.request_snapshot)

    if case in {"artifact", "file", "public_image"}:
        async with agent.factory() as db:
            actor, project = await _agent_scope(agent, db)
            turn = await db.get(DirectorTurn, UUID(accepted["turn_id"]))
            assert turn is not None
            basis = read_source_basis(turn.response_summary["source_basis"])
            assert [(item.turn_id, item.kind) for item in basis.origins] == [(turn.id, "vision")]
            resolution = dict(turn.model_resolution)
            [evidence] = await require_source_basis(
                db,
                basis=basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(tid),
                model_resolution=resolution,
            )
            assert (
                evidence["source_revisions"] == turn.intent_snapshot["vision"]["source_revisions"]
            )
            assert evidence["egress"]["destination_revision_id"] == route.json()["id"]
            assert "data:image" not in json.dumps(evidence)
            with pytest.raises(AppError) as media_denied:
                await freeze_media_context_sources(
                    db,
                    basis=basis,
                    project=project,
                    actor_id=actor.id,
                    thread_id=UUID(tid),
                )
            expected = "SOURCE_USE_BLOCKED"
            assert media_denied.value.details["code"] == expected
        current_version = grant.json()["result_version"]
        upgrade = await agent.client.put(
            artifact + "/source-use",
            headers=use_headers,
            json={
                "expected_version": current_version,
                "state": "declared",
                "allowed_uses": ["creation", "external_processing", "library_reference", "export"]
                if public
                else ["creation", "external_processing"],
                "statement": "授予两项许可",
                "request_key": "grant-media-context",
            },
        )
        assert upgrade.status_code == 200, upgrade.text
        current_version = upgrade.json()["result_version"]
        async with agent.factory() as db:
            actor, project = await _agent_scope(agent, db)
            [vision] = await freeze_media_context_sources(
                db,
                basis=basis,
                project=project,
                actor_id=actor.id,
                thread_id=UUID(tid),
            )
            assert (
                vision.origin_turn_id == turn.id
                and vision.content_hash == part["expected_content_hash"]
            )
            assert (
                str(vision.artifact_id)
                if case in {"artifact", "public_image"}
                else str(vision.file_revision_id)
            ) == (
                artifact.rsplit("/", 1)[1]
                if public
                else part["artifact_id"]
                if case == "artifact"
                else part["file_revision_id"]
            )
            assert {str(revision) for revision in vision.source_revisions.values()} == {
                upgrade.json()["revision_id"],
            }
        withdrawn = await agent.client.put(
            artifact + "/source-use",
            headers=use_headers,
            json={
                "expected_version": current_version,
                "state": "revoked",
                "allowed_uses": [],
                "request_key": "revoke-derived-vision",
            },
        )
        assert withdrawn.status_code == 200, withdrawn.text
        async with agent.factory() as db:
            actor, project = await _agent_scope(agent, db)
            with pytest.raises(AppError) as denied_basis:
                await require_source_basis(
                    db,
                    basis=basis,
                    project=project,
                    actor_id=actor.id,
                    thread_id=UUID(tid),
                    model_resolution=resolution,
                )
            assert denied_basis.value.details["code"] == "SOURCE_USE_BLOCKED"
        assert len(agent.chat.requests) == 2
