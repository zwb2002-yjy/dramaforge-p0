"""Defensive checks for consuming incomplete source facts in an isolated database."""

import wave
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, Workspace
from app.assets.models import Asset
from app.assets.public_asset_models import ProjectPublicAssetLink, PublicAssetPublication
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.service import GraphService
from app.shared.production_source_evidence import PRODUCTION_SOURCE_GRANTS
from pg_support import pytestmark as pytestmark
from sqlalchemy import Delete, delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from tests.fixtures.asset_adoption import _counts, _display, _eligibility, _from_artifact, _media
from tests.fixtures.asset_adoption import world as world
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.private_asset_edit import (
    _adopt,
    _clip,
    _empty_session,
    _put_source,
    _seed_member,
    _timeline,
)
from tests.fixtures.private_asset_edit import editor as editor
from tests.fixtures.private_edit_media import write_private_edit_media
from tests.fixtures.public_asset_seed import seed_generated_artifact_lineage


async def _simulate_missing_receipt(db: AsyncSession, statement: Delete) -> None:
    """Inject a missing historical fact while preserving the deployed write guard."""
    async with db.begin():
        with pytest.raises(DBAPIError) as denied:
            async with db.begin_nested():
                await db.execute(statement)
        assert denied.value.orig.sqlstate == "42501"
        await db.execute(text(
            "ALTER TABLE public.artifact_source_uses DISABLE TRIGGER protect_retained_row"
        ))
        removed = await db.execute(statement.returning(ArtifactSourceUse.id))
        assert removed.scalar_one() is not None
        await db.execute(text(
            "ALTER TABLE public.artifact_source_uses ENABLE TRIGGER protect_retained_row"
        ))


