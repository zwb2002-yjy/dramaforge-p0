"""Verify read continuation and the stored request identity boundary."""

import json

import pytest
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate, fingerprint
from app.director.assistant_models import DirectorToolCall
from app.director.interjections import DirectorInterjectionBody
from app.director.invocation_models import DirectorInvocation
from app.director.turn_models import DirectorTurn
from app.shared.errors import ConflictError, ValidationAppError
from pydantic import ValidationError
from sqlalchemy import func, select
from test_director_agent_service import ScriptedModel, accept_turn, execute, read_shot
from test_director_agent_service import agent_world as agent_world


def _repeated_reads():
    return [
        AgentModelResponse(tool_calls=[
            AgentToolCall(name="project_get", call_id=f"read-{index}", arguments={}),
        ])
        for index in range(5)
    ]


async def test_manual_continuation_reads_prior_receipts_without_replaying(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(*_repeated_reads())
    request = AgentRequest(content="查看项目后讨论", request_key="manual-halt")
    source = await accept_turn(world, thread.id, request, model=model)
    halted = await world.service.execute_queued(source.turn_id, model=model)
    assert halted.stop_reason == "repeated_tool_call"
    assert halted.halt_receipt and halted.halt_receipt.can_resume and halted.retry_candidate

    continued, created = await world.service.retry_failed(
        source.turn_id, expected_revision=halted.version, request_key="manual-checkpoint",
        model=model,
    )
    assert created and continued.turn_id != source.turn_id
    followup = ScriptedModel(AgentModelResponse(text="已根据项目现状完成讨论。"))
    result = await world.service.execute_queued(
        continued.turn_id, model=followup,
    )
    assert result.status == "completed" and len(followup.calls) == 1
    recall = json.loads(followup.calls[0]["messages"][0].content)
    assert recall["completed_reads"][0]["tool"] == "project_get"
    assert len(recall["completed_reads"]) == 1
    async with world.factory() as session:
        calls = await session.scalar(select(func.count()).select_from(DirectorToolCall))
        assert calls == 5
        old = await session.get(DirectorTurn, source.turn_id)
        assert old.status == "failed" and old.revision == halted.version


@pytest.mark.parametrize("tamper", [False, True])
async def test_manual_continuation_validates_receipts_and_recalls_consumed_interjections(
    agent_world, tamper,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(*_repeated_reads())
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="查看项目", request_key="continuation-source", resume_policy="auto_on_checkpoint",
    ), model=model)
    interjection = await world.service.interject(accepted.turn_id, DirectorInterjectionBody(
        thread_id=thread.id, request_key="keep-the-dialogue", content="保留对白",
    ))
    assert not interjection.consumed
    # A known rejection after a read permits explicit continuation. No retry may
    # reuse the old read receipt after its stored evidence has changed.
    model = ScriptedModel(*_repeated_reads()[:1], ValidationAppError(
        "Known rejection", details={"code": "DIRECTOR_AGENT_MODEL_FAILED",
                                    "provider_code": "quota_exhausted"},
    ))
    previous = await execute(world, accepted, model=model)
    assert previous.halt_receipt and previous.halt_receipt.can_resume
    followup = ScriptedModel(AgentModelResponse(text="继续讨论。"))
    retry, created = await world.service.retry_failed(
        accepted.turn_id, expected_revision=previous.version, request_key="continued-read",
        model=followup,
    )
    assert created
    async with world.factory() as session:
        source = await session.get(DirectorTurn, accepted.turn_id)
        current = await session.get(DirectorTurn, retry.turn_id)
        assert current.intent_snapshot["tools"] == source.intent_snapshot["tools"]
        if tamper:
            row = await session.scalar(select(DirectorToolCall).where(
                DirectorToolCall.turn_id == accepted.turn_id,
            ))
            row.result = {**row.result, "data": {"text": "altered"}}
            await session.commit()

    result = await execute(world, retry, model=followup)
    if tamper:
        assert result.status == "failed" and result.stop_reason == "read_continuation_unavailable"
        assert followup.calls == []
    else:
        assert result.status == "completed" and len(followup.calls) == 1
        instructions = [
            message.content for message in followup.calls[0]["messages"] if message.role == "user"
        ]
        assert instructions[-2:] == ["查看项目", "保留对白"]


