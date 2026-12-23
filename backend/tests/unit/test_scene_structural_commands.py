"""P3-03 scene structural commands (reorder/copy/split/merge with preview)."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from app.events.models import EventLog, OutboxEvent
from app.production.models import ExperimentBranch
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER
from app.shared.story_provenance import (
    STORY_CONTENT_AUTHORED_EVENT,
    STORY_CONTENT_DERIVED_EVENT,
    StoryAuthoredReceipt,
    StoryDerivationReceipt,
)
from fastapi.testclient import TestClient
from sqlalchemy import select


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def _project_with_two_scenes(client: TestClient) -> tuple[str, str, str]:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"scene-struct-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Struct Owner",
        },
    )
    assert registered.status_code in {200, 201}, registered.text
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    created = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": workspace_id,
            "name": "Struct",
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code in {200, 201}, created.text
    project_id = str(created.json()["id"])
    imported = client.post(
        f"/api/v1/projects/{project_id}/scripts/import",
        json={
            "filename": "struct.md",
            "text": (
                "# Episode 1 - Demo\n\n"
                "## Scene 1 - Studio / day\nBeat.\n\n"
                "### Shot 1 - medium\nVisual: A turns\nDialogue: Hi\nCamera: static\n\n"
                "### Shot 2 - close_up\nVisual: A smiles\nDialogue: Bye\nCamera: locked\n\n"
                "## Scene 2 - Street / night\nBeat.\n\n"
                "### Shot 3 - wide\nVisual: B walks\nDialogue: Go\nCamera: dolly\n"
            ),
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert imported.status_code == 200, imported.text
    scenes = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    scenes_by_number = {item["scene_number"]: item["id"] for item in scenes}
    return (
        project_id,
        scenes_by_number[1],
        scenes_by_number[2],
    )


def _story_derivations(client: TestClient, project_id: str) -> dict[str, StoryDerivationReceipt]:
    owner = UUID(client.get("/api/v1/auth/me").json()["id"])

    async def read() -> dict[str, StoryDerivationReceipt]:
        async for session in client.app.dependency_overrides[get_session]():
            rows = list(await session.scalars(select(EventLog).where(
                EventLog.project_id == UUID(project_id),
                EventLog.event_type == STORY_CONTENT_DERIVED_EVENT,
            )))
            receipts = {}
            for row in rows:
                receipt = StoryDerivationReceipt.model_validate(row.payload)
                assert row.actor_id == owner and row.schema_version == 1
                assert row.aggregate_id == receipt.target.id
                assert row.aggregate_type == receipt.target.kind
                assert str(receipt.target.id) not in receipts
                receipts[str(receipt.target.id)] = receipt
            assert not list(await session.scalars(select(OutboxEvent.id).where(
                OutboxEvent.event_id.in_([row.event_id for row in rows]),
            )))
            return receipts
        raise AssertionError("session unavailable")

    return asyncio.run(read())


def test_direct_import_proves_only_the_entities_it_created(client: TestClient) -> None:
    project_id, scene_1, scene_2 = _project_with_two_scenes(client)
    owner = UUID(client.get("/api/v1/auth/me").json()["id"])
    root = f"/api/v1/projects/{project_id}"
    document = client.get(f"{root}/script").json()["document"]
    body = {"filename": document["filename"], "text": document["raw_text"]}
    headers = {CSRF_HEADER: _csrf(client)}
    replay = client.post(f"{root}/scripts/import", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["import_outcome"] == "reused"
    changed = client.post(
        f"{root}/scripts/import",
        json={**body, "text": body["text"].replace("A turns", "A stands")},
        headers=headers,
    )
    assert changed.status_code == 200 and changed.json()["import_outcome"] == "created"
    assert changed.json()["script_document_id"] != document["script_document_id"]
    assert changed.json()["shot_ids"] == replay.json()["shot_ids"]

    async def check_receipts() -> None:
        async for session in client.app.dependency_overrides[get_session]():
            rows = list(await session.scalars(select(EventLog).where(
                EventLog.project_id == UUID(project_id),
                EventLog.event_type == STORY_CONTENT_AUTHORED_EVENT,
            )))
            expected = {replay.json()["episode_id"], scene_1, scene_2, *replay.json()["shot_ids"]}
            assert len(rows) == len(expected)
            assert {str(row.aggregate_id) for row in rows} == expected
            for row in rows:
                fact = StoryAuthoredReceipt.model_validate(row.payload)
                assert row.actor_id == owner and row.aggregate_id == fact.target.id
                assert row.aggregate_type == fact.target.kind
                assert fact.operation == "script_import" and fact.target.version == 1
                assert str(fact.script_document_id) == document["script_document_id"]
                assert fact.script_version == document["version"]
                assert fact.input_hash == document["content_hash"]
            return
        raise AssertionError("session unavailable")

    asyncio.run(check_receipts())


def test_scene_copy_duplicates_scene_and_shots(client: TestClient) -> None:
    project_id, scene_1, _ = _project_with_two_scenes(client)
    base = f"/api/v1/projects/{project_id}/scenes"
    original = client.get(f"{base}/{scene_1}/workspace").json()
    copied = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/copy",
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert copied.status_code == 201, copied.text
    summaries = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    assert len(summaries) == 3
    copies = [item for item in summaries if "（副本）" in item["location_name"]]
    assert len(copies) == 1
    assert copies[0]["shot_count"] == 2
    workspace = client.get(f"{base}/{copied.json()['id']}/workspace").json()
    edges = _story_derivations(client, project_id)
    assert set(edges) == {workspace["scene"]["id"], *(shot["id"] for shot in workspace["shots"])}
    by_number = {shot["shot_number"]: shot for shot in original["shots"]}
    targets = [
        ("scene", original["scene"], workspace["scene"]),
        *(("shot", by_number[shot["shot_number"]], shot) for shot in workspace["shots"]),
    ]
    for kind, source, target in targets:
        edge = edges[target["id"]]
        assert edge.operation == "scene_copy"
        assert edge.source.model_dump(mode="json") == {
            "kind": kind, "id": source["id"], "version": source["version"],
        }
        assert edge.target.model_dump(mode="json") == {
            "kind": kind, "id": target["id"], "version": target["version"],
        }
        assert source["id"] != target["id"]


def test_scene_split_preview_then_split(client: TestClient) -> None:
    project_id, scene_1, _ = _project_with_two_scenes(client)
    base = f"/api/v1/projects/{project_id}/scenes"
    original = client.get(f"{base}/{scene_1}/workspace").json()
    preview = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/split-preview",
        json={"at_shot_number": 2, "location_name": "Studio B", "time_of_day": "night"},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["affected"]["shot_count"] == 1

    split = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/split",
        json={
            "at_shot_number": 2,
            "preview_fingerprint": preview.json()["preview_fingerprint"],
            "location_name": "Studio B",
            "time_of_day": "night",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert split.status_code == 201, split.text
    summaries = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    by_name = {item["location_name"]: item for item in summaries}
    assert by_name["Studio"]["shot_count"] == 1
    assert by_name["Studio B"]["shot_count"] == 1
    workspace = client.get(f"{base}/{split.json()['id']}/workspace").json()
    moved = next(shot for shot in original["shots"] if shot["shot_number"] == 2)
    assert [shot["id"] for shot in workspace["shots"]] == [moved["id"]]
    assert workspace["scene"]["synopsis"] == original["scene"]["synopsis"]
    edges = _story_derivations(client, project_id)
    assert set(edges) == {workspace["scene"]["id"]}
    assert edges[workspace["scene"]["id"]].model_dump(mode="json") == {
        "operation": "scene_split",
        "source": {"kind": "scene", "id": scene_1, "version": original["scene"]["version"]},
        "target": {"kind": "scene", "id": split.json()["id"],
                   "version": workspace["scene"]["version"]},
    }


def test_scene_split_requires_confirmation_of_current_moved_experiments(client: TestClient) -> None:
    project_id, scene, _ = _project_with_two_scenes(client)
    root = f"/api/v1/projects/{project_id}"
    base = f"{root}/scenes/{scene}"
    before = client.get(f"{base}/workspace").json()
    shots = {row["shot_number"]: UUID(row["id"]) for row in before["shots"]}
    actor_id = UUID(client.get("/api/v1/auth/me").json()["id"])
    headers = {CSRF_HEADER: _csrf(client)}
    unaffected = uuid4()
    added, original = sorted((uuid4(), uuid4()))

    async def add_experiments(*assignments: tuple[UUID, UUID]) -> None:
        async for session in client.app.dependency_overrides[get_session]():
            session.add_all([
                ExperimentBranch(
                    id=branch, project_id=UUID(project_id), source_shot_id=shot,
                    created_by=actor_id, idempotency_key=str(branch), name="Synthetic experiment",
                )
                for branch, shot in assignments
            ])
            await session.commit()
            return
        raise AssertionError("session unavailable")

    def preview(expected: list[UUID]) -> str:
        response = client.post(f"{base}/split-preview", json={"at_shot_number": 2})
        assert response.status_code == 200, response.text
        affected = response.json()["affected"]
        assert affected["shot_ids"] == [str(shots[2])]
        assert affected["experiment_ids"] == [str(branch) for branch in expected]
        assert affected["experiment_count"] == len(expected)
        return str(response.json()["preview_fingerprint"])

    def confirm(fingerprint: str):
        return client.post(
            f"{base}/split", json={"at_shot_number": 2, "preview_fingerprint": fingerprint},
            headers=headers,
        )

    asyncio.run(add_experiments((unaffected, shots[1]), (original, shots[2])))
    old = preview([original])
    asyncio.run(add_experiments((added, shots[2])))
    stale = confirm(old)
    assert stale.status_code == 409 and stale.json()["details"]["code"] == "SCENE_PREVIEW_STALE"
    assert client.get(f"{base}/workspace").json()["shots"] == before["shots"]
    assert _story_derivations(client, project_id) == {}
    refreshed = preview([added, original])
    assert refreshed != old
    split = confirm(refreshed)
    assert split.status_code == 201, split.text
    split_id = split.json()["id"]
    moved = client.get(f"{root}/scenes/{split_id}/workspace").json()["shots"]
    assert [shot["id"] for shot in moved] == [str(shots[2])]
    assert _story_derivations(client, project_id)[split_id].operation == "scene_split"


def test_scene_merge_preview_then_merge(client: TestClient) -> None:
    project_id, scene_1, scene_2 = _project_with_two_scenes(client)
    preview = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/merge-preview",
        json={"target_scene_id": scene_2},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["affected"]["shot_count"] == 1

    merged = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/merge",
        json={
            "target_scene_id": scene_2,
            "preview_fingerprint": preview.json()["preview_fingerprint"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert merged.status_code == 200, merged.text
    summaries = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    assert len(summaries) == 1
    assert summaries[0]["shot_count"] == 3


def test_scene_reorder_and_cross_project_isolation(client: TestClient) -> None:
    project_id, scene_1, scene_2 = _project_with_two_scenes(client)
    preview = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/reorder-preview",
        json={"new_scene_number": 5},
    )
    assert preview.status_code == 200
    reordered = client.post(
        f"/api/v1/projects/{project_id}/scenes/{scene_1}/reorder",
        json={"new_scene_number": 5, "preview_fingerprint": preview.json()["preview_fingerprint"]},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert reordered.status_code == 200, reordered.text
    assert reordered.json()["scene_number"] == 5

    intruder = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"struct-intruder-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Intruder",
        },
    )
    assert intruder.status_code in {200, 201}, intruder.text
    client.headers["X-Workspace-Id"] = str(client.get("/api/v1/workspaces").json()[0]["id"])
    assert (
        client.post(
            f"/api/v1/projects/{project_id}/scenes/{scene_1}/copy",
            headers={CSRF_HEADER: _csrf(client)},
        ).status_code
        == 404
    )


def test_split_and_merge_with_multiple_later_siblings(client: TestClient) -> None:
    project_id, first, second = _project_with_two_scenes(client)
    copied = client.post(
        f"/api/v1/projects/{project_id}/scenes/{second}/copy", headers={CSRF_HEADER: _csrf(client)}
    )
    assert copied.status_code == 201, copied.text
    preview = client.post(
        f"/api/v1/projects/{project_id}/scenes/{first}/split-preview", json={"at_shot_number": 2}
    )
    split = client.post(
        f"/api/v1/projects/{project_id}/scenes/{first}/split",
        json={"at_shot_number": 2, "preview_fingerprint": preview.json()["preview_fingerprint"]},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert split.status_code == 201, split.text
    split_id = split.json()["id"]
    preview = client.post(
        f"/api/v1/projects/{project_id}/scenes/{first}/merge-preview",
        json={"target_scene_id": split_id},
    )
    merged = client.post(
        f"/api/v1/projects/{project_id}/scenes/{first}/merge",
        json={
            "target_scene_id": split_id,
            "preview_fingerprint": preview.json()["preview_fingerprint"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert merged.status_code == 200, merged.text
    scenes = client.get(f"/api/v1/projects/{project_id}/scenes").json()
    assert sorted(row["scene_number"] for row in scenes) == [1, 2, 3]
    assert next(row for row in scenes if row["id"] == first)["shot_count"] == 2


def test_duplicate_shot_numbers_return_validation_error(client: TestClient) -> None:
    project_id, _, _ = _project_with_two_scenes(client)
    response = client.post(
        f"/api/v1/projects/{project_id}/scripts/import",
        json={
            "filename": "duplicate.md",
            "text": "# Episode 1 - Demo\n## Scene 1 - Studio / day\n"
            "### Shot 2 - wide\nVisual: A\n### Shot 2 - wide\nVisual: B\n",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 422, response.text
    assert response.json()["details"]["code"] == "SCRIPT_DUPLICATE_NUMBER"


def test_structure_changes_require_current_preview_and_leave_full_merge_history(
    client: TestClient,
) -> None:
    project, keep, absorb = _project_with_two_scenes(client)
    root = f"/api/v1/projects/{project}"
    before = [client.get(f"{root}/scenes/{s}/workspace").json() for s in (keep, absorb)]
    assert all(w["scene"]["id"] for w in before)
    episode = before[0]["scene"]["episode_id"]
    base = f"{root}/scenes/{keep}"

    def confirm(op, data):
        return client.post(base + "/" + op, json=data, headers={CSRF_HEADER: _csrf(client)})

    def preview(op, data):
        response = client.post(base + "/" + op + "-preview", json=data)
        assert response.status_code == 200, response.text
        return response.json()["preview_fingerprint"]

    params = {"target_scene_id": absorb}
    split = {"at_shot_number": 2, "location_name": "另一个场景"}
    reorder = {"new_scene_number": 2, "target_scene_id": absorb}
    stale_merge = preview("merge", params)
    stale_split = preview("split", split)
    assert confirm("merge", params).status_code == 422
    assert (
        confirm(
            "split", {**split, "location_name": "different", "preview_fingerprint": stale_split}
        ).status_code
        == 409
    )
    approved = preview("reorder", reorder)
    assert confirm("reorder", {**reorder, "preview_fingerprint": approved}).status_code == 200
    assert [
        s["id"]
        for s in sorted(client.get(f"{root}/scenes").json(), key=lambda s: s["scene_number"])
    ] == [absorb, keep]
    for op, cmd, stamp in [
        ("merge", params, stale_merge),
        ("split", split, stale_split),
        ("reorder", {"new_scene_number": 5}, approved),
    ]:
        assert confirm(op, {**cmd, "preview_fingerprint": stamp}).status_code == 409
    assert _story_derivations(client, project) == {}
    history = f"{root}/episodes/{episode}/scene-merge-history"
    assert client.get(history).json() == []
    token = preview("merge", params)
    applied = confirm("merge", {**params, "preview_fingerprint": token})
    assert applied.status_code == 200, applied.text
    records = client.get(history).json()
    assert len(records) == 1 and records[0]["id"] == applied.json()["merge_history_id"]
    snap = records[0]["before"]
    assert {s["id"]: s["synopsis"] for s in snap["scenes"]} == {
        w["scene"]["id"]: w["scene"]["synopsis"] for w in before
    }
    assert all("design_state" in s and "version" in s for s in snap["scenes"])
    old = {
        shot["id"]: (w["scene"]["id"], shot["shot_number"], shot["visual_description"])
        for w in before
        for shot in w["shots"]
    }
    assert {
        s["id"]: (s["scene_id"], s["shot_number"], s["visual_description"]) for s in snap["shots"]
    } == old
    final = client.get(base + "/workspace").json()
    assert {s["id"] for s in final["shots"]} == set(old)
