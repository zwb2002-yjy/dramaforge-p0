"""Read approved previous-episode facts through the normal Director discussion."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User
from app.access.projects import ProjectService
from app.assets.models import Asset, Episode, ScriptDocument
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.agent_tools import ToolContext, ToolRegistry
from app.director.assistant_models import DirectorToolCall
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.proposal_bridge import ProposalBridge
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_cast_setup import STORY_CAST_EVENT, STORY_CAST_TOOL, StoryCastReceipt
from app.events.models import EventLog
from app.execution.models import NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.shared.errors import NotFoundError
from sqlalchemy import func, select
from tests.unit.test_director_agent_service import (
    ScriptedModel,
    _memory_reply,
    _note,
    _visible_memory,
    submit,
)
from tests.unit.test_director_agent_service import agent_world as agent_world

NAME = "小舟"
PRIOR_END = "第一集结尾，小舟先落下西闸，东岸灯笼仍亮着。"
LINE = "西闸按约落锁。"
GLOBAL = "全片不要苦情结尾"
LOCAL = "本集只听脚步声"
OPTIONS = ["保留全片不苦情", "仅第二集破例"]
STORY = (
    f"# Episode 1 - 西闸落锁\n{PRIOR_END}\n"
    "## Scene 1 - 石桥 / night\n### Shot 1 - wide\n"
    f"Visual: 小舟拉下西闸。\nDialogue: {LINE}\nDuration: 2\n\n"
    "# Episode 2 - 东岸灯影\n小舟到东岸等巡夜人。\n"
    "## Scene 1 - 东岸 / night\n### Shot 1 - wide\n"
    "Visual: 东岸灯笼照着石桥。\nDialogue: 我在东岸等人。\nDuration: 2"
)


def call(name, arguments):
    return AgentModelResponse(tool_calls=[
        AgentToolCall(call_id=name, name=name, arguments=arguments),
    ])


async def _approve_story(base):
    async with base.factory.begin() as session:
        actor = await session.get(User, base.service.actor_id)
        project = await session.get(Project, base.other_project_id)
        assert actor is not None and project is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        await ProjectService(session).update_project(
            project_id=project.id, actor=actor, expected_version=project.version,
            updates={"work_type": "serial_comic", "planned_episode_count": 2},
        )
    world = replace(base, service=DirectorAgentService(
        base.factory, actor_id=base.service.actor_id, workspace_id=base.service.workspace_id,
        project_id=base.other_project_id, run_production_factory=ProductionRunFacts,
    ))
    thread = await world.service.open_thread(AgentThreadCreate())
    cast = {
        "roles": [{"kind": "new", "key": "zhou", "name": NAME, "description": "守桥人"}],
        "lines": [{
            "episode_number": index, "scene_number": 1, "shot_number": 1, "role_key": "zhou",
            "dialogue": line, "screen_role": "primary",
        } for index, line in ((1, LINE), (2, "我在东岸等人。"))],
    }
    result = await submit(world, thread.id, AgentRequest(
        content="先拟两集虚构故事及角色，不开拍。",
        intent="create_goal", request_key="propose-serial-story-and-cast",
    ), model=ScriptedModel(call(STORY_CAST_TOOL, {"story_markdown": STORY, "cast": cast})))
    assert result.status == "completed" and result.master_run_id is not None
    [proposal_id] = result.proposal_ids
    async with world.factory.begin() as session:
        actor = await session.get(User, world.service.actor_id)
        project = await session.get(Project, world.service.project_id)
        assert actor is not None and project is not None
        await select_access_scope(
            session, user_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
        )
        items = list(await session.scalars(select(DirectorProposalItem).where(
            DirectorProposalItem.proposal_id == proposal_id,
        )))
        assert items
        accepted = await ProposalService(session, actor=actor).partial_apply(
            project=project, proposal_id=proposal_id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item.id, decision="accepted") for item in items
            ]),
        )
        assert set(accepted.accepted) == {item.id for item in items}
        event = (await session.scalars(select(EventLog).where(
            EventLog.project_id == project.id, EventLog.event_type == STORY_CAST_EVENT,
        ))).one()
        cast_read = StoryCastReceipt.model_validate(event.payload)
        episodes = list(await session.scalars(select(Episode).where(
            Episode.project_id == project.id,
        ).order_by(Episode.episode_number)))
        assert [ep.episode_number for ep in episodes] == [1, 2]
        goal = await session.get(DirectorMasterRun, result.master_run_id)
        assert goal is not None and goal.current_plan_id is None
    return world, thread, result.master_run_id, episodes, cast_read


class ReadPreviousEpisode(ScriptedModel):
    def __init__(self, previous, exact_speaker, *, verify_memory):
        super().__init__()
        self.previous = previous
        self.exact_speaker = exact_speaker
        self.verify_memory = verify_memory
        self.errors = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        try:
            return self.reply(kwargs)
        except (AssertionError, KeyError, ValueError) as exc:
            self.errors.append(str(exc))
            raise

    def reply(self, payload):
        assert not any(
            item["function"]["name"].endswith("_propose") for item in payload["tools"]
        )
        messages = payload["messages"]
        assert all(LOCAL not in message.content for message in messages)
        if self.verify_memory:
            assert [(note["scope_type"], note["quotes"]) for note in (
                _visible_memory(self)["items"]
            )] == [("project", [GLOBAL])]
        tool_data = {
            message.tool_call_id: json.loads(message.content)
            for message in messages if message.role == "tool"
        }
        if "episode_get" not in tool_data:
            assert "episode_get" in {item["function"]["name"] for item in payload["tools"]}
            return call("episode_get", {"episode_number": 1})
        ep = tool_data["episode_get"]
        assert ep["ok"], ep
        plot = ep["data"]
        assert plot["episode_number"] == 1 and PRIOR_END in plot["synopsis"]
        assert plot["id"] == str(self.previous.id) and plot["version"] == self.previous.version
        assert ep["observed_versions"][f"episode:{self.previous.id}"] == self.previous.version
        if "scenes_list" not in tool_data:
            return call("scenes_list", {"limit": 4})
        scenes = tool_data["scenes_list"]
        assert scenes["ok"], scenes
        [scene] = [item for item in scenes["data"]["items"] if item["episode_id"] == plot["id"]]
        if "shots_list" not in tool_data:
            return call("shots_list", {"scene_id": scene["id"], "limit": 4})
        shots = tool_data["shots_list"]
        assert shots["ok"], shots
        [shot] = shots["data"]["items"]
        if "shot_get" not in tool_data:
            return call("shot_get", {"shot_id": shot["id"]})
        line = tool_data["shot_get"]
        assert line["ok"] and line["data"]["dialogue"] == LINE
        speaker = line["data"]["saved_dialogue_speaker"]
        assert speaker == self.exact_speaker
        return AgentModelResponse(text=json.dumps({
            "protocol": "dramaforge_reply_v1",
            "answer": f"{plot['synopsis']}说话人是{speaker['display_name']}。"
                      "第二集的苦情结尾与全片规则冲突。你想保留规则，还是只在本集破例？",
            "question": {"options": OPTIONS},
        }, ensure_ascii=False))


@pytest.mark.parametrize("case", ["continuity", "episode-version-changed", "speaker-retracted"])
async def test_ordinary_serial_discussion_reads_approved_episode_without_authorizing_changes(
    agent_world, monkeypatch, case,
):
    world, thread, goal, (first, second), cast = await _approve_story(agent_world)
    if case == "continuity":
        for key, text, scope, context in (
            ("whole-film", GLOBAL, "project", None),
            ("first-episode", LOCAL, "episode", {"episode_id": first.id}),
        ):
            remembered = await submit(world, thread.id, AgentRequest(
                content=text, request_key=key, memory_scope=scope, ui_context=context,
            ), model=ScriptedModel(_memory_reply(
                "记住了。", [_note("constraint", "current_user", text)],
            )))
            assert remembered.memory_status == "updated"
    speaker = cast.roles["zhou"]
    started_tool = "episode_get" if case == "episode-version-changed" else "shot_get"
    if case != "continuity":
        original = ProposalBridge.tool_step

        async def change_after_receipt(self, context, lease, tool, step):
            result = await original(self, context, lease, tool, step)
            if tool.name == started_tool:
                assert result["ok"] and result["data"]
                async with world.factory.begin() as session:
                    if case == "episode-version-changed":
                        episode = await session.get(Episode, first.id)
                        assert episode is not None and PRIOR_END in episode.synopsis
                        episode.synopsis = "用户已经保存了另一版第一集结尾。"
                        episode.version += 1
                    else:
                        asset = await session.get(Asset, speaker.asset_id)
                        assert asset is not None and asset.allow_ai
                        asset.allow_ai = False
            return result

        monkeypatch.setattr(ProposalBridge, "tool_step", change_after_receipt)

    model = ReadPreviousEpisode(first, speaker.model_dump(mode="json"), verify_memory=(
        case == "continuity"
    ))
    result = await submit(world, thread.id, AgentRequest(
        content="接第二集前先核对上一集怎么收尾、谁说的话。第二集改成苦情结尾可以吗？",
        request_key="discuss-second-episode", intent="continue_goal", purpose="discussion",
        master_run_id=goal, ui_context={"episode_id": second.id},
    ), model=model)
    assert not result.proposal_ids and result.plan_id is None
    if case == "continuity":
        assert result.status == "completed", (result.stop_reason, model.errors)
        assert len(model.calls) == 5 and result.memory_status != "updated"
        visible = await world.service.read_thread(thread.id)
        answer = visible["messages"][-1]
        assert list(answer["question"].options) == OPTIONS
        assert PRIOR_END in answer["content"] and NAME in answer["content"]
        assert LOCAL not in answer["content"]
    else:
        assert (result.status, result.stop_reason) == ("stale", "context_stale"), model.errors
        assert len(model.calls) == (1 if case == "episode-version-changed" else 4)
        withheld = PRIOR_END if case == "episode-version-changed" else str(speaker.asset_version_id)
        assert all(withheld not in message.content
                   for payload in model.calls for message in payload["messages"])

    async with world.factory() as session:
        reads = list(await session.scalars(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == result.turn_id,
        ).order_by(DirectorToolCall.step)))
        assert reads[0].tool_name == "episode_get" and reads[0].result["ok"]
        assert reads[-1].tool_name == ("episode_get" if case == "episode-version-changed"
                                       else "shot_get")
        for entity in (DirectorMasterRunPlan, NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0
        assert await session.scalar(select(func.count(ScriptDocument.id)).where(
            ScriptDocument.project_id == world.service.project_id,
        )) == 1
        assert await session.scalar(select(func.count(EventLog.id)).where(
            EventLog.project_id == world.service.project_id,
            EventLog.event_type == STORY_CAST_EVENT,
        )) == 1
        if case == "continuity":
            old = await session.get(Episode, first.id)
            assert old is not None and old.version == first.version and PRIOR_END in old.synopsis


async def test_cross_project_episode_focus_is_refused_before_other_episode_reads(agent_world):
    world, thread, _, (first, _), _ = await _approve_story(agent_world)
    model = ScriptedModel(call("episode_get", {"episode_number": first.episode_number}))
    foreign = await agent_world.service.open_thread(AgentThreadCreate())
    with pytest.raises(NotFoundError):
        await agent_world.service.accept(foreign.id, AgentRequest(
            content="按别的项目中的第一集继续。",
            request_key="foreign-episode", ui_context={"episode_id": first.id},
        ), model=model)
    assert not model.calls and world.service.project_id != agent_world.service.project_id

    ordinary = ScriptedModel(
        call("episode_get", {"episode_number": 1}), AgentModelResponse(text="核对本项目第一集。"),
    )
    own = await submit(agent_world, foreign.id, AgentRequest(
        content="核对本项目第一集", request_key="same-number-this-project",
    ), model=ordinary)
    assert own.status == "completed" and len(ordinary.calls) == 2
    projected = json.loads(ordinary.calls[1]["messages"][-1].content)
    assert projected["ok"] and projected["data"]["episode_number"] == 1
    assert projected["data"]["id"] != str(first.id) and PRIOR_END not in str(projected)


def test_episode_continuity_does_not_reopen_frozen_revision_or_local_scopes():
    project = uuid4()
    context = ToolContext(
        actor_id=uuid4(), workspace_id=uuid4(), project_id=project,
        turn_id=uuid4(), thread_id=uuid4(), scope_type="project", scope_entity_id=project,
    )
    registry = ToolRegistry()
    ordinary = next(spec for spec in registry.specs(context) if spec.name == "episode_get")
    revision = context.model_copy(update={"goal_planning": True, "goal_revision": True})
    frozen = next(spec for spec in registry.specs(revision) if spec.name == "episode_get")
    assert set(ordinary.input_schema["properties"]) == {"episode_number"}
    assert set(frozen.input_schema["properties"]) == {"episode_id"}
    assert registry.frozen_specs(revision, [frozen.model_dump(mode="json")]) == (frozen,)
    for kind in ("scene", "shot", "story"):
        local = context.model_copy(update={"scope_type": kind, "scope_entity_id": uuid4()})
        assert registry.resolve("episode_get", local) is None
    with pytest.raises(ValueError):
        registry.frozen_specs(revision, [ordinary.model_dump(mode="json")])
