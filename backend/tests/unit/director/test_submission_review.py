import pytest
from app.contracts.agent import AgentModelResponse
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.invocation_models import DirectorInvocation
from app.director.invocations import InvocationService
from app.shared.errors import ConflictError
from app.workers import jobs
from sqlalchemy import select
from tests.unit.test_director_agent_service import ScriptedModel, execute, submit
from tests.unit.test_director_agent_service import agent_world as agent_world


async def test_worker_reconciles_an_indeterminate_call_when_its_original_receipt_arrives(
    agent_world, monkeypatch,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(TimeoutError())
    result = await submit(
        world, thread.id, AgentRequest(content="核对现有分镜。", request_key="lost"), model=model,
    )
    assert result.submission_check == "pending"

    monkeypatch.setattr(jobs, "get_session_factory", lambda: world.factory)
    await jobs.recover_interrupted_director_turns({})
    original = world.service.result(await world.service.read_turn(result.turn_id))
    assert original.submission_check == "unverifiable"
    async with world.factory() as session:
        invocation = await session.scalar(select(DirectorInvocation).where(
            DirectorInvocation.turn_id == result.turn_id,
        ))
        await InvocationService(session).complete(
            project_id=world.service.project_id,
            invocation_id=invocation.id,
            output=AgentModelResponse(text="原始请求迟到的回执。"),
            token_usage={},
        )
        await session.commit()

    await jobs.recover_interrupted_director_turns({})
    observed = world.service.result(await world.service.read_turn(result.turn_id))
    assert observed.submission_check == "verified"
    assert observed.status == "failed" and observed.transport_status == "unknown_submission"
    assert observed.assistant_message_id is None and len(model.calls) == 1


@pytest.mark.parametrize("stopped_midcall", [False, True])
async def test_only_explicit_confirmation_accepts_a_separate_indeterminate_request(
    agent_world, stopped_midcall,
):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    class InterruptedModel(ScriptedModel):
        async def generate(self, **kwargs):
            if stopped_midcall:
                turn = await world.service.read_turn(kwargs["turn_id"])
                await world.service.stop(
                    turn.id, expected_revision=turn.revision, request_key="stop-during-call",
                )
            return await super().generate(**kwargs)

    original_model = InterruptedModel(TimeoutError())
    original = await submit(
        world, thread.id, AgentRequest(content="核对资料。", request_key="first"),
        model=original_model,
    )
    assert original.status == ("cancelled" if stopped_midcall else "failed")
    assert original.submission_check == "pending" and original.retry_candidate
    new_model = ScriptedModel(AgentModelResponse(text="已开始新的核对。"))
    with pytest.raises(ConflictError) as refused:
        await world.service.retry_failed(
            original.turn_id, expected_revision=original.version, request_key="new",
            model=new_model,
        )
    assert refused.value.details["code"] == "DIRECTOR_AGENT_RETRY_CONFIRMATION_REQUIRED"
    replacement, created = await world.service.retry_failed(
        original.turn_id, expected_revision=original.version, request_key="new", model=new_model,
        confirm_unknown_submission=True,
    )
    assert created and replacement.turn_id != original.turn_id
    assert replacement.retry_of_turn_id == original.turn_id
    assert new_model.calls == []

    completed = await execute(world, replacement, model=new_model)
    assert completed.status == "completed" and len(new_model.calls) == 1
    assert len(original_model.calls) == 1
    unchanged = await world.service.read_turn(original.turn_id)
    assert unchanged.transport_status == "unknown_submission"
