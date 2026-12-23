import pytest
from app.assets.models import Asset
from app.contracts.agent import AgentModelResponse, AgentToolCall
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from tests.unit.test_director_agent_service import ScriptedModel, submit
from tests.unit.test_director_agent_service import agent_world as agent_world


@pytest.mark.parametrize("during_turn", [True, False])
async def test_asset_revocation_stops_inflight_or_historical_metadata(agent_world, during_turn):
    world = agent_world
    thread = await world.service.open_thread(AgentThreadCreate())
    secret = "SYNTHETIC-ASSET-CATALOG-SECRET"
    async with world.factory() as db:
        asset = Asset(
            project_id=world.service.project_id, kind="prop", name="Synthetic archive",
            description=secret, status="active",
        )
        db.add(asset)
        await db.commit()

    async def revoke():
        async with world.factory() as db:
            item = await db.get(Asset, asset.id)
            item.allow_ai = False
            await db.commit()

    if during_turn:
        call_model = world.service._model_calls.model_step

        async def revoke_before_model(*args, **kwargs):
            if args[5] == 2:
                await revoke()
            return await call_model(*args, **kwargs)

        world.service._model_calls.model_step = revoke_before_model

    model = ScriptedModel(
        AgentModelResponse(tool_calls=[AgentToolCall(
            name="asset_get", call_id="catalog", arguments={"asset_id": str(asset.id)},
        )]),
        AgentModelResponse(text=f"This reply includes {secret}."),
    )
    first = await submit(world, thread.id, AgentRequest(
        content="核对这份素材的介绍。", request_key="metadata",
    ), model=model)
    assert secret not in str(model.calls[0]["messages"])
    if during_turn:
        assert first.stop_reason == "context_stale" and len(model.calls) == 1
        return

    assert first.status == "completed" and secret in str(model.calls[1]["messages"])
    await revoke()
    fresh = ScriptedModel(AgentModelResponse(text="继续核对其他内容。"))
    result = await submit(world, thread.id, AgentRequest(
        content="继续讨论别的素材。", request_key="metadata-followup",
    ), model=fresh)
    assert result.status == "completed" and len(fresh.calls) == 1
    assert secret not in str(fresh.calls[0]["messages"])
