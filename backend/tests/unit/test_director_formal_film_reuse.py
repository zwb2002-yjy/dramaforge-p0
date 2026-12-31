"""Director reuses independently selected visuals without an asset card or generation request."""

import json
import subprocess
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User
from app.assets.models import Asset, Episode, Scene, ScriptDocument, Shot
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.delivery.models import Export
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.business_flow_worker import _advance_complete_film
from app.director.complete_film_plan import (
    STORY_FLOW_KEY,
    CompleteFilmClip,
    CompleteFilmEpisodeInput,
    film_episode_key,
    freeze_timeline,
)
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.director.master_runs import MasterRunService
from app.director.proposal_models import DirectorProposalItem
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.editing.models import EditSession
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.production.film_port import FilmProduction
from app.production.final_film import execute_final_film_node_run
from app.production.formal_selection import set_formal_keyframe, set_formal_video
from app.production.private_edit_provenance import (
    approved_formal_reuse_grants,
    check_private_render_grants,
    private_grants,
)
from app.production.review_gate import record_human_decision
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.production_source_evidence import PRODUCTION_SOURCE_GRANTS
from app.storage.minio_store import reset_object_store_for_tests
from app.workers.complete_film import execute_complete_film_step
from app.workers.planned_dispatch import require_node_run_dispatch
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import func, select
from tests.fixtures.public_asset_seed import seed_generated_artifact_lineage
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world
from tests.unit.test_review_gate import _artifact, _env, _review_run

_SCRIPT = """# Episode 1 — Bridge
## Scene 1 — Bridge / day
### Shot 1 — wide
Visual: The documented stone bridge."""


async def _formal(
    session, actor, project, shot, *, keyframe, hash_seed, declared=True, stored=None,
):
    media = await _artifact(
        session, project_id=project.id, artifact_type="image" if keyframe else "video",
        hash_seed=hash_seed,
    )
    if not keyframe:
        media.duration_seconds = 5
    if stored is not None:
        media.content_hash, media.byte_size = stored.content_hash, stored.byte_size
        media.object_key, media.mime_type = stored.object_key, stored.mime_type
    if declared:
        producer = await _review_run(
            session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
            node_key="keyframe" if keyframe else "video", review_artifact_id=media.id,
        )
        media.produced_by_run_id = producer.id
    else:
        producer = await seed_generated_artifact_lineage(
            session, project=project, owner=actor, artifact=media, shot_id=shot.id,
        )
        operation = await session.scalar(select(ProviderOperation).where(
            ProviderOperation.node_run_id == producer.id,
        ))
        producer.input_snapshot = {
            **producer.input_snapshot, "stage": "image_keyframe" if keyframe else "video",
            "workbench_request_hash": "a" * 64,
            "plan_fingerprint": "b" * 64, PRODUCTION_SOURCE_GRANTS: [],
        }
        operation.request_summary = {**operation.request_summary, PRODUCTION_SOURCE_GRANTS: []}
    evidence = await _artifact(session, project_id=project.id, hash_seed=hash_seed.upper())
    review = await _review_run(
        session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
        node_key="identity_review" if keyframe else "video_drift_review",
        upstream_artifact_id=media.id, review_artifact_id=evidence.id,
    )
    verdict = await record_human_decision(
        session, project_id=project.id, shot_id=shot.id, artifact_id=media.id,
        review_node_run_id=review.id, review_kind="identity" if keyframe else "video_drift",
        decision="approved", reason="核对独立镜头的原素材。", actor_id=actor.id,
        shot_version=shot.version, request_key=uuid4().hex,
    )
    formal = set_formal_keyframe if keyframe else set_formal_video
    await formal(session, project_id=project.id, shot_id=shot.id, artifact_id=media.id)
    if declared:
        await SourceUseService(session, actor=actor, project=project).declare(
            artifact_id=media.id, allowed_uses=["creation", "export"],
            statement="只允许此项目本地制作、导出。", request_key=uuid4().hex,
        )
    await session.flush()
    return media, verdict, producer


def _source(shot, media, *, keyframe):
    return {
        "kind": "shot_formal_keyframe" if keyframe else "shot_formal",
        "shot_id": str(shot.id), "artifact_id": str(media.id),
    }


