"""Real authenticated structure decisions on PostgreSQL and private merge history."""

import asyncio
from uuid import UUID

import pytest
from app.assets.models import Episode, Scene, Shot
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_director_agent_http_pg import http_agent as http_agent
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


async def test_scene_decisions_serialize_and_preserve_prior_content(http_agent):
    a = http_agent
    with Session(a.database.engine) as seed:
        episode = Episode(project_id=a.project_id, episode_number=42)
        seed.add(episode)
        seed.flush()
        left = Scene(
            episode_id=episode.id,
            scene_number=1,
            location_name="桥边",
            time_of_day="day",
            synopsis="第一幕",
        )
        right = Scene(
            episode_id=episode.id,
            scene_number=2,
            location_name="庙前",
            time_of_day="night",
            synopsis="灯会",
            design_state={"layout": "东侧"},
        )
        seed.add_all([left, right])
        seed.flush()
        shots = [
            Shot(
                project_id=a.project_id,
                scene_id=row.id,
                shot_number=i,
                sort_order=i,
                visual_description="旧镜头",
                dialogue="旧对白",
            )
            for row, i in [(left, 1), (left, 2), (right, 1)]
        ]
        seed.add_all(shots)
        seed.flush()
        source, target, episode_id, shot_id = left.id, right.id, episode.id, shots[-1].id
        seed.commit()
    base = f"/api/v1/projects/{a.project_id}/scenes/{source}"
    history = f"/api/v1/projects/{a.project_id}/episodes/{episode_id}/scene-merge-history"

    async def preview(operation, body):
        r = await a.client.post(f"{base}/{operation}-preview", json=body)
        assert r.status_code == 200, r.text
        return {**body, "preview_fingerprint": r.json()["preview_fingerprint"]}

    params = {"target_scene_id": str(target)}
    older = await preview("merge", params)
    with Session(a.database.engine) as update:
        row = update.get(Shot, shot_id)
        row.dialogue = "修订后的对白"
        update.commit()
    stale = await a.client.post(f"{base}/merge", headers=a.headers, json=older)
    assert stale.status_code == 409 and stale.json()["details"]["code"] == "SCENE_PREVIEW_STALE"
    assert (await a.client.get(history)).json() == []
    command = await preview("reorder", {**params, "new_scene_number": 2})
    twins = await asyncio.gather(
        *(a.client.post(f"{base}/reorder", json=command, headers=a.headers) for _ in range(2))
    )
    assert sorted(r.status_code for r in twins) == [200, 409]
    command = await preview("merge", params)
    merged = await a.client.post(f"{base}/merge", json=command, headers=a.headers)
    assert merged.status_code == 200, merged.text
    replay = await a.client.post(f"{base}/merge", json=command, headers=a.headers)
    assert replay.status_code == 409 and replay.json()["details"]["code"] == "SCENE_PREVIEW_STALE"
    archive = (await a.client.get(history)).json()
    assert len(archive) == 1 and archive[0]["id"] == merged.json()["merge_history_id"]
    snap = archive[0]["before"]
    absorbed = next(row for row in snap["scenes"] if row["id"] == str(target))
    assert absorbed["synopsis"] == "灯会" and absorbed["design_state"] == {"layout": "东侧"}
    shot = next(row for row in snap["shots"] if row["id"] == str(shot_id))
    assert (
        shot["dialogue"] == "修订后的对白"
        and shot["scene_id"] == str(target)
        and shot["shot_number"] == 1
    )
    with Session(a.database.engine) as inspect:
        assert inspect.get(Scene, target) is None and inspect.get(Shot, shot_id).scene_id == source
        assert len(list(inspect.scalars(select(Shot.id).where(Shot.scene_id == source)))) == 3
    foreign = await a.client.get(history, headers={"X-Workspace-Id": str(a.other_workspace_id)})
    assert foreign.status_code == 404
    async with a.factory() as db:
        with pytest.raises(DBAPIError) as immutable:
            await db.execute(
                text('UPDATE scene_merge_history SET "before" = \'{}\'::jsonb WHERE id=:h'),
                {"h": UUID(archive[0]["id"])},
            )
        assert immutable.value.orig.sqlstate == "42501"
    assert not a.chat.requests
