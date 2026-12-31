"""Ordinary chat can build an explicitly independent cut without overwriting a manual edit."""

import json
import subprocess
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

import pytest
from app.access.models import Project, User
from app.assets.models import Scene, ScriptDocument, Shot
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.delivery.models import Export
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key
from app.director.master_run_film_scope import MasterRunFilmScope
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.editing.adapter import EditingAdapter
from app.editing.models import EditSession
from app.editing.timeline_schema import timeline_hash
from app.execution.models import GraphNode, NodeRun, ProviderOperation
from app.production.edit_session_render import (
    create_edit_session_render,
    execute_edit_session_render,
)
from app.production.film_port import FilmProduction
from app.production.final_film import execute_final_film_node_run
from app.production.session_exports import SessionExports
from app.shared.errors import ConflictError, ValidationAppError
from app.storage.minio_store import reset_object_store_for_tests
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_node_run_dispatch
from app.workers.render_context import resolve_manual_render_context
from sqlalchemy import func, select
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_director_formal_film_reuse import _SCRIPT, _formal


@pytest.mark.parametrize(
    "mode", ["explicit", "no_selection", "stale_before_apply", "stale_in_worker"],
)
async def test_natural_director_forks_legacy_saved_edit(
    agent_world, mode, tmp_path, monkeypatch,
):
    monkeypatch.setattr(
        "app.production.timeline_renderer.get_settings",
        lambda: SimpleNamespace(app_env="production"),
    )
    store = reset_object_store_for_tests()
    source = tmp_path / "old.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=160x96:r=24:d=5", "-threads", "1", "-c:v", "libx264", str(source),
    ], check=True, timeout=30)
    media = await store.put_file(
        object_key="old-visual.mp4", path=source, mime_type="video/mp4",
    )
    world = replace(agent_world, service=DirectorAgentService(
        agent_world.factory, actor_id=agent_world.service.actor_id,
        workspace_id=agent_world.service.workspace_id, project_id=agent_world.service.project_id,
        film_production_factory=FilmProduction,
    ))
    async with world.factory() as db:
        project = await db.get(Project, world.service.project_id)
        actor = await db.get(User, world.service.actor_id)
        shot = await db.get(Shot, world.shot_id)
        episode_id = (await db.get(Scene, shot.scene_id)).episode_id
        project.work_type, project.planned_episode_count = "single_comic", 1
        db.add(ScriptDocument(
            project_id=project.id, imported_by=actor.id, filename="bridge.md",
            raw_text=_SCRIPT, content_hash=sha256(_SCRIPT.encode()).hexdigest(),
        ))
        video, _, _ = await _formal(
            db, actor, project, shot, keyframe=False, hash_seed="a", stored=media,
        )
        adapter = EditingAdapter(db)
        old = await adapter.create_session(
            project_id=project.id, user_id=actor.id, name="人工旧版本", episode_id=episode_id,
        )
        old = await adapter.save_timeline(
            project_id=project.id, session_id=old.id, expected_session_version=old.version,
            timeline={"clips": [{
                "id": "old-clip", "order": 1, "shot_id": str(shot.id),
                "artifact_id": str(video.id), "duration_seconds": 2,
                "subtitle": "Old cut.", "audio_id": None,
            }], "metadata": {}},
        )
        old_id, old_version, old_hash = old.id, old.version, timeline_hash(old.timeline)
        export, _ = await SessionExports(db).create_session_export(
            project_id=project.id, session_id=old_id, requested_by=actor.id, format="mp4",
        )
        old_run = await create_edit_session_render(
            db, project_id=project.id, session_id=old_id, export_id=export.id,
            actor_id=actor.id, resolve_context=resolve_manual_render_context,
        )
        old_node = await db.get(GraphNode, old_run.graph_node_id)
        await db.commit()
        await execute_edit_session_render(db, run=old_run, node=old_node, obj_store=store)
        await db.commit()
        old_export_id = export.id
        export = await db.get(Export, old_export_id, populate_existing=True)
        frozen_export = (export.result_artifact_id, export.timeline_version, export.timeline_hash)
        assert export.status == "completed" and frozen_export[0]
        prior_media = await db.scalar(select(func.count()).select_from(ProviderOperation))
        old_scope = {
            "edit_session_id": str(old_id), "timeline_version": old_version,
            "timeline_hash": old_hash,
        }

    class Model(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="discover-edit", name="episode_get", arguments={"episode_number": 1},
                )])
            observed = json.loads(kwargs["messages"][-1].content)
            if len(self.calls) == 2:
                assert observed["ok"], observed
                [choice] = observed["data"]["film_edits"]
                assert choice["basis"] == old_scope
                assert choice["name"] == "人工旧版本"
                self.basis = choice["basis"]
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    call_id="read-visual", name="shot_get",
                    arguments={"shot_id": str(world.shot_id)},
                )])
            if len(self.calls) > 3:
                return AgentModelResponse(text="不能覆盖之前的剪辑，请选择原版本。")
            assert observed["ok"], observed
            return AgentModelResponse(tool_calls=[AgentToolCall(
                call_id="fork-cut", name="project_delivery_plan_propose", arguments={
                    "max_provider_calls": 0,
                    "saved_film": {
                        "title": "新审片版", "audio_mode": "subtitle_only", "episodes": [{
                            "episode_number": 1,
                            **({"fork_edit_from": self.basis} if mode != "no_selection" else {}),
                            "clips": [{
                                "scene_number": 1, "shot_number": 1,
                                "expected_version": observed["data"]["version"],
                                "visual": "reuse_video", "subtitle": "A separate cut.",
                                "duration_seconds": 1,
                            }],
                        }],
                    },
                },
            )])

    thread = await world.service.open_thread(AgentThreadCreate())
    turn = await submit(world, thread.id, AgentRequest(
        intent="director", request_key="new-cut-from-existing",
        content=("保留人工旧版本，另建一版，只用现有视频，改字幕，不配音。"
                 if mode != "no_selection" else "重新做一版带字幕的视频。"),
    ), model=Model())
    async with world.factory() as db:
        plans = list(await db.scalars(select(DirectorMasterRunPlan)))
        assert await db.scalar(select(func.count()).select_from(EditSession)) == 1
        if mode == "no_selection":
            assert not plans
            assert (await db.scalar(select(func.count()).select_from(ProviderOperation))
                    == prior_media)
            return
        [plan] = plans
        assert turn.status == "completed" and plan.id is not None
        run = await db.get(DirectorMasterRun, plan.master_run_id)
        assert run.current_plan_id is None
        project = await db.get(Project, world.service.project_id)
        actor = await db.get(User, world.service.actor_id)
        production = FilmProduction(db)
        planner = MasterRunService(db, actor=actor, project=project, film_production=production)
        preview = await planner.complete_film_preview(plan)
        assert preview.episodes[0].fork_edit_from.model_dump(mode="json") == old_scope
        assert preview.episodes[0].changes.editing == "create"
        old = await db.get(EditSession, old_id)
        assert old.version == old_version and timeline_hash(old.timeline) == old_hash

        if mode == "stale_before_apply":
            old.version += 1
            await db.flush()
            assert "edit_fork_changed" in (await planner.complete_film_preview(
                plan,
            )).input_stale_reasons
        item = await db.get(DirectorProposalItem, plan.decision_ref)
        applied = await ProposalService(db, actor=actor, film_production=production).partial_apply(
            project=project, proposal_id=item.proposal_id,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=item.id, decision="accepted",
            )]),
        )
        if mode == "stale_before_apply":
            assert applied.failed and not applied.accepted
            assert await db.scalar(select(func.count()).select_from(EditSession)) == 1
            return
        assert not applied.failed
        flows = planner._flows()
        instances = {row.flow_key: row for row in await flows.list_for_run(run.id)}
        cut = instances[film_episode_key(1)]

        async def advance(instance):
            await _advance_complete_film(
                db, actor=actor, project=project, service=flows, instance=instance,
                execute_step=execute_complete_film_step, film_production=production,
            )
            await db.commit()

        for instance in (instances[STORY_FLOW_KEY], cut, cut):
            await advance(instance)
        receipts = await flows.complete_film_receipts(cut.id)
        saved = await db.get(EditSession, UUID(receipts["save_edit"]["edit_session_id"]))
        assert saved.id != old_id and saved.episode_id == episode_id
        assert saved.timeline["clips"][0]["subtitle"] == "A separate cut."
        assert old.version == old_version and timeline_hash(old.timeline) == old_hash
        assert receipts["save_edit"]["fork_edit_from"] == old_scope
        # Later revisions identify the independently saved cut even if two
        # sessions exist for the episode. A receipt targeting the original
        # edit is never admitted as the new cut.
        scope = MasterRunFilmScope(
            db, actor=actor, project=project, film_production=production, run_production=None,
        )
        story = plan.plan_data["carried_receipts"][STORY_FLOW_KEY]["apply_story"]["episodes"]["1"]
        fork = preview.episodes[0].fork_edit_from
        await scope._check_film_episode(story, receipts["save_edit"], fork_edit_from=fork)
        with pytest.raises(ValidationAppError):
            await scope._check_film_episode(story, old_scope, fork_edit_from=fork)
        node = await db.get(NodeRun, UUID(receipts["queue_export"]["node_run_id"]))
        graph_node = await db.get(GraphNode, node.graph_node_id)
        assert await db.scalar(select(func.count()).select_from(ProviderOperation)) == prior_media

        node.status = "running"
        if mode == "stale_in_worker":
            old.version += 1
        await db.commit()
        if mode == "stale_in_worker":
            with pytest.raises(ConflictError) as denied:
                await execute_final_film_node_run(
                    db, node=graph_node, run=node, obj_store=store,
                    before_planned_dispatch=require_node_run_dispatch,
                )
            assert denied.value.details["code"] == "FILM_EDIT_FORK_STALE"
            assert (await db.scalar(select(func.count()).select_from(ProviderOperation))
                    == prior_media)
        else:
            await execute_final_film_node_run(
                db, node=graph_node, run=node, obj_store=store,
                before_planned_dispatch=require_node_run_dispatch,
            )
            await advance(cut)
            assert (await flows.complete_film_receipts(cut.id))["deliver"]["export_id"]
            assert (await db.scalar(select(func.count()).select_from(ProviderOperation))
                    == prior_media + 1)
        previous = await db.get(Export, old_export_id, populate_existing=True)
        assert previous.status == "completed"
        assert (previous.result_artifact_id, previous.timeline_version, previous.timeline_hash) == (
            frozen_export
        )
