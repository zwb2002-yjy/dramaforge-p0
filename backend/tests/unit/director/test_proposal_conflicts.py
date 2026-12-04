import pytest
from app.access.models import Project
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world


@pytest.mark.parametrize("changes_target", [False, True])
async def test_only_changes_to_the_proposed_shot_stop_the_turn(agent_world, changes_target):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())

    async with world.factory() as session:
        target = await session.get(Shot, world.shot_id)
        second = Shot(
            project_id=target.project_id, scene_id=target.scene_id, shot_number=99,
            visual_description="旁支镜头", image_prompt="原始提示词",
        )
        session.add(second)
        await session.flush()
        second_id, second_version, target_version = second.id, second.version, target.version
        await session.commit()

    class ProposeAfterEdit(ScriptedModel):
        async def generate(self, **kwargs):
            response = await super().generate(**kwargs)
            async with world.factory() as session:
                target_id = world.shot_id if changes_target else second_id
                edited = await session.get(Shot, target_id)
                edited.version += 1
                edited.visual_description = "用户调整了镜头。"
                project = await session.get(Project, world.service.project_id)
                project.audience = "调整后的项目备注。"
                project.version += 1
                await session.commit()
            return response

    model = ProposeAfterEdit(AgentModelResponse(tool_calls=[AgentToolCall(
        name="shot_prompt_propose", call_id="proposal", arguments={
            "shot_id": str(world.shot_id), "expected_version": target_version,
            "image_prompt": "保留青石桥的透视。", "rationale": "与分镜意图保持一致。",
        },
    )]))
    result = await submit(
        world, thread.id,
        AgentRequest(
            content="为原镜头提出图像提示词。", request_key="propose-after-edit",
            expected_versions={f"shot:{world.shot_id}": target_version,
                               f"shot:{second_id}": second_version},
        ),
        model=model,
    )

    assert len(model.calls) == 1
    if changes_target:
        assert result.status == "stale" and result.stop_reason == "proposal_target_changed"
        assert result.retry_candidate and result.proposal_ids == []
    else:
        assert result.status == "completed" and result.proposal_ids


async def test_tool_limit_persists_the_summary_and_next_step(agent_world):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    model = ScriptedModel(AgentModelResponse(
        text="我们可以从项目概况继续。",
        tool_calls=[AgentToolCall(name="project_get", call_id=key, arguments={})
                    for key in ("first", "second")],
    ))
    result = await submit(
        world, thread.id,
        AgentRequest(content="先核对项目。", request_key="limited", limits={"tool_calls": 1}),
        model=model,
    )
    assert result.status == "completed" and result.stop_reason == "tool_call_limit"
    assert result.assistant_message_id and result.next_step
    reopened = world.service.result(await world.service.read_turn(result.turn_id))
    assert reopened.assistant_message_id == result.assistant_message_id
    assert reopened.next_step == result.next_step
