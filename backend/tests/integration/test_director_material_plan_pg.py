"""A journaled materials read can feed the same turn's pending film plan."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from app.assets.models import AssetVersionReference
from app.assets.source_use import SourceUseService
from app.config import get_settings
from app.director.agent_sources import freeze_media_context_sources, read_source_basis
from app.director.master_run_models import DirectorMasterRunPlan
from app.providers.model_profiles.orm import ProductionModelProfile
from app.shared.errors import ValidationAppError
from app.storage.minio_store import MinioObjectStore
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from tests.fixtures.director_http_pg import (
    _accept,
    _agent_scope,
    _open_thread,
    _settle,
    _turn_failure,
)
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import formal_checkpoint as formal_checkpoint
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.research_formal_story import _chat_tool, _licensed_still


@pytest.mark.parametrize("revoked_use", ["creation", "export"])
async def test_materials_read_feeds_a_pending_complete_film_plan(
    http_agent, agent_destinations, formal_checkpoint, revoked_use,
):
    created = await http_agent.client.post(
        "/api/v1/projects", headers=http_agent.headers,
        json={
            "workspace_id": str(http_agent.workspace_id), "name": f"Materials-{uuid4().hex[:8]}",
            "aspect_ratio": "16:9", "work_type": "animation_promo",
            "creative_goal": "用许可静图制作灯会宣传片", "audience": "测试观众",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(http_agent, project_id=UUID(created.json()["id"]))
    store = MinioObjectStore(get_settings())
    async with agent.factory() as db:
        await _agent_scope(http_agent, db)
        profile = (await db.scalars(select(ProductionModelProfile).where(
            ProductionModelProfile.project_id == http_agent.project_id,
        ))).one()
        actor, project = await _agent_scope(agent, db)
        project.allow_external_cloud = True
        db.add(ProductionModelProfile(
            workspace_id=agent.workspace_id, project_id=project.id, name="Material plan",
            created_by=actor.id, updated_by=actor.id, bindings=profile.bindings,
        ))
        source = await _licensed_still(db, actor, project, store)
        ref = await db.get(AssetVersionReference, UUID(source["asset_version_reference_id"]))
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=ref.artifact_id, allowed_uses=["creation", "export", "external_processing"],
            statement="合成静图用于隔离上游与本地成片", request_key="allow-materials",
        )
        await db.commit()

    calls = []

    async def upstream(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return _chat_tool(request, "film_materials_list", {})
        receipt = json.loads(body["messages"][-1]["content"])
        assert receipt["ok"] is True, receipt
        [material] = receipt["data"]["items"]
        assert material["source"] == source
        return _chat_tool(request, "project_delivery_plan_propose", {
            "complete_film": {"title": "灯会", "episodes": [{
                "episode_number": 1, "title": "灯会",
                "story_markdown": "# Episode 1 — 灯会\n## Scene 1 — 河岸 / 夜\n"
                "### Shot 1 — wide\nVisual: 蓝色静图展示灯影映水。\nDuration: 2",
                "clips": [{"source": material["source"], "duration_seconds": 2,
                           "subtitle": "灯影映水。"}],
            }]}, "max_provider_calls": 0,
        })

    agent.chat.handle = upstream
    thread = await _open_thread(agent, project_scope=True)
    accepted = await _accept(agent, thread, {
        "content": "用已许可静图制作灯会宣传片，交付成片和字幕，不生成新素材。",
        "request_key": "material-film-plan", "intent": "create_goal",
    })
    turn = (await _settle(agent, thread, accepted))["turn"]
    assert turn["status"] == "completed", await _turn_failure(agent, turn)
    assert turn["plan_id"] and turn["model_calls"] == 2
    path = f"/api/v1/projects/{agent.project_id}"
    plan = await agent.client.get(
        f"{path}/director/master-runs/{turn['master_run_id']}/plans/{turn['plan_id']}",
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["decision_status"] == "pending"
    assert plan.json()["complete_film"]["max_provider_calls"] == 0
    assert not agent.chat.fixture_errors

    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        stored = await db.get(DirectorMasterRunPlan, UUID(turn["plan_id"]))
        basis = read_source_basis(stored.plan_data["source_basis"])
        [receipt] = basis.material_reads
        [grant] = await freeze_media_context_sources(
            db, basis=basis, project=project, actor_id=actor.id,
            thread_id=UUID(thread), purpose="render",
        )
        assert grant.origin_turn_id == receipt.origin_turn_id
        assert grant.origin_snapshot_hash == receipt.result_hash
        assert grant.artifact_id == ref.artifact_id
        assert grant.source_revisions
        assert stored.plan_data["render_context_sources"] == [grant.model_dump(mode="json")]
        await db.rollback()

    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=ref.artifact_id,
            allowed_uses=[use for use in ["creation", "export", "external_processing"]
                          if use != revoked_use],
            statement="收回已冻结素材的一项许可", request_key=f"revoke-{revoked_use}",
        )
        await db.commit()

    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        with pytest.raises(ValidationAppError) as revoked:
            await freeze_media_context_sources(
                db, basis=basis, project=project, actor_id=actor.id,
                thread_id=UUID(thread), purpose="render",
            )
        assert revoked.value.details["code"] == "CONTEXT_STALE"
