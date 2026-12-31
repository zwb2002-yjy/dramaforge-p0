"""An ordinary Director request explains a real reference preflight blocker."""

from hashlib import sha256
from uuid import uuid4

import pytest
from app.assets.models import ScriptDocument
from app.config import clear_settings_cache
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.assistant_models import DirectorMessage, DirectorToolCall
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.master_run_models import DirectorMasterRun, DirectorMasterRunPlan
from app.execution.models import NodeRun, ProviderOperation
from app.production.film_port import FilmProduction
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.unit.test_director_agent_service import AgentWorld, ScriptedModel, submit
from tests.unit.test_shot_video_production import _shot_with_formal_keyframe


@pytest.mark.parametrize("stale", [False, True])
async def test_ordinary_saved_plan_explains_missing_reference_origin(session, monkeypatch, stale):
    ready = await _shot_with_formal_keyframe(session, monkeypatch)
    project, owner, shot = ready.project, ready.owner, ready.shot
    script = "# Episode 1 — E1\n## Scene 1 — Studio / day\n### Shot 1 — wide\nVisual: frame\n"
    session.add(ScriptDocument(
        project_id=project.id, imported_by=owner.id, filename="saved.md",
        raw_text=script, content_hash=sha256(script.encode()).hexdigest(),
    ))
    await session.commit()
    factory = async_sessionmaker(session.bind, class_=AsyncSession, expire_on_commit=False)
    service = DirectorAgentService(
        factory, actor_id=owner.id, workspace_id=project.workspace_id, project_id=project.id,
        film_production_factory=FilmProduction,
    )
    world = AgentWorld(service, factory, shot.id, uuid4())
    source_runs = await session.scalar(select(func.count()).select_from(NodeRun))
    source_operations = await session.scalar(select(func.count()).select_from(ProviderOperation))
    await session.commit()
    # This is the real compile-preview path with a formal first frame and an
    # independently configured reference-delivery destination, not a mocked error.
    monkeypatch.setenv("REFERENCE_PUBLIC_BASE_URL", "")
    clear_settings_cache()
    model = ScriptedModel(
        AgentModelResponse(tool_calls=[AgentToolCall(
            name="shot_get", call_id="read-shot", arguments={"shot_id": str(shot.id)},
        )]),
        AgentModelResponse(tool_calls=[AgentToolCall(
            name="project_delivery_plan_propose", call_id="propose-video",
            arguments={
                "max_provider_calls": 1,
                "saved_film": {
                    "title": "Keep the first frame", "audio_mode": "subtitle_only",
                    "episodes": [{"episode_number": 1, "clips": [{
                        "scene_number": 1, "shot_number": 1,
                        "expected_version": shot.version + int(stale),
                        "visual": "generate_video", "subtitle": "Keep the first frame",
                        "duration_seconds": 5,
                    }]}],
                },
            },
        )]),
    )
    thread = await service.open_thread(AgentThreadCreate())
    result = await submit(world, thread.id, AgentRequest(
        intent="director", request_key="reference-delivery-blocked",
        content="使用当前正式首帧生成视频，保留参考素材，输出字幕成片。",
    ), model=model)
    assert result.status == ("stale" if stale else "completed"), result
    assert result.master_run_id is None, result
    assert not result.proposal_ids and result.plan_id is None and len(model.calls) == 2
    async with factory() as db:
        tool = await db.scalar(select(DirectorToolCall).where(
            DirectorToolCall.turn_id == result.turn_id, DirectorToolCall.call_id == "propose-video",
        ))
        assert tool is not None
        expected = "ContextStale" if stale else "REFERENCE_DELIVERY_NOT_CONFIGURED"
        assert tool.result["error"]["code"] == expected, tool.result
        assert tool.result["error"]["recoverable"] is False
        if not stale:
            message = await db.get(DirectorMessage, result.assistant_message_id)
            assert message is not None and "HTTPS" in message.content
            assert "不会自动丢弃参考素材" in message.content
        assert await db.scalar(select(func.count()).select_from(DirectorMasterRun)) == 0
        assert await db.scalar(select(func.count()).select_from(DirectorMasterRunPlan)) == 0
        assert await db.scalar(select(func.count()).select_from(DirectorBusinessFlowInstance)) == 0
        assert await db.scalar(select(func.count()).select_from(NodeRun)) == source_runs
        assert (
            await db.scalar(select(func.count()).select_from(ProviderOperation))
            == source_operations
        )
        assert not ready.video_requests
