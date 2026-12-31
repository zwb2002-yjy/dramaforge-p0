"""Ordinary chat compiles the current saved film through one confirmation."""

import json
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from app.access.models import Project, User
from app.assets.models import ScriptDocument, Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.complete_film_plan import STORY_FLOW_KEY
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.editing.models import EditSession
from app.execution.models import NodeRun, ProviderOperation
from app.production.film_port import FilmProduction
from app.workers.complete_film import execute_complete_film_step
from sqlalchemy import func, select
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_director_formal_film_reuse import _SCRIPT, _formal


async def test_ordinary_chat_compiles_saved_story_and_reuses_formal_video(agent_world):
    world = agent_world
    world = replace(
        world, service=DirectorAgentService(
            world.factory, actor_id=world.service.actor_id,
            workspace_id=world.service.workspace_id, project_id=world.service.project_id,
            film_production_factory=FilmProduction,
        ),
    )
    async with world.factory() as db:
        project = await db.get(Project, world.service.project_id)
        owner = await db.get(User, world.service.actor_id)
        shot = await db.get(Shot, world.shot_id)
        project.work_type, project.planned_episode_count = "single_comic", 1
        original = _SCRIPT + "\n"
        document = ScriptDocument(
            project_id=project.id, imported_by=owner.id, filename="saved.md",
            raw_text=original, content_hash=sha256(original.encode()).hexdigest(),
        )
        db.add(document)
        await _formal(db, owner, project, shot, keyframe=True, hash_seed="a")
        video, _, _ = await _formal(
            db, owner, project, shot, keyframe=False, hash_seed="b",
        )
        await db.flush()
        original_runs = await db.scalar(select(func.count()).select_from(NodeRun))
        original_operations = await db.scalar(select(func.count()).select_from(ProviderOperation))
        document_id, video_id = document.id, video.id
        await db.commit()

    class Model(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    name="shot_get", call_id="read-current-shot",
                    arguments={"shot_id": str(world.shot_id)},
                )])
            receipt = json.loads(kwargs["messages"][-1].content)
            assert receipt["ok"], receipt
            data = receipt["data"]
            return AgentModelResponse(tool_calls=[AgentToolCall(
                name="project_delivery_plan_propose", call_id="compile-saved-film",
                arguments={
                    "max_provider_calls": 0,
                    "saved_film": {
                        "title": "Bridge", "audio_mode": "subtitle_only",
                        "episodes": [{
                            "episode_number": 1, "clips": [{
                                "scene_number": 1, "shot_number": 1,
                                "expected_version": data["version"],
                                "visual": "reuse_video", "subtitle": "Keep this bridge.",
                                "duration_seconds": 2,
                            }],
                        }],
                    },
                },
            )])

    thread = await world.service.open_thread(AgentThreadCreate())
    result = await submit(
        world, thread.id, AgentRequest(
            request_key="natural-saved-film", intent="director",
            content="把已有正式视频做成带字幕的审片版，不重做、不配音。",
        ), model=Model(),
    )
    assert result.status == "completed" and result.master_run_id is not None
    async with world.factory() as db:
        run = await db.get(DirectorMasterRun, result.master_run_id)
        plan = await db.scalar(select(DirectorMasterRunPlan).where(
            DirectorMasterRunPlan.master_run_id == run.id,
        ))
        assert plan is not None and run.current_plan_id is None
        assert await db.scalar(select(func.count()).select_from(DirectorBusinessFlowInstance)) == 0
        assert await db.scalar(select(func.count()).select_from(EditSession)) == 0
        assert await db.scalar(select(func.count()).select_from(NodeRun)) == original_runs
        project = await db.get(Project, world.service.project_id)
        owner = await db.get(User, world.service.actor_id)
        production = FilmProduction(db)
        preview = await MasterRunService(
            db, actor=owner, project=project, film_production=production,
        ).complete_film_preview(plan)
        assert preview.max_provider_calls == 0
        assert [item.artifact_id for item in preview.episodes[0].source_facts] == [video_id]
        story = plan.plan_data["carried_receipts"][STORY_FLOW_KEY]["apply_story"]["episodes"]["1"]
        assert story["script_document_id"] == str(document_id)
        assert story["story_hash"] == sha256((_SCRIPT + "\n").encode()).hexdigest()
        item = await db.get(DirectorProposalItem, plan.decision_ref)
        approved = await ProposalService(
            db, actor=owner, film_production=production,
        ).partial_apply(
            project=project, proposal_id=item.proposal_id,
            apply_input=PartialApplyInput(decisions=[
                ProposalDecision(item_id=item.id, decision="accepted"),
            ]),
        )
        assert not approved.failed and run.current_plan_id == plan.id
        saved = await execute_complete_film_step(
            db, actor=owner, project=project, plan=plan, control_epoch=run.control_epoch,
            step_key="save_edit", episode_number=1, generation_key=None,
            receipts={"apply_story": story}, command_key="save-compiled-film",
        )
        queued = await execute_complete_film_step(
            db, actor=owner, project=project, plan=plan, control_epoch=run.control_epoch,
            step_key="queue_export", episode_number=1, generation_key=None,
            receipts={"apply_story": story, "save_edit": saved}, command_key="export-compiled-film",
        )
        node = await db.get(NodeRun, UUID(queued["node_run_id"]))
        assert str(video_id) in node.input_snapshot["source_hashes"]
        assert await db.scalar(select(func.count()).select_from(NodeRun)) == original_runs + 1
        assert (
            await db.scalar(select(func.count()).select_from(ProviderOperation))
            == original_operations
        )