@pytest.mark.parametrize("after_queue", [None, "revoke", "lost_receipt"])
async def test_director_delivers_exact_formal_media(
    agent_world, after_queue, tmp_path, monkeypatch,
):
    monkeypatch.setattr(
        "app.production.timeline_renderer.get_settings",
        lambda: SimpleNamespace(app_env="production"),
    )
    store = reset_object_store_for_tests()
    image = BytesIO()
    Image.new("RGB", (160, 96), "blue").save(image, format="PNG")
    stored_frame = await store.put_bytes(
        object_key="original-formal-keyframe.png", data=image.getvalue(), mime_type="image/png",
    )
    video_path = tmp_path / "original.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=c=red:s=160x96:r=24:d=5", "-c:v", "libx264", "-threads", "1", str(video_path),
    ], check=True, timeout=30)
    stored_video = await store.put_file(
        object_key="original-formal-video.mp4", path=video_path, mime_type="video/mp4",
    )
    world = agent_world
    world = replace(world, service=DirectorAgentService(
        world.factory, actor_id=world.service.actor_id, workspace_id=world.service.workspace_id,
        project_id=world.service.project_id, film_production_factory=FilmProduction,
    ))
    async with world.factory() as db:
        project = await db.get(Project, world.service.project_id)
        actor = await db.get(User, world.service.actor_id)
        shot = await db.get(Shot, world.shot_id)
        project.work_type, project.planned_episode_count = "single_comic", 1
        db.add(ScriptDocument(
            project_id=project.id, imported_by=actor.id, filename="bridge.md",
            raw_text=_SCRIPT, content_hash=sha256(_SCRIPT.encode()).hexdigest(),
        ))
        frame, _, _ = await _formal(
            db, actor, project, shot, keyframe=True, hash_seed="a", stored=stored_frame,
        )
        video, _, _ = await _formal(
            db, actor, project, shot, keyframe=False, hash_seed="b", stored=stored_video,
        )
        expected = [_source(shot, video, keyframe=False), _source(shot, frame, keyframe=True)]
        original_runs = await db.scalar(select(func.count()).select_from(NodeRun))
        await db.commit()

    class Model(ScriptedModel):
        async def generate(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return AgentModelResponse(tool_calls=[AgentToolCall(
                    name="shot_get", call_id="read-current-shot",
                    arguments={"shot_id": str(world.shot_id)},
                )])
            observed = json.loads(kwargs["messages"][-1].content)
            assert observed["ok"], observed
            reused = observed["data"]["film_reuse"]
            assert [{key: value for key, value in item["source"].items() if value is not None}
                    for item in reused] == expected
            assert reused[0]["duration_seconds"] == 5
            return AgentModelResponse(tool_calls=[AgentToolCall(
                name="project_delivery_plan_propose", call_id="reuse-draft",
                arguments={"max_provider_calls": 0, "complete_film": {
                    "title": "桥", "episodes": [{
                        "episode_number": 1, "title": "桥", "story_markdown": _SCRIPT,
                        "clips": [{"source": item["source"], "duration_seconds": 2,
                                   "subtitle": "桥。"} for item in reused],
                    }],
                }},
            )])

    thread = await world.service.open_thread(AgentThreadCreate())
    result = await submit(world, thread.id, AgentRequest(
        request_key="formal-shots-only", intent="create_goal",
        content="保留这个正式镜头的视频和画面，做成短片和字幕，不重新生成。",
    ), model=Model())
    assert result.status == "completed" and result.master_run_id is not None
    async with world.factory() as db:
        run = await db.get(DirectorMasterRun, result.master_run_id)
        plan = await db.scalar(select(DirectorMasterRunPlan).where(
            DirectorMasterRunPlan.master_run_id == run.id,
        ))
        assert plan is not None and run.current_plan_id is None
        project = await db.get(Project, world.service.project_id)
        actor = await db.get(User, world.service.actor_id)
        production = FilmProduction(db)
        planner = MasterRunService(db, actor=actor, project=project, film_production=production)
        preview = await planner.complete_film_preview(plan)
        assert preview.max_provider_calls == 0
        assert [item.artifact_id for item in preview.episodes[0].source_facts] == [
            video.id, frame.id,
        ]
        assert await db.scalar(select(func.count()).select_from(EditSession)) == 0
        assert await db.scalar(select(func.count()).select_from(NodeRun)) == original_runs
        item = await db.get(DirectorProposalItem, plan.decision_ref)
        approved = await ProposalService(
            db, actor=actor, film_production=production,
        ).partial_apply(
            project=project, proposal_id=item.proposal_id,
            apply_input=PartialApplyInput(decisions=[ProposalDecision(
                item_id=item.id, decision="accepted",
            )]),
        )
        assert not approved.failed, approved.failed
        flow_service = planner._flows()
        flows = {row.flow_key: row for row in await flow_service.list_for_run(run.id)}
        episode_flow = flows[film_episode_key(1)]

        async def advance(instance):
            await _advance_complete_film(
                db, actor=actor, project=project, service=flow_service, instance=instance,
                execute_step=execute_complete_film_step, film_production=production,
            )
            await db.commit()

        for instance in (flows[STORY_FLOW_KEY], episode_flow, episode_flow):
            await advance(instance)
        receipts = await flow_service.complete_film_receipts(episode_flow.id)
        assert "save_edit" in receipts
        queued = receipts["queue_export"]
        node = await db.get(NodeRun, UUID(queued["node_run_id"]))
        grants = private_grants(node.input_snapshot["private_source_grants"])
        assert [grant.selection.artifact_id for grant in grants] == [video.id, frame.id]
        assert all(grant.formal_shot and grant.source_revisions for grant in grants)
        assert node.input_snapshot["source_hashes"] == {
            str(media.id): media.content_hash for media in (video, frame)
        }
        assert await db.scalar(select(func.count()).select_from(Asset)) == 0
        assert await db.scalar(select(func.count()).select_from(ProviderOperation)) == 0
        assert await db.scalar(select(func.count()).select_from(NodeRun)) == original_runs + 1

        graph_node = await db.get(GraphNode, node.graph_node_id)
        node.status = "running"
        if after_queue == "revoke":
            await SourceUseService(db, actor=actor, project=project).declare(
                artifact_id=video.id, allowed_uses=["creation"],
                statement="排队后撤销导出用途", request_key=uuid4().hex,
            )
        elif after_queue == "lost_receipt":
            node.input_snapshot = {
                key: value for key, value in node.input_snapshot.items()
                if key != "private_source_grants"
            }
        await db.commit()
        if after_queue:
            expected_error = ValidationAppError if after_queue == "revoke" else ConflictError
            with pytest.raises(expected_error) as denied:
                await execute_final_film_node_run(
                    db, run=node, node=graph_node, obj_store=store,
                    before_planned_dispatch=require_node_run_dispatch,
                )
            assert denied.value.details["code"] == (
                "SOURCE_USE_BLOCKED" if after_queue == "revoke" else "PLANNED_EXECUTION_STALE"
            )
            assert await db.scalar(select(func.count()).select_from(Export)) == 0
            assert await db.scalar(select(func.count()).select_from(ProviderOperation)) == 0
            return

        rendered = await execute_final_film_node_run(
            db, run=node, node=graph_node, obj_store=store,
            before_planned_dispatch=require_node_run_dispatch,
        )
        await advance(episode_flow)
        receipts = await flow_service.complete_film_receipts(episode_flow.id)
        delivery = receipts["deliver"]
        assert delivery["artifact_id"] == str(rendered.artifact_id)
        video_bytes = await store.get_bytes(object_key=rendered.object_key)
        assert b"ftyp" in video_bytes[:12]
        assert sha256(video_bytes).hexdigest() == rendered.content_hash
        subtitle = await db.get(Artifact, UUID(delivery["subtitle_artifact_id"]))
        assert subtitle is not None
        assert "桥。" in (await store.get_bytes(object_key=subtitle.object_key)).decode()
        lineage = await db.scalars(select(ArtifactSourceUse).where(
            ArtifactSourceUse.artifact_id == rendered.artifact_id,
        ))
        assert {(edge.input_role, edge.source_subject_id, edge.source_revision_id)
                for edge in lineage} == {
            (grant.input_role, subject, revision) for grant in grants
            for subject, revision in grant.source_revisions.items()
        }
        [operation] = await db.scalars(select(ProviderOperation))
        assert operation.actual_provider == "local_ffmpeg" and operation.provider_cost == 0


@pytest.mark.parametrize("change", ["export", "creation", "replaced", "hash", "episode", "project"])
async def test_formal_reuse_rejects_stale_or_out_of_scope_before_render(session, change):
    actor, project, shot = await _env(session)
    media, _decision, _revision = await _formal(
        session, actor, project, shot, keyframe=True, hash_seed="c",
    )
    source = _source(shot, media, keyframe=True)
    episode = CompleteFilmEpisodeInput(
        episode_number=1, title="桥", story_markdown=_SCRIPT,
        clips=[CompleteFilmClip.model_validate({"source": source, "duration_seconds": 2})],
    )
    proof = await freeze_timeline(
        session, project_id=project.id, actor=actor, film=episode,
        production=FilmProduction(session),
    )
    [grant] = approved_formal_reuse_grants(proof)
    resolved = await check_private_render_grants(session, project.id, [grant])
    assert resolved[media.id].id == media.id
    if change in {"creation", "export"}:
        await SourceUseService(session, actor=actor, project=project).declare(
            artifact_id=media.id, allowed_uses=[use for use in ("creation", "export")
                                                if use != change],
            statement="撤回其中一项用途", request_key=uuid4().hex,
        )
        expected = "SOURCE_USE_BLOCKED"
    elif change == "replaced":
        await _formal(session, actor, project, shot, keyframe=True, hash_seed="d")
        expected = "EDIT_SOURCE_NOT_FORMAL"
    elif change == "hash":
        media.content_hash = "e" * 64
        expected = "DELIVERY_REVIEW_REQUIRED"
    elif change == "episode":
        another = Episode(project_id=project.id, episode_number=2)
        session.add(another)
        await session.flush()
        scene = await session.get(Scene, shot.scene_id)
        scene.episode_id = another.id
        expected = "EDIT_CLIP_OUT_OF_EPISODE"
    else:
        _, project, _ = await _env(session)
        expected = "EDIT_TIMELINE_INVALID"
    await session.flush()

    with pytest.raises(ValidationAppError) as denied:
        await check_private_render_grants(session, project.id, [grant])
    assert denied.value.details["code"] == expected
    # A historical receipt for another saved cut cannot stand in for the current pointer.
    with pytest.raises(ValidationAppError) as stale:
        await freeze_timeline(
            session, project_id=project.id, actor=actor, film=episode,
            production=FilmProduction(session), previous_timeline=proof,
        )
    assert stale.value.details["code"] == expected
    with pytest.raises(ValidationError):
        CompleteFilmClip.model_validate({"source": source, "audio_source": source,
                                         "duration_seconds": 2})


async def test_undeclared_native_visual_requires_positive_original_authorization(session):
    actor, project, shot = await _env(session)
    media, verdict, producer = await _formal(
        session, actor, project, shot, keyframe=True, hash_seed="f", declared=False,
    )
    episode = await session.get(Episode, (await session.get(Scene, shot.scene_id)).episode_id)
    production = FilmProduction(session)
    request = dict(
        project_id=project.id, episode_id=episode.id, shot_id=shot.id,
        artifact_id=media.id, keyframe=True,
    )
    observed = await production.observe_formal_source(**request)
    assert observed.selection.review_decision_id == verdict.id
    assert observed.source_revisions == {}
    assert await session.scalar(select(func.count()).select_from(SourceUseSubject)) == 0

    # It is still formally selected and the provider/QA result is unchanged, but
    # the original authorization no longer has a provable Workbench identity.
    producer.input_snapshot = {
        key: val for key, val in producer.input_snapshot.items() if key != "workbench_request_hash"
    }
    await session.flush()
    with pytest.raises(ValidationAppError) as missing_receipt:
        await production.observe_formal_source(**request)
    assert missing_receipt.value.details["code"] == "SOURCE_USE_BLOCKED"