async def test_adoption_and_editing_allow_new_use_only_while_original_sources_are_complete(world):
    w = world
    result = await _media(w)
    async with w.admin() as db:
        identity = uuid4().hex
        original = Artifact(
            project_id=w.project.id,
            artifact_type="image",
            storage_state="available",
            object_key=f"synthetic-closure/{identity}.png",
            content_hash=identity * 2,
            mime_type="image/png",
            byte_size=256,
            width=160,
            height=90,
        )
        db.add(original)
        await db.flush()
        declarations = SourceUseService(db, actor=w.owner, project=w.project)
        revision = await declarations.declare(
            artifact_id=original.id,
            allowed_uses=["creation", "export", "library_reference"],
            statement="合成引用的当前用途",
            request_key="fixture-parent-scope",
        )
        result_subject = (
            await db.scalars(
                select(SourceUseSubject).where(SourceUseSubject.artifact_id == result.id)
            )
        ).one()
        await declarations.declare(
            artifact_id=result.id,
            allowed_uses=["creation", "export", "library_reference"],
            statement="合成派生产物的当前用途",
            request_key="fixture-result-scope",
            expected_version=result_subject.version,
        )
        run = await db.get(NodeRun, result.produced_by_run_id)
        assert run is not None
        operation = (
            await db.scalars(
                select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
            )
        ).one()
        ref = {
            "artifact_id": str(original.id),
            "role": "first_frame",
            "mime_type": original.mime_type,
            "fingerprint": original.content_hash,
        }
        identity = {**run.input_snapshot["execution_identity"], "resolved_references": [ref]}
        grants = [
            {
                "artifact_id": str(original.id),
                "content_hash": original.content_hash,
                "role": ref["role"],
                "input_role": "reference:0",
                "source_revisions": {str(revision.subject_id): str(revision.id)},
            }
        ]
        run.input_snapshot = {
            **run.input_snapshot,
            "execution_identity": identity,
            PRODUCTION_SOURCE_GRANTS: grants,
        }
        operation.selection_plan = {
            **(operation.selection_plan or {}),
            "execution_identity": identity,
        }
        operation.request_summary = {
            **operation.request_summary,
            "execution_identity": identity,
            PRODUCTION_SOURCE_GRANTS: grants,
        }
        edge = ArtifactSourceUse(
            project_id=w.project.id,
            artifact_id=result.id,
            source_subject_id=revision.subject_id,
            source_project_id=w.project.id,
            source_revision_id=revision.id,
            consumer_node_run_id=run.id,
            input_role="reference:0",
        )
        db.add(edge)
        other = Workspace(owner_user_id=w.owner.id, name="合成项目登记回读")
        db.add(other)
        await db.flush()
        consumer = Project(
            workspace_id=other.id, name="合成消费项目", aspect_ratio="16:9", budget_limit=0
        )
        db.add(consumer)
        await db.commit()

    path = f"{w.assets}/from-artifact"
    preview = await _eligibility(w, artifact_id=str(result.id))
    assert preview["status"] == "available"
    payload = {**_from_artifact(result), **_display(preview)}
    key = {"Idempotency-Key": "source-proof-fixture"}
    adopted = await w.client.post(path, headers=key, json=payload)
    assert adopted.status_code == 201, adopted.text
    receipt = adopted.json()
    assert receipt["publication_id"]
    own_project = f"/api/v1/projects/{w.project.id}"
    private_list = f"{own_project}/editing/asset-sources"
    sources = await w.client.get(private_list)
    assert sources.status_code == 200, sources.text
    assert any(item["artifact_id"] == str(result.id) for item in sources.json()["items"])

    scope = {"X-Workspace-Id": str(other.id)}
    public_path = f"/api/v1/public-assets/{receipt['publication_id']}"
    metadata = await w.client.get(public_path, headers=scope)
    assert metadata.status_code == 200 and metadata.json()["usable"]
    links = f"/api/v1/projects/{consumer.id}/public-asset-links"
    linked = await w.client.post(
        links,
        headers=scope,
        json={
            "publication_id": receipt["publication_id"],
            "request_key": "source-proof-link",
            "local_label": "固定版本",
        },
    )
    assert linked.status_code == 201, linked.text
    link_id = linked.json()["id"]
    before = await _counts(w)

    async with w.admin() as db:
        await _simulate_missing_receipt(
            db, delete(ArtifactSourceUse).where(ArtifactSourceUse.id == edge.id),
        )

    current = await _eligibility(w, artifact_id=str(result.id))
    assert current["generated_member_count"] == 1 and current["status"] == "restricted"
    assert current["eligibility_fingerprint"] != preview["eligibility_fingerprint"]
    replay = await w.client.post(path, headers=key, json=payload)
    assert replay.status_code == 200 and replay.json() == receipt
    old_card = await w.client.get(public_path, headers=scope)
    assert old_card.status_code == 200 and old_card.json()["status"] == "restricted"
    assert old_card.json()["id"] == receipt["publication_id"]
    assert old_card.json()["safe_name"] == metadata.json()["safe_name"]
    assert all(not item["preview_available"] for item in old_card.json()["items"])
    denied = await w.client.patch(
        f"{links}/{link_id}",
        headers=scope,
        json={
            "expected_version": linked.json()["version"],
            "attached": True,
        },
    )
    assert denied.status_code == 409 and denied.json()["code"] == "PUBLIC_ASSET_NOT_AVAILABLE"
    sources = await w.client.get(private_list)
    assert sources.status_code == 200 and not sources.json()["items"]
    assert await _counts(w) == before
    async with w.admin() as db:
        publication = await db.get(PublicAssetPublication, UUID(receipt["publication_id"]))
        assert publication is not None and publication.withdrawn_at is None
        assert await db.get(ProjectPublicAssetLink, UUID(link_id)) is not None


