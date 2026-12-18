"""Exercise sourced creative methods through ordinary Director admission and plan preview."""

from dataclasses import replace
from uuid import UUID

import pytest
from app.access.models import Project, User
from app.assets.models import AssetVersionReference, ScriptDocument
from app.assets.source_use import SourceUseService
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.assistant_models import DirectorToolCall
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_bridge import ProposalBridge
from app.director.proposal_models import DirectorProposalItem
from app.director.turn_models import DirectorTurn
from app.execution.models import NodeRun, ProviderOperation
from app.production.film_port import FilmProduction
from app.storage import minio_store
from sqlalchemy import func, select
from tests.fixtures.sourced_film_methods import (
    FACT,
    METHODS,
    PRIVATE,
    STILL,
    SUBTITLE,
    UNCERTAINTY,
    VISUAL,
    seed_sourced_film,
    sourced_film_step,
)
from tests.unit.test_director_agent_service import ScriptedModel, accept_turn, execute
from tests.unit.test_director_agent_service import agent_world as agent_world


@pytest.mark.parametrize("case", ["preview", "discussion", "reuse-denied", "reuse-withdrawn"])
async def test_sourced_film_methods_use_real_research_and_material_facts(
    agent_world, monkeypatch, case,
):
    base = agent_world
    world = replace(base, service=DirectorAgentService(
        base.factory, actor_id=base.service.actor_id, workspace_id=base.service.workspace_id,
        project_id=base.other_project_id, film_production_factory=FilmProduction,
    ))
    discussion = case == "discussion"
    allow_still = case != "reuse-denied"
    store = minio_store.InMemoryObjectStore()
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)

    async with world.factory.begin() as session:
        actor = await session.get(User, world.service.actor_id)
        project = await session.get(Project, world.service.project_id)
        assert actor is not None and project is not None
        fixture = await seed_sourced_film(session, actor, project, store, allow_still=allow_still)

    if case == "reuse-withdrawn":
        tool_step = ProposalBridge.tool_step

        async def withdraw_after_read(self, context, lease, call, step):
            receipt = await tool_step(self, context, lease, call, step)
            if call.name == "film_materials_list":
                assert receipt["ok"] and receipt["data"]["items"]
                async with world.factory.begin() as session:
                    actor = await session.get(User, world.service.actor_id)
                    project = await session.get(Project, world.service.project_id)
                    reference = await session.get(AssetVersionReference, UUID(
                        fixture["still"]["asset_version_reference_id"],
                    ))
                    assert actor is not None and project is not None and reference is not None
                    await SourceUseService(session, actor=actor, project=project).declare(
                        artifact_id=reference.artifact_id, state="revoked", allowed_uses=[],
                        statement="Withdraw the still after reading, before model projection.",
                        request_key="withdraw-sourced-film-still",
                    )
            return receipt

        monkeypatch.setattr(ProposalBridge, "tool_step", withdraw_after_read)

    fixture_errors = []

    class SourcedMethods(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            offers = {tool["function"]["name"] for tool in kwargs["tools"]}
            try:
                return sourced_film_step(
                    kwargs["messages"], offers, discussion=discussion, allow_still=allow_still,
                )
            except (AssertionError, KeyError, ValueError) as exc:
                fixture_errors.append(str(exc))
                raise

    model = SourcedMethods()
    thread = await world.service.open_thread(AgentThreadCreate())
    accepted = await accept_turn(world, thread.id, AgentRequest(
        content="只解释当前公告。" if discussion else "用这份公告和获准静图拟一个成片方案。",
        request_key=f"sourced-film-methods-{case}",
        intent="conversation" if discussion else "create_goal",
        research_ref=fixture["research"],
    ), model=model)
    async with world.factory() as session:
        turn = await session.get(DirectorTurn, accepted.turn_id)
        assert turn is not None
        methods = turn.intent_snapshot["skills"]["available_work_method_ids"]
        offered = {tool["name"] for tool in turn.intent_snapshot["tools"]}
        expected = {
            "creative_skill_list", "creative_skill_prepare", "creative_skill_run",
        }
        if not discussion:
            expected |= {"film_materials_list", "project_delivery_plan_propose"}
        assert (methods, offered) == ([METHODS[0]] if discussion else list(METHODS), expected)
    result = await execute(world, accepted, model=model)
    if case == "reuse-withdrawn":
        assert (result.status, result.stop_reason) == ("stale", "context_stale"), fixture_errors
        assert all(
            STILL not in message.content and fixture["still"]["asset_id"] not in message.content
            for call in model.calls for message in call["messages"]
        )
    else:
        assert result.status == "completed", (result.stop_reason, fixture_errors)
    assert len(model.calls) == {
        "preview": 4, "discussion": 2, "reuse-denied": 3, "reuse-withdrawn": 2,
    }[case]
    assert not any(PRIVATE in message.content for call in model.calls
                   for message in call["messages"])
    async with world.factory() as session:
        tools = list(await session.scalars(
            select(DirectorToolCall).where(DirectorToolCall.turn_id == result.turn_id)
            .order_by(DirectorToolCall.step)
        ))
        expected_tools = ["creative_skill_list"]
        if not discussion:
            expected_tools.append("film_materials_list")
        if case == "preview":
            expected_tools.extend(["creative_skill_run", "project_delivery_plan_propose"])
        assert [call.tool_name for call in tools] == expected_tools
        assert all(call.result["ok"] for call in tools)
        for entity in (ScriptDocument, DirectorBusinessFlowInstance, NodeRun, ProviderOperation):
            assert await session.scalar(select(func.count()).select_from(entity)) == 0
        if case != "preview":
            assert result.plan_id is None and result.proposal_ids == []
            assert await session.scalar(select(func.count(DirectorMasterRunPlan.id))) == 0
            return

        plan = await session.get(DirectorMasterRunPlan, result.plan_id)
        assert plan is not None
        run = await session.get(DirectorMasterRun, plan.master_run_id)
        item = await session.get(DirectorProposalItem, plan.decision_ref)
        assert run is not None and run.status == "planning" and run.current_plan_id is None
        assert item is not None and item.status == "pending"
        [origin] = plan.plan_data["source_basis"]["origins"]
        assert origin["turn_id"] == str(result.turn_id) and origin["kind"] == "research"
        [read] = plan.plan_data["source_basis"]["material_reads"]
        assert read["call_id"] == "film_materials_list"
        assert read["result_hash"] == tools[1].result["result_hash"]
        actor = await session.get(User, world.service.actor_id)
        project = await session.get(Project, world.service.project_id)
        assert actor is not None and project is not None
        preview = await MasterRunService(
            session, actor=actor, project=project, film_production=FilmProduction(session),
        ).complete_film_preview(plan)
        assert preview is not None and preview.new_provider_calls == 0
        [episode] = preview.episodes
        assert FACT in episode.story_markdown and UNCERTAINTY in episode.story_markdown
        assert VISUAL in episode.story_markdown
        [clip] = episode.clips
        source = clip.source.model_dump(mode="json", exclude_none=True)
        assert all(source[key] == value for key, value in fixture["still"].items())
        assert clip.duration_seconds == 3.25 and clip.subtitle == SUBTITLE
        assert episode.outputs == ("mp4", "srt")

    product = await world.service.read_skill_product(result.turn_id, "creative_skill_run")
    assert product.product.skill_ids == list(METHODS)
    assert product.product.observed_versions[f"project:{world.service.project_id}"] > 0
    assert product.product.output_hash == tools[2].result["data"]["output_hash"]