async def test_manual_resume_drops_a_replaced_handwritten_shot(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(read_shot(world.shot_id), ValidationAppError(
        "Known refusal", details={"code": "DIRECTOR_AGENT_MODEL_FAILED",
                                  "provider_code": "quota_exhausted"},
    ))
    source = await accept_turn(world, thread.id, AgentRequest(
        content="查看这一镜", request_key="shot-halt",
    ), model=model)
    halted = await world.service.execute_queued(source.turn_id, model=model)
    assert halted.stop_reason == "quota_exhausted" and len(model.calls) == 2
    assert any(m.role == "tool" and json.loads(m.content)["ok"] for m in model.calls[1]["messages"])
    async with world.factory() as session:
        shot = await session.get(Shot, world.shot_id)
        shot.visual_description = "改为雨夜"
        shot.version += 1
        await session.commit()
    followup = ScriptedModel(AgentModelResponse(text="需要重新读取镜头。"))
    continued, created = await world.service.retry_failed(
        source.turn_id, expected_revision=halted.version, request_key="shot-resume", model=followup,
    )
    assert created
    result = await world.service.execute_queued(
        continued.turn_id, model=followup,
    )
    assert result.status == "completed" and len(followup.calls) == 1
    assert json.loads(followup.calls[0]["messages"][0].content)["completed_reads"] == []


@pytest.mark.parametrize("provider_code", ["insufficient_balance", "quota_exhausted"])
async def test_provider_funding_halt_requires_manual_checkpoint_continue(
    agent_world, provider_code,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(_repeated_reads()[0], ValidationAppError(
        "The provider declined a known submission",
        details={"code": "DIRECTOR_AGENT_MODEL_FAILED", "provider_code": provider_code},
    ))
    source = await accept_turn(world, thread.id, AgentRequest(
        content="查看项目后讨论", request_key="funding-halt", resume_policy="auto_on_checkpoint",
    ), model=model)
    halted = await world.service.execute_queued(source.turn_id, model=model)
    assert halted.stop_reason == provider_code and len(model.calls) == 2
    assert halted.halt_receipt and halted.halt_receipt.can_resume and halted.retry_candidate
    assert halted.halt_receipt.retry_class == "none"
    next_model = ScriptedModel(AgentModelResponse(text="已根据完成的查阅结果继续。"))
    continued, created = await world.service.retry_failed(
        source.turn_id, expected_revision=halted.version, request_key="funding-resume",
        model=next_model,
    )
    assert created and continued.turn_id != source.turn_id
    result = await world.service.execute_queued(
        continued.turn_id, model=next_model,
    )
    assert result.status == "completed" and len(next_model.calls) == 1
    recall = json.loads(next_model.calls[0]["messages"][0].content)
    assert recall["completed_reads"][0]["tool"] == "project_get"

async def test_explicit_auto_exploration_continues_once_with_monotonic_steps(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(
        *_repeated_reads(), AgentModelResponse(text="已用完成的查阅结果总结。"),
    )
    source = await accept_turn(world, thread.id, AgentRequest(
        content="自动查阅并总结项目", request_key="auto-checkpoint",
        resume_policy="auto_on_checkpoint",
    ), model=model)
    result = await execute(world, source, model=model)
    assert result.status == "completed" and len(model.calls) == 6
    assert not any(
        tool["function"]["name"].endswith("_propose")
        for call in model.calls for tool in call["tools"]
    )
    last_messages = model.calls[-1]["messages"]
    assert sum(row.role == "tool" for row in last_messages) == 5
    async with world.factory() as session:
        row = await session.get(DirectorTurn, result.turn_id)
        assert row.response_summary["automatic_resume"] == {"model_step": 5, "tool_step": 5}
        operations = list(await session.scalars(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == result.turn_id,
        )))
        assert len(operations) == 6
        assert len({operation.id for operation in operations}) == 6


async def test_auto_policy_keeps_unknown_submission_on_original_invocation(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(_repeated_reads()[0], RuntimeError("lost provider response"))
    source = await accept_turn(world, thread.id, AgentRequest(
        content="自动查阅并总结项目", request_key="unknown-auto",
        resume_policy="auto_on_checkpoint",
    ), model=model)
    result = await execute(world, source, model=model)
    assert result.transport_status == result.stop_reason == "unknown_submission"
    assert result.halt_receipt and result.halt_receipt.can_resume is False
    assert len(model.calls) == 2
    async with world.factory() as session:
        row = await session.get(DirectorTurn, result.turn_id)
        assert "automatic_resume" not in row.response_summary


def test_automatic_policy_and_retired_fields_are_validated_at_public_admission():
    with pytest.raises(ValidationError):
        AgentRequest(content="目标", request_key="unsafe", intent="create_goal",
                     resume_policy="auto_on_checkpoint")
    with pytest.raises(ValidationError):
        AgentRequest(content="检查", request_key="retired", limits={"model_calls": 6})


async def _store_legacy_request(world, turn_id, request, *, deadline_seconds=120):
    limits = {"model_calls": 6, "tool_calls": 12, "deadline_seconds": deadline_seconds,
              "context_bytes": 64000}
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, turn_id)
        original = request.model_dump(mode="json", exclude={"resume_policy"})
        turn.request_summary = {
            **turn.request_summary,
            "limits": limits,
            "request": {**original, "limits": limits},
            "input_hash": fingerprint({
                "thread_id": turn.thread_id, "request": {**request.hash_input(), "limits": limits},
            }),
        }
        await session.commit()


async def test_legacy_idempotent_replay_and_failed_retry_preserve_original_receipt(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    request = AgentRequest(content="继续灯会项目", request_key="legacy-key")
    source = await accept_turn(world, thread.id, request, model=ScriptedModel())
    await _store_legacy_request(world, source.turn_id, request)
    assert await world.service.replay(thread.id, request) == source
    assert await world.service.accept(thread.id, request, model=ScriptedModel()) == (source, False)
    with pytest.raises(ConflictError):
        updated = request.model_copy(update={"content": "改成别的需求"})
        await world.service.replay(thread.id, updated)

    error = ValidationAppError(
        "failed before responding", details={"code": "DIRECTOR_AGENT_MODEL_FAILED"},
    )
    failed = await execute(world, source, model=ScriptedModel(error))
    fresh, created = await world.service.retry_failed(
        source.turn_id, expected_revision=failed.version, request_key="legacy-retry",
        model=ScriptedModel(),
    )
    assert created and fresh.turn_id != source.turn_id
    async with world.factory() as session:
        old = await session.get(DirectorTurn, source.turn_id)
        new = await session.get(DirectorTurn, fresh.turn_id)
        assert old.request_summary["limits"]["model_calls"] == 6
        assert "model_calls" not in new.request_summary["limits"]


async def test_legacy_deferred_turn_can_be_adopted(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    predecessor = await accept_turn(world, thread.id, AgentRequest(
        content="查阅灯会", request_key="legacy-predecessor",
    ), model=ScriptedModel())
    request = AgentRequest(
        content="继续查阅", request_key="legacy-deferred", intent="supplement",
        predecessor_turn_id=predecessor.turn_id,
    )
    deferred = await accept_turn(world, thread.id, request, model=ScriptedModel())
    await _store_legacy_request(world, deferred.turn_id, request)
    await execute(world, predecessor, model=ScriptedModel(AgentModelResponse(text="已查阅。")))

    final_response = AgentModelResponse(text="完成。")
    continued = await execute(world, deferred, model=ScriptedModel(final_response))
    assert continued.status == "completed"
    assert continued.execution_started_at is not None
