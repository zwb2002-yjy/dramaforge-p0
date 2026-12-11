"""Adoption receipt: one asset decision, optionally publishing in the same transaction."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.from_artifact_service import (
    AssetFromArtifactRequest,
    AssetFromArtifactService,
    generated_asset_artifacts,
)
from app.assets.models import Asset
from app.assets.public_assets import PublicAssetService, PublicDisplay
from app.assets.version_service import AssetVersionService
from app.execution.models import Artifact, NodeRun
from app.execution.voice_concat import _segment_artifacts
from app.production.service import GraphService
from app.shared.errors import ConflictError, ValidationAppError

from fixtures.public_asset_seed import seed_generated_artifact_lineage


@pytest.fixture
async def world(session):
    owner = User(email=f"adopt-{uuid4()}@example.com", display_name="A", password_hash="x")
    session.add(owner)
    await session.flush()
    workspace = Workspace(name="Adopt", owner_user_id=owner.id)
    session.add(workspace)
    await session.flush()
    project = Project(workspace_id=workspace.id, name="P", aspect_ratio="16:9", budget_limit=0)
    session.add(project)
    await session.flush()
    artifact = Artifact(
        project_id=project.id,
        artifact_type="image",
        object_key=f"tmp/{uuid4().hex}.png",
        content_hash=uuid4().hex * 2,
        mime_type="image/png",
        storage_state="available",
        byte_size=128,
        width=512,
        height=512,
    )
    session.add(artifact)
    await session.commit()
    session.info["selected_workspace_id"] = workspace.id
    return {
        "session": session,
        "owner": owner,
        "project": project,
        "artifact": artifact,
        "service": AssetFromArtifactService(session),
    }


def _request(world) -> AssetFromArtifactRequest:
    return AssetFromArtifactRequest(
        kind="character",
        name="古桥匠人",
        artifact_id=world["artifact"].id,
        description="",
        metadata={},
        reference_role="front_face",
    )


async def test_adoption_with_publication_and_replay(world):
    session, project, actor, source = (
        world["session"], world["project"], world["owner"], world["artifact"],
    )
    await seed_generated_artifact_lineage(session, project=project, owner=actor, artifact=source)
    public = PublicAssetService(session, actor=actor)
    preview = await public.adoption_eligibility(project.id, artifact_id=source.id)
    assert preview.status == "restricted"
    assert preview.generated_member_count == 1
    receipt = await world["service"].create_with_receipt(
        project_id=world["project"].id,
        actor=world["owner"],
        request=_request(world),
        request_key="adopt-1",
        eligibility_fingerprint=preview.eligibility_fingerprint,
        public_display=PublicDisplay(
            name="古桥匠人", description="明代匠人", style_labels=["水墨"]
        ),
    )
    assert receipt.created is True
    assert receipt.accepted_asset_revision == 1
    assert receipt.publication_id is not None
    publication = await public.read(receipt.publication_id)
    assert publication.safe_name == "古桥匠人"
    assert publication.items[0].media_kind == "image"
    assert publication.status == "restricted"
    versions = AssetVersionService(session)
    candidate = await versions.create_candidate_with_receipt(
        project_id=project.id, asset_id=receipt.asset_id, actor=actor,
        expected_asset_version=receipt.accepted_asset_revision, request_key="new-version",
        request_hash="1" * 64, name="新设定",
    )
    latest = await versions.promote_with_receipt(
        project_id=project.id, asset_id=receipt.asset_id,
        version_id=candidate.asset_version_id, actor=actor,
        expected_asset_version=candidate.created_asset_revision, request_key="new-version-adopt",
    )
    replay = await world["service"].create_with_receipt(
        project_id=world["project"].id,
        actor=world["owner"],
        request=_request(world),
        request_key="adopt-1",
        eligibility_fingerprint=preview.eligibility_fingerprint,
        public_display=PublicDisplay(
            name=" 古桥匠人 ", description=" 明代匠人 ", style_labels=["水墨", "水墨"]
        ),
    )
    assert replay == replace(receipt, created=False)
    asset = await session.get(Asset, receipt.asset_id)
    assert asset is not None and asset.current_version_id == latest.asset_version_id
    with pytest.raises(ConflictError) as changed:
        await world["service"].create_with_receipt(
            project_id=project.id, actor=actor, request=_request(world), request_key="adopt-1",
            eligibility_fingerprint=preview.eligibility_fingerprint,
            public_display=PublicDisplay("古桥匠人", "不同的公共描述", ["水墨"]),
        )
    assert changed.value.details["code"] == "ASSET_CREATION_REQUEST_REUSED"


async def test_adoption_without_display_has_no_publication(world):
    receipt = await world["service"].create_with_receipt(
        project_id=world["project"].id,
        actor=world["owner"],
        request=_request(world),
        request_key="adopt-private",
    )
    assert receipt.publication_id is None
    rows, total = await PublicAssetService(
        world["session"], actor=world["owner"]
    ).list()
    assert total == 0


async def test_manual_artifact_cannot_be_published_with_a_display(world):
    with pytest.raises(ValidationAppError) as rejected:
        await world["service"].create_with_receipt(
            project_id=world["project"].id,
            actor=world["owner"],
            request=_request(world),
            request_key="manual",
            public_display=PublicDisplay("手工素材", "", []),
        )
    assert rejected.value.details["code"] == "PUBLIC_DISPLAY_NOT_APPLICABLE"


async def test_only_the_original_formal_promotion_can_qualify_old_experiment_media(world):
    session, project, actor, artifact = (
        world["session"], world["project"], world["owner"], world["artifact"],
    )
    producer = await seed_generated_artifact_lineage(
        session, project=project, owner=actor, artifact=artifact,
    )
    branch = str(uuid4())
    producer.input_snapshot = {
        **producer.input_snapshot, "execution_branch": "experiment", "experiment_id": branch,
    }
    await session.flush()
    publication = PublicAssetService(session, actor=actor)

    async def preview():
        return await publication.adoption_eligibility(project.id, artifact_id=artifact.id)

    assert (await preview()).status == "private"
    reuse = NodeRun(
        project_id=project.id, graph_version_id=producer.graph_version_id,
        graph_node_id=producer.graph_node_id, attempt_no=producer.attempt_no + 1,
        idempotency_key="old-experiment-adoption", input_hash="1" * 64, status="cached",
        created_by=actor.id, result_artifact_id=artifact.id, reused_from_run_id=producer.id,
        input_snapshot={"execution_branch": "formal"},
    )
    session.add(reuse)
    await session.flush()
    assert (await preview()).status == "private"
    reuse.input_snapshot = {
        "execution_branch": "formal", "adopted_candidate_run_id": str(producer.id),
        "adopted_from_experiment_id": branch,
    }
    await session.flush()
    assert (await preview()).generated_member_count == 1


async def test_segmented_voice_uses_exact_shards_and_requires_every_original_receipt(world):
    session, project, actor = world["session"], world["project"], world["owner"]

    async def audio():
        item = Artifact(
            project_id=project.id, artifact_type="audio", mime_type="audio/wav",
            storage_state="available", content_hash=uuid4().hex * 2,
            object_key=f"fixture/{uuid4().hex}.wav", byte_size=64,
        )
        session.add(item)
        await session.flush()
        return item

    asset = Asset(project_id=project.id, kind="audio", name="分段样本", status="draft")
    session.add(asset)
    await session.flush()
    graphs = GraphService(session)
    graph = await graphs.create_graph(
        project_id=project.id, scope_type="asset", scope_entity_id=asset.id,
        template_key="segmented-adoption-fixture", created_by=actor.id,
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
    graph_version = await graphs.publish(
        version_id=graph.current_version_id, published_by=actor.id,
    )
    nodes = (await graphs.materialize_definition(version_id=graph_version.id)).nodes
    target = {"kind": "asset", "id": str(asset.id)}
    snapshot = {"plan_fingerprint": "2" * 64, "target": target}
    segments = []
    item = await audio()
    source = await seed_generated_artifact_lineage(
        session, project=project, owner=actor, artifact=item,
    )
    for index in range(2):
        segment = NodeRun(
            project_id=project.id, graph_version_id=graph_version.id,
            graph_node_id=nodes[f"voice_seg_{index}"].id,
            input_snapshot={
                **snapshot, "segment_index": index,
                "voice_execution": source.input_snapshot["voice_execution"],
            },
            input_hash="3" * 64, idempotency_key=f"frozen-segment-{index}", status="cached",
            created_by=actor.id, reused_from_run_id=source.id, result_artifact_id=item.id,
        )
        session.add(segment)
        await session.flush()
        segments.append((segment, item))
    root = await audio()
    concat = NodeRun(
        project_id=project.id, graph_version_id=graph_version.id,
        graph_node_id=nodes["voice_concat"].id, input_hash="4" * 64, idempotency_key="joined-audio",
        input_snapshot={
            **snapshot, "segment_run_ids": [str(segment.id) for segment, _ in segments],
            "segment_count": 2,
        },
        created_by=actor.id, status="completed", result_artifact_id=root.id,
        output_summary={"artifact_id": str(root.id), "content_hash": root.content_hash},
    )
    # A more recent completion on one upstream node is from another decision.
    newer = NodeRun(
        project_id=project.id, graph_version_id=graph_version.id,
        graph_node_id=nodes["voice_seg_0"].id,
        input_snapshot={}, attempt_no=2, input_hash="5" * 64, idempotency_key="other-segment",
        created_by=actor.id, status="completed", result_artifact_id=segments[0][1].id,
    )
    session.add_all([concat, newer])
    await session.flush()
    root.produced_by_run_id = concat.id
    await session.flush()
    actual = await _segment_artifacts(session, run=concat, node=nodes["voice_concat"])
    assert [run.id for run, _ in actual] == [run.id for run, _ in segments]
    assert not await generated_asset_artifacts(
        session, project_id=project.id, artifact_ids=[root.id],
    )
    concat.output_summary = {
        **concat.output_summary, "segment_count": 2,
        "segments": [
            {
                "node_run_id": str(run.id), "artifact_id": str(item.id),
                "content_hash": item.content_hash,
            }
            for run, item in actual
        ],
    }
    await session.flush()
    proven = await generated_asset_artifacts(session, project_id=project.id, artifact_ids=[root.id])
    assert root.id in proven and not proven[root.id].library_lineage_complete
    segments[0][0].input_snapshot = {
        **segments[0][0].input_snapshot, "voice_execution": {"engine": "pcm-silence"},
    }
    await session.flush()
    assert not await generated_asset_artifacts(
        session, project_id=project.id, artifact_ids=[root.id],
    )