async def test_saved_edit_retains_its_identity_but_cannot_use_incomplete_segment_receipts(
    editor, tmp_path
):
    media = await write_private_edit_media(tmp_path / "sources")
    w = editor.world
    still = await _adopt(editor, await _put_source(editor, media["green.png"]), "合成剪辑画面")
    original = await _put_source(editor, media["alternate.wav"])
    joined_wav = tmp_path / "joined.wav"
    with wave.open(str(media["alternate.wav"]), "rb") as stream:
        params, frames = stream.getparams(), stream.readframes(stream.getnframes())
    with wave.open(str(joined_wav), "wb") as stream:
        stream.setparams(params)
        stream.writeframes(frames * 2)
    voice = await _seed_member(
        editor,
        await _put_source(editor, joined_wav),
        formal=True,
    )
    async with w.admin() as db:
        source = await db.get(Artifact, original.id)
        output = await db.get(Artifact, voice.artifact.id)
        assert source is not None and output is not None
        original_asset = Asset(
            project_id=w.project.id,
            kind="audio",
            name="合成音轨原分段",
            status="draft",
        )
        db.add(original_asset)
        await db.flush()
        producer = await seed_generated_artifact_lineage(
            db,
            project=w.project,
            owner=w.owner,
            artifact=source,
            asset_id=original_asset.id,
        )
        subject = (
            await db.scalars(
                select(SourceUseSubject).where(SourceUseSubject.artifact_id == source.id)
            )
        ).one()
        assert subject.current_revision_id is not None
        graphs = GraphService(db)
        graph = await graphs.create_graph(
            project_id=w.project.id,
            scope_type="asset",
            scope_entity_id=voice.asset_id,
            template_key="source-consumption-fixture",
            created_by=w.owner.id,
            definition={
                "nodes": [
                    {"key": "voice_seg_0", "type": "voice"},
                    {"key": "voice_seg_1", "type": "voice"},
                    {"key": "voice_concat", "type": "voice_concat"},
                ],
                "edges": [["voice_seg_0", "voice_concat"], ["voice_seg_1", "voice_concat"]],
            },
        )
        assert graph.current_version_id is not None
        version = await graphs.publish(version_id=graph.current_version_id, published_by=w.owner.id)
        nodes = (await graphs.materialize_definition(version_id=version.id)).nodes
        common = {
            "plan_fingerprint": "2" * 64,
            "target": {"kind": "asset", "id": str(voice.asset_id)},
        }
        segments: list[NodeRun] = []
        for index in range(2):
            segment = NodeRun(
                project_id=w.project.id,
                graph_version_id=version.id,
                graph_node_id=nodes[f"voice_seg_{index}"].id,
                input_snapshot={
                    **common,
                    "segment_index": index,
                    "voice_execution": producer.input_snapshot["voice_execution"],
                },
                input_hash="3" * 64,
                idempotency_key=f"fixture-segment-{index}",
                status="cached",
                created_by=w.owner.id,
                reused_from_run_id=producer.id,
                result_artifact_id=source.id,
            )
            db.add(segment)
            segments.append(segment)
        await db.flush()
        authored = {
            "artifact_id": str(source.id),
            "content_hash": source.content_hash,
        }
        joined = NodeRun(
            project_id=w.project.id,
            graph_version_id=version.id,
            graph_node_id=nodes["voice_concat"].id,
            input_hash="4" * 64,
            idempotency_key="fixture-joined-voice",
            status="completed",
            created_by=w.owner.id,
            result_artifact_id=output.id,
            input_snapshot={
                **common,
                "segment_count": 2,
                "segment_run_ids": [str(row.id) for row in segments],
                PRODUCTION_SOURCE_GRANTS: [
                    {
                        **authored,
                        "segment_run_id": str(row.id),
                        "role": "voice_segment",
                        "input_role": f"segment:{index}",
                        "source_revisions": {str(subject.id): str(subject.current_revision_id)},
                    }
                    for index, row in enumerate(segments)
                ],
            },
            output_summary={
                "artifact_id": str(output.id),
                "content_hash": output.content_hash,
                "segment_count": 2,
                "segments": [{**authored, "node_run_id": str(row.id)} for row in segments],
            },
        )
        db.add(joined)
        await db.flush()
        output.produced_by_run_id = joined.id
        for index in range(2):
            db.add(
                ArtifactSourceUse(
                    project_id=w.project.id,
                    artifact_id=output.id,
                    source_subject_id=subject.id,
                    source_project_id=w.project.id,
                    source_revision_id=subject.current_revision_id,
                    consumer_node_run_id=joined.id,
                    input_role=f"segment:{index}",
                )
            )
        await db.commit()

    session_path = await _empty_session(editor)
    timeline = _timeline(
        [
            {
                **_clip(still, identifier="still"),
                "audio_source": voice.clip_source(),
            }
        ]
    )
    saved = await w.client.patch(f"{session_path}/timeline", json=timeline)
    assert saved.status_code == 200, saved.text
    selection = saved.json()["timeline"]["clips"][0]["audio_selection_snapshot"]
    assert selection["artifact_id"] == str(voice.artifact.id)
    assert selection["artifact_hash"] == voice.artifact.content_hash

    async with w.admin() as db:
        await _simulate_missing_receipt(
            db,
            delete(ArtifactSourceUse).where(
                ArtifactSourceUse.consumer_node_run_id == joined.id,
                ArtifactSourceUse.input_role == "segment:1",
            ),
        )

    editor.reads.clear()
    reopened = await w.client.get(session_path)
    assert reopened.status_code == 200 and reopened.json()["timeline"] == saved.json()["timeline"]
    sources = await w.client.get(f"{editor.project_path}/editing/asset-sources?slot=audio")
    assert sources.status_code == 200 and not sources.json()["items"]
    new_preview = await w.client.post(
        f"{session_path}/preview-plan",
        json={**timeline, "expected_session_version": saved.json()["version"]},
    )
    assert (
        new_preview.status_code == 422
        and new_preview.json()["details"]["code"] == "SOURCE_USE_BLOCKED"
    )
    assert not editor.reads
