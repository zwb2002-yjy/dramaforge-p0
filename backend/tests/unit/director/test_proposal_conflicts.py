import pytest
from app.access.models import Project, User
from app.assets.models import Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.turn_service import DirectorTurnService
from app.workbench.shot_service import ShotDesignService
from tests.unit.test_director_agent_service import ScriptedModel, execute, submit
from tests.unit.test_director_agent_service import agent_world as agent_world


@pytest.mark.parametrize("changes_target", [False, True])
async def test_only_changes_to_the_proposed_shot_stop_the_turn(agent_world, changes_target):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate(
        scope_type="shot", scope_entity_id=world.shot_id,
    ))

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
            if any(call.name == "shot_prompt_propose" for call in response.tool_calls):
                async with world.factory() as session:
                    target_id = world.shot_id if changes_target else second_id
                    project = await session.get(Project, world.service.project_id)
                    actor = await session.get(User, world.service.actor_id)
                    await ShotDesignService(
                        session, save_effects_factory=DirectorTurnService,
                    ).update_shot_design(
                        project_id=project.id, shot_id=target_id, actor=actor,
                        expected_version=target_version if changes_target else second_version,
                        image_prompt="用户调整了镜头。",
                    )
                    project.audience = "调整后的项目备注。"
                    project.version += 1
                    await session.commit()
            return response

    model = ProposeAfterEdit(
        AgentModelResponse(tool_calls=[AgentToolCall(
            name="shot_get", call_id="read-proposed-shot",
            arguments={"shot_id": str(world.shot_id)},
        )]),
        AgentModelResponse(tool_calls=[AgentToolCall(
            name="shot_prompt_propose", call_id="proposal", arguments={"shots": [{
                "shot_id": str(world.shot_id),
                "expected_version": target_version,
                "image_prompt": "保留青石桥的透视。",
                "rationale": "与分镜意图保持一致。",
            }]},
        )]),
    )
    result = await submit(
        world, thread.id,
        AgentRequest(
            content="为原镜头提出图像提示词。", request_key="propose-after-edit",
            expected_versions={f"shot:{world.shot_id}": target_version,
                               f"shot:{second_id}": second_version},
        ),
        model=model,
    )

    assert len(model.calls) == 2
    if changes_target:
        assert result.status == "stale" and result.stop_reason == "proposal_target_changed"
        assert result.retry_candidate and result.proposal_ids == []
        fresh_model = ScriptedModel(
            AgentModelResponse(tool_calls=[AgentToolCall(
                name="shot_get", call_id="read-current-shot",
                arguments={"shot_id": str(world.shot_id)},
            )]),
            AgentModelResponse(tool_calls=[AgentToolCall(
                name="shot_prompt_propose", call_id="new-proposal", arguments={"shots": [{
                    "shot_id": str(world.shot_id),
                    "expected_version": target_version + 1,
                    "image_prompt": "按修订后的分镜保留青石桥。",
                    "rationale": "采用更新后的场景构图。",
                }]},
            )]),
        )
        replacement, created = await world.service.retry_failed(
            result.turn_id, expected_revision=result.version, request_key="propose-current",
            model=fresh_model,
        )
        assert created and replacement.turn_id != result.turn_id
        regenerated = await execute(world, replacement, model=fresh_model)
        assert regenerated.status == "completed" and regenerated.proposal_ids
    else:
        assert result.status == "completed" and result.proposal_ids