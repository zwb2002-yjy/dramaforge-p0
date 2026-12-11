"""Asset adoption and publication receipts through the application role on PostgreSQL."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Shot
from app.assets.public_asset_models import PublicAssetPublication, PublicAssetPublicationItem
from app.assets.source_use import SourceUseService
from app.events.models import EventLog, OutboxEvent
from app.events.service import EventService
from app.execution.models import Artifact, NodeRun
from app.production.models import ExperimentBranch
from app.shared.errors import AppError
from pg_support import pytestmark as pytestmark
from sqlalchemy import select
from tests.fixtures.asset_adoption import (
    DISPLAY,
    PRIVATE_DESCRIPTION,
    AdoptionWorld,
    _counts,
    _display,
    _eligibility,
    _failure,
    _from_artifact,
    _media,
)
from tests.fixtures.asset_adoption import world as world
from tests.fixtures.director_http_pg import HttpDatabase
from tests.fixtures.director_http_pg import http_database as http_database

__all__ = ["HttpDatabase"]


PUBLICATION_EVENT = "public_asset.publication.created"
ADOPTION_EVENT = "project.asset.adopted"


async def _candidate(
    w: AdoptionWorld,
    *,
    artifacts: tuple[Artifact, ...] = (),
    asset: dict | None = None,
) -> dict:
    if asset is None:
        created = await w.client.post(w.assets, json={"kind": "video", "name": "本项目素材"})
        assert created.status_code == 201, created.text
        asset = created.json()
    response = await w.client.post(
        f"{w.assets}/{asset['id']}/versions",
        json={
            "request_key": f"new-candidate-{asset['version']}",
            "expected_asset_version": asset["version"],
            "description": PRIVATE_DESCRIPTION,
            "metadata": {"private_prompt": PRIVATE_DESCRIPTION},
        },
    )
    assert response.status_code == 201, response.text
    candidate = response.json()
    async with w.admin() as db:
        for index, artifact in enumerate(artifacts):
            db.add(
                AssetVersionReference(
                    project_id=w.project.id,
                    asset_version_id=UUID(candidate["asset_version_id"]),
                    artifact_id=artifact.id,
                    reference_role="primary",
                    sort_order=index,
                )
            )
        await db.commit()
    return candidate


def _promotion(w: AdoptionWorld, candidate: dict) -> tuple[str, dict]:
    path = f"{w.assets}/{candidate['asset_id']}/versions/{candidate['asset_version_id']}/promote"
    return path, {
        "request_key": "adopt-candidate",
        "expected_asset_version": candidate["created_asset_revision"],
    }


async def _publication(w: AdoptionWorld, receipt: dict, *, members: set[UUID]) -> dict:
    publication = UUID(receipt["publication_id"])
    async with w.admin() as db:
        row = await db.get(PublicAssetPublication, publication)
        assert row is not None
        assert str(row.source_asset_id) == receipt["asset_id"]
        assert str(row.source_asset_version_id) == receipt["asset_version_id"]
        assert row.safe_name == DISPLAY["name"]
        assert row.safe_description == DISPLAY["description"]
        assert row.safe_metadata == {"style_labels": DISPLAY["style_labels"]}
        items = (
            await db.execute(
                select(PublicAssetPublicationItem, AssetVersionReference)
                .join(
                    AssetVersionReference,
                    AssetVersionReference.id == PublicAssetPublicationItem.source_reference_id,
                )
                .where(PublicAssetPublicationItem.publication_id == publication)
            )
        ).all()
        assert {item.artifact_id for item, _ in items} == members
        assert len(items) == len(members)
        assert all(
            item.artifact_id == ref.artifact_id
            and ref.asset_version_id == row.source_asset_version_id
            for item, ref in items
        )
        event = await db.scalar(
            select(EventLog).where(
                EventLog.event_type == PUBLICATION_EVENT,
                EventLog.aggregate_id == publication,
            )
        )
        assert event is not None and event.actor_id == w.owner.id
        outbox = await db.scalar(select(OutboxEvent).where(OutboxEvent.event_id == event.event_id))
        assert outbox is not None and outbox.topic == PUBLICATION_EVENT
    response = await w.client.get(f"/api/v1/public-assets/{publication}")
    assert response.status_code == 200, response.text
    assert PRIVATE_DESCRIPTION not in response.text
    return response.json()


async def test_from_artifact_adoption_replays_original_publication_after_current_advances(world):
    w = world
    artifact = await _media(w)
    source = _from_artifact(artifact)
    path = f"{w.assets}/from-artifact"
    headers = {"Idempotency-Key": "adopt-existing-artifact"}
    preview = await _eligibility(w, artifact_id=str(artifact.id))
    assert preview["status"] == "available" and preview["generated_member_count"] == 1
    assert preview["generated_members"] == [
        {"media_kind": "video", "reference_role": None, "available": True},
    ]
    before = await _counts(w)
    _failure(
        await w.client.post(path, headers=headers, json=source), 422, "PUBLIC_DISPLAY_REQUIRED"
    )
    assert await _counts(w) == before

    _failure(
        await w.client.post(path, headers=headers, json={**source, "public_display": DISPLAY}),
        422,
        "ASSET_ADOPTION_ELIGIBILITY_REQUIRED",
    )
    assert await _counts(w) == before
    body = {**source, **_display(preview)}
    response = await w.client.post(path, headers=headers, json=body)
    assert response.status_code == 201, response.text
    receipt = response.json()
    public = await _publication(w, receipt, members={artifact.id})
    assert public["usable"] and public["safe_name"] == DISPLAY["name"]
    assert await _counts(w) == (
        before[0] + 1,
        before[1] + 1,
        before[2] + 1,
        before[3] + 1,
        before[4] + 1,
        before[5] + 2,
        before[6] + 2,
        *before[7:],
    )
    candidate = await _candidate(
        w,
        asset={
            "id": receipt["asset_id"],
            "version": receipt["accepted_asset_revision"],
        },
    )
    promote, decision = _promotion(w, candidate)
    moved = await w.client.post(promote, json=decision)
    assert moved.status_code == 201 and moved.json()["publication_id"] is None, moved.text
    assert moved.json()["asset_version_id"] != receipt["asset_version_id"]

    after = await _counts(w)
    replay = await w.client.post(path, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json() == receipt, replay.text
    for difference in ({"description": "改动公开说明"}, {"style_labels": ["改动标签"]}):
        response = await w.client.post(
            path,
            headers=headers,
            json={
                **body,
                "public_display": {**DISPLAY, **difference},
            },
        )
        _failure(response, 409, "ASSET_CREATION_REQUEST_REUSED")
    assert await _counts(w) == after


async def test_from_artifact_updates_only_the_named_existing_asset_and_keeps_each_receipt(world):
    w = world
    path = f"{w.assets}/from-artifact"
    original_description = "用户已确认的原始素材说明"
    original_metadata = {"private_notes": "沿用原项目说明"}
    initial = await w.client.post(
        w.assets,
        json={
            "kind": "video",
            "name": "已有项目素材",
            "description": original_description,
            "metadata": original_metadata,
        },
    )
    assert initial.status_code == 201, initial.text
    target = initial.json()
    target_id = UUID(target["id"])
    card = f"{w.assets}/{target_id}/card"
    original = (await w.client.get(card)).json()
    assert original["current_version_status"] == "formal"

    first_artifact = await _media(w)
    second_artifact = await _media(w)
    first_preview = await _eligibility(w, artifact_id=str(first_artifact.id))
    second_preview = await _eligibility(w, artifact_id=str(second_artifact.id))
    assert first_preview["status"] == second_preview["status"] == "available"
    first_body = {
        **_from_artifact(first_artifact),
        **_display(first_preview),
        "target_asset_id": str(target_id),
        "expected_asset_version": target["version"],
        "name": target["name"],
    }
    original_counts = await _counts(w)
    for mismatch, status, code in (
        ({"kind": "other"}, 422, "ASSET_ADOPTION_TARGET_MISMATCH"),
        ({"name": "另一项素材"}, 422, "ASSET_ADOPTION_TARGET_MISMATCH"),
        ({"expected_asset_version": target["version"] + 1}, 409, "ASSET_STALE_VERSION"),
    ):
        response = await w.client.post(
            path, headers={"Idempotency-Key": "first-existing"}, json={**first_body, **mismatch}
        )
        _failure(response, status, code)
        assert await _counts(w) == original_counts
        assert (await w.client.get(card)).json()["current_version_id"] == original[
            "current_version_id"
        ]
    for missing in ("target_asset_id", "expected_asset_version"):
        partial_body = {key: value for key, value in first_body.items() if key != missing}
        response = await w.client.post(
            path, headers={"Idempotency-Key": "first-existing"}, json=partial_body
        )
        _failure(response, 422, "ASSET_ADOPTION_TARGET_REQUIRED")
    assert await _counts(w) == original_counts

    first_headers = {"Idempotency-Key": "first-existing"}
    response = await w.client.post(path, headers=first_headers, json=first_body)
    assert response.status_code == 201, response.text
    first = response.json()
    assert first["asset_id"] == str(target_id)
    assert first["accepted_asset_revision"] == target["version"] + 1
    assert first["asset_version_id"] != original["current_version_id"]
    assert (await _publication(w, first, members={first_artifact.id}))["usable"]

    before_collision = await _counts(w)
    from_new = {
        key: value
        for key, value in first_body.items()
        if key not in {"target_asset_id", "expected_asset_version"}
    }
    skipped = await w.client.post(path, headers=first_headers, json=from_new)
    _failure(skipped, 409, "ASSET_CREATION_REQUEST_REUSED")
    assert await _counts(w) == before_collision

    new_headers = {"Idempotency-Key": "independent-new-asset"}
    new_response = await w.client.post(
        path, headers=new_headers, json={**from_new, "name": "独立命名的新素材"}
    )
    assert new_response.status_code == 201, new_response.text
    assert new_response.json()["asset_id"] != first["asset_id"]
    second_body = {
        **first_body,
        **_from_artifact(second_artifact),
        **_display(second_preview),
        "name": target["name"],
        "description": "第二次采用保留的版本说明",
        "metadata": {"private_notes": "这里属于新版本"},
        "expected_asset_version": first["accepted_asset_revision"],
    }
    before_collision = await _counts(w)
    skipped = await w.client.post(path, headers=new_headers, json=second_body)
    _failure(skipped, 409, "ASSET_CREATION_REQUEST_REUSED")
    assert await _counts(w) == before_collision

    response = await w.client.post(
        path, headers={"Idempotency-Key": "second-existing"}, json=second_body
    )
    assert response.status_code == 201, response.text
    second = response.json()
    assert second["asset_id"] == first["asset_id"]
    assert second["accepted_asset_revision"] == first["accepted_asset_revision"] + 1
    assert (await _publication(w, second, members={second_artifact.id}))["usable"]

    async with w.admin() as db:
        retained = await db.get(Asset, target_id)
        assert (
            retained is not None and str(retained.current_version_id) == second["asset_version_id"]
        )
        assert (
            retained.description == original_description
            and retained.metadata_json == original_metadata
        )
        versions = list(
            await db.scalars(
                select(AssetVersion)
                .where(
                    AssetVersion.asset_id == target_id,
                )
                .order_by(AssetVersion.version_number)
            )
        )
        assert [str(version.id) for version in versions] == [
            original["current_version_id"],
            first["asset_version_id"],
            second["asset_version_id"],
        ]
        assert [version.status for version in versions] == ["historical", "historical", "formal"]
        assert versions[0].description == original_description
        assert versions[0].metadata_json == original_metadata
        assert versions[1].description == first_body["description"]
        assert versions[1].metadata_json == first_body["metadata"]
        assert versions[2].description == second_body["description"]
        assert versions[2].metadata_json == second_body["metadata"]
        first_provenance = await db.get(Artifact, first_artifact.id)
        second_provenance = await db.get(Artifact, second_artifact.id)
        assert first_provenance is not None and second_provenance is not None
        assert first_provenance.produced_by_run_id == first_artifact.produced_by_run_id
        assert second_provenance.produced_by_run_id == second_artifact.produced_by_run_id

    stable = await _counts(w)
    replay = await w.client.post(path, headers=first_headers, json=first_body)
    assert replay.status_code == 200 and replay.json() == first, replay.text
    assert await _counts(w) == stable
    assert (await w.client.get(card)).json()["current_version_id"] == second["asset_version_id"]


@pytest.mark.parametrize("source_can_share", [True, False], ids=["mixed", "restricted"])
async def test_promote_only_publishes_generated_members_and_replays_exact_receipt(
    world, source_can_share
):
    w = world
    generated = await _media(w, source_can_share=source_can_share)
    imported = await _media(w, "imported")
    candidate = await _candidate(w, artifacts=(generated, imported))
    ref = candidate["asset_version_id"]
    preview = await _eligibility(w, asset_version_id=ref)
    assert preview["status"] == ("available" if source_can_share else "restricted")
    assert preview["generated_member_count"] == 1
    assert preview["generated_members"] == [
        {"media_kind": "video", "reference_role": "primary", "available": source_can_share},
    ]
    path, body = _promotion(w, candidate)
    before = await _counts(w)
    _failure(await w.client.post(path, json=body), 422, "PUBLIC_DISPLAY_REQUIRED")
    assert await _counts(w) == before
    decision = {**body, **_display(preview)}
    response = await w.client.post(path, json=decision)
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert receipt["asset_version_id"] == ref
    public = await _publication(w, receipt, members={generated.id})
    assert public["usable"] is source_can_share
    assert public["status"] == ("available" if source_can_share else "restricted")
    assert len(public["items"]) == 1
    assert public["items"][0]["preview_available"] is source_can_share

    next_candidate = await _candidate(
        w,
        asset={
            "id": receipt["asset_id"],
            "version": receipt["accepted_asset_revision"],
        },
    )
    advance, new_body = _promotion(w, next_candidate)
    moved = await w.client.post(advance, json={**new_body, "request_key": "adopt-next-version"})
    assert moved.status_code == 201 and moved.json()["publication_id"] is None, moved.text
    assert moved.json()["asset_version_id"] != receipt["asset_version_id"]

    after = await _counts(w)
    replay = await w.client.post(path, json=decision)
    assert replay.status_code == 200 and replay.json() == receipt, replay.text
    for difference in ({"description": "改动公开说明"}, {"style_labels": ["改动标签"]}):
        response = await w.client.post(
            path,
            json={
                **decision,
                "public_display": {**DISPLAY, **difference},
            },
        )
        _failure(response, 409, "ASSET_ADOPTION_REQUEST_REUSED")
    assert await _counts(w) == after


@pytest.mark.parametrize("origin", ["imported", "ffmpeg", "silence", "manual"])
async def test_only_private_sources_adopt_without_a_publication(world, origin):
    w = world
    headers = None
    if origin == "manual":
        candidate = await _candidate(w)
        path, body = _promotion(w, candidate)
        identity = {"asset_version_id": candidate["asset_version_id"]}
    else:
        artifact = await _media(w, origin)
        path, body = f"{w.assets}/from-artifact", _from_artifact(artifact)
        headers = {"Idempotency-Key": f"adopt-private-{origin}"}
        identity = {"artifact_id": str(artifact.id)}
    preview = await _eligibility(w, **identity)
    assert preview["status"] == "private"
    assert preview["generated_member_count"] == 0 and preview["generated_members"] == []
    before = await _counts(w)
    response = await w.client.post(path, headers=headers, json={**body, "public_display": DISPLAY})
    _failure(response, 422, "PUBLIC_DISPLAY_NOT_APPLICABLE")
    assert await _counts(w) == before
    response = await w.client.post(path, headers=headers, json=body)
    assert response.status_code == 201 and response.json()["publication_id"] is None, response.text
    assert (await _counts(w))[3:] == (*before[3:5], before[5] + 1, before[6] + 1, *before[7:])


async def test_previewed_public_display_cannot_adopt_with_a_changed_source_decision(world):
    w = world
    artifact = await _media(w)
    path = f"{w.assets}/from-artifact"
    source = _from_artifact(artifact)
    headers = {"Idempotency-Key": "changed-source-eligibility"}
    preview = await _eligibility(w, artifact_id=str(artifact.id))
    assert preview["status"] == "available"
    async with w.admin() as db:
        uses = SourceUseService(db, actor=w.owner, project=w.project)
        original = await uses.find_subject(artifact_id=artifact.id)
        assert original is not None
        await uses.declare(
            artifact_id=artifact.id,
            allowed_uses=[],
            state="revoked",
            expected_version=original.version,
            statement="隔离验收撤销来源用途",
            request_key="fixture-revoke",
        )
        await db.commit()
    before = await _counts(w)
    response = await w.client.post(path, headers=headers, json={**source, **_display(preview)})
    _failure(response, 409, "ASSET_ADOPTION_ELIGIBILITY_CHANGED")
    assert await _counts(w) == before
    current = await _eligibility(w, artifact_id=str(artifact.id))
    assert current["status"] == "restricted"
    assert current["eligibility_fingerprint"] != preview["eligibility_fingerprint"]
    response = await w.client.post(path, headers=headers, json={**source, **_display(current)})
    assert response.status_code == 201, response.text
    public = await _publication(w, response.json(), members={artifact.id})
    assert not public["usable"] and not public["items"][0]["preview_available"]


async def test_archived_experiment_needs_proof_of_the_original_formal_promotion(world):
    w = world
    artifact = await _media(w, from_shot=True)
    async with w.admin() as db:
        original = await db.get(NodeRun, artifact.produced_by_run_id)
        assert original is not None
        shot_id = UUID(str(original.input_snapshot["shot_id"]))
        branch = ExperimentBranch(
            project_id=w.project.id,
            source_shot_id=shot_id,
            created_by=w.owner.id,
            name="旧候选实验",
            idempotency_key="archived-candidate",
            status="review",
            candidate_artifact_ids=[str(artifact.id)],
        )
        db.add(branch)
        await db.flush()
        original.input_snapshot = {
            **original.input_snapshot,
            "execution_branch": "experiment",
            "experiment_id": str(branch.id),
        }
        await db.commit()

    path = f"{w.assets}/from-artifact"
    source = _from_artifact(artifact)
    headers = {"Idempotency-Key": "archived-experiment-adoption"}
    preview = await _eligibility(w, artifact_id=str(artifact.id))
    assert preview["status"] == "private" and preview["generated_members"] == []
    before = await _counts(w)
    response = await w.client.post(path, headers=headers, json={**source, **_display(preview)})
    _failure(response, 422, "PUBLIC_DISPLAY_NOT_APPLICABLE")
    assert await _counts(w) == before

    async with w.admin() as db:
        original = await db.get(NodeRun, artifact.produced_by_run_id)
        branch = await db.get(ExperimentBranch, branch.id)
        shot = await db.get(Shot, shot_id)
        assert original is not None and branch is not None and shot is not None
        assert shot.formal_video_artifact_id is None
        promotion = NodeRun(
            project_id=w.project.id,
            graph_node_id=original.graph_node_id,
            graph_version_id=original.graph_version_id,
            attempt_no=original.attempt_no + 1,
            idempotency_key="historically-adopted-output",
            input_hash=original.input_hash,
            status="cached",
            reused_from_run_id=original.id,
            result_artifact_id=artifact.id,
            input_snapshot={
                "shot_id": str(shot.id),
                "node_key": "video",
                "stage": "video",
                "execution_branch": "formal",
                "adopted_candidate_run_id": str(original.id),
                "adopted_from_experiment_id": str(branch.id),
            },
            finished_at=datetime.now(UTC),
            created_by=w.owner.id,
        )
        db.add(promotion)
        await db.flush()
        branch.status = "accepted"
        branch.decided_at = promotion.finished_at
        branch.adopted_shot_ids = [str(shot.id)]
        branch.comparison = {
            "decision": "accepted",
            "promoted_run_id": str(promotion.id),
            "promoted_artifact_id": str(artifact.id),
        }
        shot.formal_video_artifact_id = artifact.id
        await db.commit()
    current = await _eligibility(w, artifact_id=str(artifact.id))
    assert current["status"] == "available" and current["generated_member_count"] == 1
    response = await w.client.post(path, headers=headers, json={**source, **_display(current)})
    assert response.status_code == 201, response.text
    assert (await _publication(w, response.json(), members={artifact.id}))["usable"]


@pytest.mark.parametrize("entry", ["from-artifact", "promote"])
async def test_publication_event_failure_rolls_back_entire_adoption(world, monkeypatch, entry):
    w = world
    generated = await _media(w)
    headers = None
    if entry == "from-artifact":
        path, body = f"{w.assets}/from-artifact", _from_artifact(generated)
        headers = {"Idempotency-Key": "rollback-adoption"}
        preview = await _eligibility(w, artifact_id=str(generated.id))
    else:
        candidate = await _candidate(w, artifacts=(generated,))
        path, body = _promotion(w, candidate)
        preview = await _eligibility(w, asset_version_id=candidate["asset_version_id"])
    decision = {**body, **_display(preview)}
    before = await _counts(w)
    append = EventService.append_with_outbox
    failed = []

    async def fail_after_flush(self, **kwargs):
        result = await append(self, **kwargs)
        if kwargs["event_type"] == ADOPTION_EVENT:
            failed.append(kwargs["payload"]["publication_id"])
            raise AppError(
                code="SYNTHETIC_ROLLBACK", message="Injected after event flush", status_code=503
            )
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(EventService, "append_with_outbox", fail_after_flush)
        response = await w.client.post(path, headers=headers, json=decision)
        _failure(response, 503, "SYNTHETIC_ROLLBACK")
    assert len(failed) == 1 and await _counts(w) == before
    if entry == "promote":
        async with w.admin() as db:
            version = await db.get(AssetVersion, UUID(candidate["asset_version_id"]))
            assert version is not None and version.status == "candidate"
            assert version.adoption_request_key is None
    response = await w.client.post(path, headers=headers, json=decision)
    assert response.status_code == 201, response.text
    assert response.json()["publication_id"] != str(failed[0])
    await _publication(w, response.json(), members={generated.id})
