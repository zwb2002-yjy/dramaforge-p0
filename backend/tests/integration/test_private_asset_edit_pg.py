"""The private asset library, a saved empty-project cut, and real local delivery."""

import math
import struct
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from shutil import which
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
from app.access.models import Project
from app.assets.models import Asset, AssetVersion, AssetVersionReference, Shot
from app.assets.public_asset_models import ProjectPublicAssetLink, PublicAssetPublication
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import ArtifactSourceUse, SourceUseSubject
from app.delivery.models import Export
from app.editing.models import EditSession
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.execution.product_path import execute_media_node_run
from app.production import timeline_renderer
from app.providers.execution_identity import ExecutionIdentityReference, ExecutionIdentitySnapshot
from app.shared.db import set_node_run_rls_context
from app.shared.errors import ValidationAppError
from app.shared.production_source_evidence import (
    PRODUCTION_SOURCE_GRANTS,
    ProductionSourceGrant,
    serialized_grants,
)
from app.storage.minio_store import InMemoryObjectStore, reset_object_store_for_tests
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_asset_adoption_pg import AdoptionWorld, _failure
from test_asset_adoption_pg import world as world
from test_director_agent_http_pg import HttpDatabase
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import _async_url
from test_director_turn_lifecycle_pg import pytestmark as pytestmark
from test_timeline_render_ffmpeg import _decode_whole_file
from tests.fixtures.private_edit_media import write_private_edit_media
from tests.fixtures.public_asset_seed import seed_generated_artifact_lineage, seed_media_run


@dataclass(frozen=True)
class PrivateEdit:
    world: AdoptionWorld
    worker: async_sessionmaker[AsyncSession]
    store: InMemoryObjectStore
    reads: list[str]

    @property
    def project_path(self) -> str:
        return f"/api/v1/projects/{self.world.project.id}"


@dataclass(frozen=True)
class Member:
    asset_id: UUID
    version_id: UUID
    reference_id: UUID
    artifact: Artifact

    def clip_source(self) -> dict[str, str]:
        return {
            "kind": "asset_version",
            "asset_id": str(self.asset_id),
            "asset_version_id": str(self.version_id),
            "asset_version_reference_id": str(self.reference_id),
        }


@pytest.fixture
async def editor(
    world: AdoptionWorld,
    http_database: HttpDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[PrivateEdit]:
    store = reset_object_store_for_tests()
    reads: list[str] = []
    original = store.iter_bytes

    async def observe_private_read(*, object_key: str, **kwargs):
        reads.append(object_key)
        async for chunk in original(object_key=object_key, **kwargs):
            yield chunk

    monkeypatch.setattr(store, "iter_bytes", observe_private_read)

    def observed(method):
        async def read(*, object_key: str, **kwargs):
            reads.append(object_key)
            return await method(object_key=object_key, **kwargs)

        return read

    for method in ("get_size", "get_bytes", "get_range"):
        monkeypatch.setattr(store, method, observed(getattr(store, method)))
    real_renderer = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: real_renderer)
    engine = create_async_engine(
        _async_url(http_database.name),
        connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    try:
        yield PrivateEdit(world, async_sessionmaker(engine, expire_on_commit=False), store, reads)
    finally:
        await engine.dispose()
        reset_object_store_for_tests()


async def _put_source(
    editor: PrivateEdit,
    path: Path,
    *,
    allowed: tuple[str, ...] = ("creation", "export"),
    project: Project | None = None,
) -> Artifact:
    w = editor.world
    project = project or w.project
    kind, mime = {
        ".png": ("image", "image/png"),
        ".mp4": ("video", "video/mp4"),
        ".wav": ("audio", "audio/wav"),
    }[path.suffix]
    stored = await editor.store.put_file(
        object_key=f"projects/{project.id}/private-test/{uuid4()}-{path.name}",
        path=path,
        mime_type=mime,
    )
    async with w.admin() as db:
        artifact = Artifact(
            project_id=project.id,
            artifact_type=kind,
            mime_type=mime,
            storage_state="available",
            object_key=stored.object_key,
            content_hash=stored.content_hash,
            byte_size=stored.byte_size,
            width=160 if kind != "audio" else None,
            height=90 if kind != "audio" else None,
            duration_seconds=None if kind == "image" else Decimal("1.5"),
        )
        db.add(artifact)
        await db.flush()
        if allowed:
            await SourceUseService(db, project=project, actor=w.owner).declare(
                artifact_id=artifact.id,
                allowed_uses=list(allowed),
                statement="合成私有剪辑素材",
                request_key=f"private-edit:{artifact.id}",
            )
        await db.commit()
        return artifact


async def _adopt(editor: PrivateEdit, artifact: Artifact, name: str) -> Member:
    w = editor.world
    decision_key = sha256(name.encode()).hexdigest()[:12]
    response = await w.client.post(
        f"{w.assets}/from-artifact",
        headers={"Idempotency-Key": f"private-edit-adopt:{artifact.id}:{decision_key}"},
        json={
            "artifact_id": str(artifact.id),
            "kind": artifact.artifact_type,
            "reference_role": "primary",
            "name": name,
        },
    )
    assert response.status_code == 201, response.text
    adopted = response.json()
    assert adopted["publication_id"] is None
    version_id = UUID(adopted["asset_version_id"])
    async with w.admin() as db:
        row = (
            await db.scalars(
                select(AssetVersionReference).where(
                    AssetVersionReference.asset_version_id == version_id,
                )
            )
        ).one()
        assert row.artifact_id == artifact.id
        return Member(UUID(adopted["asset_id"]), version_id, row.id, artifact)


async def _add_fixture_member(editor: PrivateEdit, asset: Member, artifact: Artifact) -> Member:
    """Seed an already adopted asset's second member without changing selection APIs."""
    async with editor.world.admin() as db:
        row = AssetVersionReference(
            project_id=asset.artifact.project_id,
            asset_version_id=asset.version_id,
            artifact_id=artifact.id,
            reference_role="primary",
            label="绿图第二成员",
            sort_order=1,
        )
        db.add(row)
        await db.commit()
        return Member(asset.asset_id, asset.version_id, row.id, artifact)


async def _empty_session(editor: PrivateEdit) -> str:
    response = await editor.world.client.post(
        f"{editor.project_path}/edit-sessions",
        json={"name": "私有素材剪辑"},
    )
    assert response.status_code == 201, response.text
    row = response.json()
    assert row["version"] == 1 and row["timeline"]["clips"] == []
    return f"{editor.project_path}/edit-sessions/{row['id']}"


def _timeline(clips: list[dict], *, version: int = 1) -> dict:
    return {"expected_session_version": version, "timeline": {"schema_version": 2, "clips": clips}}


def _clip(member: Member, *, identifier: str, order: int = 1, subtitle: str = "") -> dict:
    return {
        "id": identifier,
        "order": order,
        "source": member.clip_source(),
        "duration_seconds": 0.75,
        "subtitle": subtitle,
    }


async def _receipt(editor: PrivateEdit, session: str, format: str, key: str) -> dict:
    created = await editor.world.client.post(
        f"{session}/exports",
        json={"format": format, "idempotency_key": key},
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _queue(editor: PrivateEdit, receipt: dict) -> dict:
    response = await editor.world.client.post(
        f"{editor.project_path}/exports/{receipt['id']}/render",
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _execute(editor: PrivateEdit, run_id: UUID):
    async with editor.worker() as db:
        assert await db.scalar(text("SELECT current_user")) == "dramaforge_app"
        assert await set_node_run_rls_context(db, node_run_id=run_id) is not None
        result = await execute_media_node_run(db, node_run_id=run_id, store=editor.store)
        await db.commit()
        return result


async def _pixel(path: Path, at: float) -> tuple[int, int, int]:
    ffmpeg = which("ffmpeg")
    assert ffmpeg is not None
    pixel, _ = await timeline_renderer._run(
        [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            str(at),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "crop=16:16:(iw-16)/2:(ih-16)/2,scale=1:1",
            "-pix_fmt",
            "rgb24",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        timeout=20,
    )
    assert len(pixel) == 3
    return pixel[0], pixel[1], pixel[2]


async def _tone_ratio(path: Path) -> float:
    ffmpeg = which("ffmpeg")
    assert ffmpeg is not None
    raw, _ = await timeline_renderer._run(
        [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            "0.95",
            "-i",
            str(path),
            "-t",
            "0.2",
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "pipe:1",
        ],
        timeout=20,
    )
    samples = [value for (value,) in struct.iter_unpack("<h", raw)]
    assert len(samples) >= 3000

    def strength(frequency: int) -> float:
        angle = 2 * math.pi * frequency / 16000
        return math.hypot(
            sum(sample * math.sin(angle * index) for index, sample in enumerate(samples)),
            sum(sample * math.cos(angle * index) for index, sample in enumerate(samples)),
        )

    selected, original = strength(880), strength(220)
    assert selected > 100_000
    return selected / max(1.0, original)


async def test_only_selected_private_members_render_to_real_mp4_srt_from_an_empty_project(
    editor: PrivateEdit,
    tmp_path: Path,
    record_property,
):
    w = editor.world
    session = await _empty_session(editor)
    empty = await w.client.post(
        f"{session}/exports", json={"format": "mp4", "idempotency_key": "empty"}
    )
    _failure(empty, 422, "EMPTY_TIMELINE")
    async with w.admin() as db:
        assert (
            await db.scalar(select(func.count(Export.id)).where(Export.project_id == w.project.id))
            == 0
        )

    media = await write_private_edit_media(tmp_path / "sources")
    red = await _adopt(editor, await _put_source(editor, media["red.png"]), "项目插画")
    green = await _add_fixture_member(editor, red, await _put_source(editor, media["green.png"]))
    blue = await _adopt(editor, await _put_source(editor, media["blue.mp4"]), "项目视频")
    voice = await _adopt(editor, await _put_source(editor, media["alternate.wav"]), "项目配音")
    sources = await w.client.get(f"{editor.project_path}/editing/asset-sources")
    assert sources.status_code == 200, sources.text
    assert sources.json()["next_cursor"] is None
    by_id = {row["asset_version_reference_id"]: row for row in sources.json()["items"]}
    assert set(by_id) == {str(member.reference_id) for member in (red, green, blue, voice)}
    for member in (red, green, blue, voice):
        eligible = by_id[str(member.reference_id)]
        assert eligible["asset_version_id"] == str(member.version_id)
        assert eligible["artifact_id"] == str(member.artifact.id)
        assert eligible["media_kind"] == member.artifact.artifact_type
    visual_ids = []
    cursor = None
    for _ in range(3):
        params = {"slot": "visual", "limit": "1"}
        if cursor is not None:
            params["cursor"] = cursor
        page = await w.client.get(f"{editor.project_path}/editing/asset-sources", params=params)
        assert page.status_code == 200, page.text
        [item] = page.json()["items"]
        visual_ids.append(item["asset_version_reference_id"])
        cursor = page.json()["next_cursor"]
    assert cursor is None and set(visual_ids) == {
        str(member.reference_id) for member in (red, green, blue)
    }
    audio_picker = await w.client.get(
        f"{editor.project_path}/editing/asset-sources",
        params={"slot": "audio"},
    )
    assert audio_picker.status_code == 200, audio_picker.text
    assert audio_picker.json() == {"items": [by_id[str(voice.reference_id)]], "next_cursor": None}

    clips = [
        _clip(green, identifier="still", subtitle="绿图展示"),
        {
            **_clip(blue, identifier="motion", order=2, subtitle="蓝色视频"),
            "source_in_seconds": 0.25,
            "source_out_seconds": 1.0,
            "audio_source": voice.clip_source(),
        },
    ]
    request = _timeline(clips)
    preview = await w.client.post(f"{session}/preview-plan", json=request)
    assert preview.status_code == 200, preview.text
    preview_plan = preview.json()
    assert preview_plan["duration_ms"] == 1500
    assert (await w.client.get(session)).json()["timeline"]["clips"] == []
    assert editor.reads == []
    saved = await w.client.patch(f"{session}/timeline", json=request)
    assert saved.status_code == 200, saved.text
    cut = saved.json()
    assert cut["version"] == 2
    still, motion = cut["timeline"]["clips"]
    assert still["selection_snapshot"]["artifact_id"] == str(green.artifact.id)
    assert still["selection_snapshot"]["artifact_hash"] == green.artifact.content_hash
    assert motion["selection_snapshot"]["artifact_id"] == str(blue.artifact.id)
    assert motion["audio_selection_snapshot"]["artifact_id"] == str(voice.artifact.id)
    assert motion["audio_selection_snapshot"]["artifact_hash"] == voice.artifact.content_hash
    assert editor.reads == []
    for url, member in (
        (preview_plan["clips"][0]["visual_preview_url"], green),
        (preview_plan["clips"][1]["audio_preview_url"], voice),
    ):
        assert url
        private_bytes = await w.client.get(url)
        assert private_bytes.status_code == 200
        assert sha256(private_bytes.content).hexdigest() == member.artifact.content_hash

    receipts: dict[str, dict] = {}
    downloaded: dict[str, bytes] = {}
    for format in ("mp4", "srt"):
        receipt = await _receipt(editor, session, format, f"private-{format}")
        assert receipt["timeline_version"] == 2
        queued = await _queue(editor, receipt)
        await _execute(editor, UUID(queued["node_run_id"]))
        delivery = f"{editor.project_path}/exports/{receipt['id']}/content"
        content = await w.client.get(delivery)
        assert content.status_code == 200
        downloaded[format] = content.content
        response = await w.client.post(
            f"{session}/exports",
            json={"format": format, "idempotency_key": f"private-{format}"},
        )
        assert response.status_code == 200, response.text
        receipts[format] = response.json()
        assert receipts[format]["id"] == receipt["id"] and receipts[format]["status"] == "completed"
    assert red.artifact.object_key not in editor.reads
    assert {member.artifact.object_key for member in (green, blue, voice)} <= set(editor.reads)

    mp4 = tmp_path / "private-edit.mp4"
    mp4.write_bytes(downloaded["mp4"])
    (tmp_path / "private-edit.srt").write_bytes(downloaded["srt"])
    assert await _decode_whole_file(mp4) == ""
    probe = await timeline_renderer._probe(mp4)
    assert abs(float(probe["format"]["duration"]) - 1.5) < 0.1
    assert {stream["codec_name"] for stream in probe["streams"]} >= {"h264", "aac"}
    for time in (0.15, 0.65):
        red_value, green_value, blue_value = await _pixel(mp4, time)
        assert green_value > 90 and max(red_value, blue_value) < 45
    red_value, green_value, blue_value = await _pixel(mp4, 1.15)
    assert blue_value > 150 and max(red_value, green_value) < 45
    tone_ratio = await _tone_ratio(mp4)
    assert tone_ratio > 12
    record_property("duration_seconds", probe["format"]["duration"])
    record_property("source_blue_sha256", blue.artifact.content_hash)
    record_property("selected_tone_to_original_ratio", round(tone_ratio, 3))
    subtitles = downloaded["srt"].decode("utf-8-sig").replace("\r\n", "\n")
    assert "00:00:00,000 --> 00:00:00,750\n绿图展示" in subtitles
    assert "00:00:00,750 --> 00:00:01,500\n蓝色视频" in subtitles

    advanced_photo = await w.client.post(
        f"{w.assets}/from-artifact",
        headers={"Idempotency-Key": "advance-image-asset-after-cut"},
        json={
            "kind": "image",
            "name": "项目插画",
            "artifact_id": str(red.artifact.id),
            "target_asset_id": str(red.asset_id),
            "expected_asset_version": 1,
        },
    )
    assert advanced_photo.status_code == 201, advanced_photo.text
    old_picker_url = by_id[str(green.reference_id)]["preview_url"]
    assert (await w.client.get(old_picker_url)).status_code == 404
    changed = [{**clips[0], "subtitle": "下一次保存的新字幕"}, clips[1]]
    saved_history = await w.client.post(
        f"{session}/preview-plan", json=_timeline(changed, version=2)
    )
    assert saved_history.status_code == 200, saved_history.text
    retained_url = saved_history.json()["clips"][0]["visual_preview_url"]
    retained_bytes = await w.client.get(retained_url)
    assert retained_bytes.status_code == 200
    assert sha256(retained_bytes.content).hexdigest() == green.artifact.content_hash
    assert (
        await w.client.patch(f"{session}/timeline", json=_timeline(changed, version=2))
    ).status_code == 200
    await _permit(editor, voice)
    refused_new_export = await w.client.post(
        f"{session}/exports",
        json={"format": "mp4", "idempotency_key": "new-after-revocation"},
    )
    _failure(refused_new_export, 422, "SOURCE_USE_BLOCKED")
    for format, receipt in receipts.items():
        request = {"format": format, "idempotency_key": f"private-{format}"}
        again = await w.client.post(f"{session}/exports", json=request)
        assert again.status_code == 200 and again.json() == receipt, again.text
        same = await w.client.get(f"{editor.project_path}/exports/{receipt['id']}/content")
        assert (
            same.status_code == 200
            and sha256(same.content).digest() == sha256(downloaded[format]).digest()
        )
        record_property(f"{format}_sha256", sha256(same.content).hexdigest())
    assert (
        sha256(await editor.store.get_bytes(object_key=blue.artifact.object_key)).hexdigest()
        == blue.artifact.content_hash
    )
    async with w.admin() as db:
        operations = list(
            await db.scalars(
                select(ProviderOperation)
                .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
                .where(NodeRun.project_id == w.project.id)
            )
        )
        assert len(operations) == 2 and all(
            row.actual_provider == "local_ffmpeg" for row in operations
        )
        media_by_id = {member.artifact.id: member for member in (green, blue, voice)}
        lineage = (
            await db.execute(
                select(ArtifactSourceUse, SourceUseSubject.artifact_id)
                .join(SourceUseSubject, SourceUseSubject.id == ArtifactSourceUse.source_subject_id)
                .where(ArtifactSourceUse.artifact_id == UUID(receipts["mp4"]["result_artifact_id"]))
            )
        ).all()
        assert {artifact_id for _, artifact_id in lineage} == set(media_by_id)
        render_id = UUID(receipts["mp4"]["manifest"]["render_node_run_id"])
        run = await db.get(NodeRun, render_id)
        assert run is not None
        frozen = {
            grant["selection"]["artifact_id"]: grant
            for grant in run.input_snapshot["private_source_grants"]
        }
        for edge, artifact_id in lineage:
            member = media_by_id[artifact_id]
            assert edge.source_access_kind == "private" and edge.source_project_id == w.project.id
            assert edge.access_basis == {} and edge.consumer_node_run_id == run.id
            grant = frozen[str(artifact_id)]
            assert grant["selection"]["source"]["asset_version_reference_id"] == str(
                member.reference_id
            )
            assert grant["selection"]["artifact_hash"] == member.artifact.content_hash
            assert grant["source_revisions"][str(edge.source_subject_id)] == str(
                edge.source_revision_id
            )
        assert (
            await db.scalar(select(func.count(Shot.id)).where(Shot.project_id == w.project.id)) == 0
        )
        assert (
            await db.scalar(
                select(func.count(PublicAssetPublication.id)).where(
                    PublicAssetPublication.source_project_id == w.project.id,
                )
            )
            == 0
        )
        assert (
            await db.scalar(
                select(func.count(ProjectPublicAssetLink.id)).where(
                    ProjectPublicAssetLink.project_id == w.project.id,
                )
            )
            == 0
        )


async def _seed_member(editor: PrivateEdit, artifact: Artifact, *, formal: bool) -> Member:
    async with editor.world.admin() as db:
        asset = Asset(
            project_id=artifact.project_id,
            kind=artifact.artifact_type,
            name=f"Source {artifact.id}",
            status="active" if formal else "draft",
            version=1,
        )
        db.add(asset)
        await db.flush()
        version = AssetVersion(
            project_id=asset.project_id,
            asset_id=asset.id,
            kind=asset.kind,
            name=asset.name,
            version_number=1,
            status="formal" if formal else "candidate",
            created_by=editor.world.owner.id,
        )
        db.add(version)
        await db.flush()
        if formal:
            asset.current_version_id = version.id
        member = AssetVersionReference(
            project_id=asset.project_id,
            asset_version_id=version.id,
            artifact_id=artifact.id,
            reference_role="primary",
        )
        db.add(member)
        await db.commit()
        return Member(asset.id, version.id, member.id, artifact)


async def _permit(editor: PrivateEdit, member: Member, *uses: str) -> None:
    w = editor.world
    async with w.admin() as db:
        service = SourceUseService(db, project=w.project, actor=w.owner)
        subject = await service.find_subject(artifact_id=member.artifact.id)
        assert subject is not None
        await service.declare(
            artifact_id=member.artifact.id,
            allowed_uses=list(uses),
            state="declared" if uses else "revoked",
            statement="剪辑验收变更用途",
            request_key=str(uuid4()),
            expected_version=subject.version,
        )
        await db.commit()


async def test_private_selection_and_render_recheck_current_scope_and_source_permissions(
    editor: PrivateEdit,
    tmp_path: Path,
):
    w = editor.world
    session = await _empty_session(editor)
    media = await write_private_edit_media(tmp_path / "scope-sources")
    allowed_image = await _adopt(editor, await _put_source(editor, media["green.png"]), "合规图片")
    no_permission = await _adopt(
        editor,
        await _put_source(editor, media["red.png"], allowed=("research",)),
        "仅准许研究",
    )
    allowed_video = await _adopt(
        editor,
        await _put_source(editor, media["blue.mp4"], allowed=("creation",)),
        "仅准许剪辑",
    )
    permitted_audio = await _adopt(
        editor, await _put_source(editor, media["alternate.wav"]), "音轨"
    )
    # Old AssetVersion selections are meaningful only while their frozen facts remain valid.
    old_media = await _adopt(editor, allowed_image.artifact, "素材已换版")
    replaced = await w.client.post(
        f"{w.assets}/from-artifact",
        headers={"Idempotency-Key": "replace-old-edit-source"},
        json={
            "target_asset_id": str(old_media.asset_id),
            "expected_asset_version": 1,
            "artifact_id": str(no_permission.artifact.id),
            "name": "素材已换版",
            "kind": "image",
        },
    )
    assert replaced.status_code == 201, replaced.text
    candidate = await _seed_member(editor, allowed_image.artifact, formal=False)
    original_shot_video = tmp_path / "previous-shot-formal.mp4"
    ffmpeg = which("ffmpeg")
    assert ffmpeg
    await timeline_renderer._run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=yellow:s=160x90:r=24:d=1.5",
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            str(original_shot_video),
        ],
        timeout=15,
    )
    shot_artifact = await _put_source(editor, original_shot_video)
    async with w.admin() as db:
        stored_candidate = await db.get(Artifact, shot_artifact.id)
        assert stored_candidate is not None
        first_run = await seed_media_run(
            db,
            project=w.project,
            owner=w.owner,
            artifact=stored_candidate,
            node_type="video",
        )
        shot_id = UUID(str(first_run.input_snapshot["shot_id"]))
        shot = await db.get(Shot, shot_id)
        assert shot is not None
        shot.formal_video_artifact_id = stored_candidate.id
        await db.commit()
    independent = await _adopt(editor, shot_artifact, "独立采用的原正式视频")
    async with w.admin() as db:
        shot = await db.get(Shot, shot_id)
        new_media = await db.get(Artifact, allowed_video.artifact.id)
        current_node = await db.get(GraphNode, first_run.graph_node_id)
        assert shot is not None and new_media is not None and current_node is not None
        next_run = NodeRun(
            project_id=w.project.id,
            graph_node_id=first_run.graph_node_id,
            graph_version_id=first_run.graph_version_id,
            attempt_no=first_run.attempt_no + 1,
            status="completed",
            result_artifact_id=new_media.id,
            idempotency_key="next-formal-shot-fixture",
            input_hash=sha256(b"next formal").hexdigest(),
            input_snapshot=dict(first_run.input_snapshot),
            created_by=w.owner.id,
            output_summary={
                "artifact_id": str(new_media.id),
                "content_hash": new_media.content_hash,
            },
        )
        db.add(next_run)
        await db.flush()
        new_media.produced_by_run_id = next_run.id
        current_node.latest_successful_run_id = next_run.id
        shot.formal_video_artifact_id = new_media.id
        foreign = Project(
            workspace_id=w.project.workspace_id,
            name="另一同工作区项目",
            aspect_ratio="16:9",
            budget_limit=0,
        )
        db.add(foreign)
        await db.commit()
    foreign_clip = await _seed_member(
        editor,
        await _put_source(editor, media["green.png"], project=foreign),
        formal=True,
    )

    good = _clip(allowed_image, identifier="image")
    missing_member = {
        key: value
        for key, value in allowed_image.clip_source().items()
        if key != "asset_version_reference_id"
    }
    forbidden = (
        (_clip(foreign_clip, identifier="foreign"), "EDIT_SOURCE_NOT_ADOPTED"),
        (_clip(candidate, identifier="candidate"), "EDIT_SOURCE_NOT_ADOPTED"),
        (_clip(old_media, identifier="historical"), "EDIT_SOURCE_NOT_ADOPTED"),
        (_clip(no_permission, identifier="no-permission"), "SOURCE_USE_BLOCKED"),
        (
            {
                **_clip(independent, identifier="original-shot-formal"),
                "source": {
                    "kind": "shot_formal",
                    "shot_id": str(shot_id),
                    "artifact_id": str(shot_artifact.id),
                },
            },
            "EDIT_SOURCE_NOT_FORMAL",
        ),
        (
            {
                **_clip(independent, identifier="not-an-adopted-version"),
                "source": {
                    **independent.clip_source(),
                    "asset_id": str(shot_id),
                },
            },
            "EDIT_SOURCE_NOT_ADOPTED",
        ),
        (_clip(permitted_audio, identifier="audio-as-video"), "EDIT_SOURCE_NO_MEDIA"),
        (
            {
                **good,
                "source": {
                    **allowed_image.clip_source(),
                    "asset_version_reference_id": str(allowed_video.reference_id),
                },
            },
            "EDIT_SOURCE_NO_MEDIA",
        ),
        ({**good, "source": missing_member}, "EDIT_TIMELINE_INVALID"),
        ({**good, "source_in_seconds": 0.25}, "EDIT_TIMELINE_INVALID"),
        ({**good, "source_out_seconds": 0.25}, "EDIT_TIMELINE_INVALID"),
    )
    for clip, error in forbidden:
        draft = _timeline([clip])
        _failure(await w.client.post(f"{session}/preview-plan", json=draft), 422, error)
        _failure(await w.client.patch(f"{session}/timeline", json=draft), 422, error)
    assert (await w.client.get(session)).json()["version"] == 1
    sources = await w.client.get(f"{editor.project_path}/editing/asset-sources")
    assert sources.status_code == 200, sources.text
    previews = {
        row["asset_version_reference_id"]: row["preview_url"] for row in sources.json()["items"]
    }
    assert set(previews) == {
        str(member.reference_id)
        for member in (allowed_image, allowed_video, permitted_audio, independent)
    }
    for member in (foreign_clip, candidate, old_media, no_permission):
        forged = urlencode(
            {
                "edit_asset_version_reference_id": str(member.reference_id),
                "edit_content_hash": member.artifact.content_hash,
            }
        )
        wrong_bytes = await w.client.get(
            f"{editor.project_path}/artifacts/{member.artifact.id}/content?{forged}",
        )
        assert wrong_bytes.status_code == 404
    assert editor.reads == []

    reviewed = _timeline(
        [
            _clip(independent, identifier="preserved-asset"),
            _clip(allowed_video, identifier="approved-edit", order=2),
        ]
    )
    assert (await w.client.post(f"{session}/preview-plan", json=reviewed)).status_code == 200
    accepted = await w.client.patch(f"{session}/timeline", json=reviewed)
    assert accepted.status_code == 200, accepted.text
    selected = accepted.json()["timeline"]["clips"][0]["selection_snapshot"]
    assert selected["artifact_id"] == str(shot_artifact.id)
    export_body = {"format": "mp4", "idempotency_key": "private-permissions"}
    _failure(await w.client.post(f"{session}/exports", json=export_body), 422, "SOURCE_USE_BLOCKED")
    await _permit(editor, allowed_video, "creation", "export")
    export = await _receipt(editor, session, "mp4", "private-permissions")
    render = f"{editor.project_path}/exports/{export['id']}/render"
    await _permit(editor, allowed_video, "creation")
    _failure(await w.client.post(render), 422, "SOURCE_USE_BLOCKED")
    await _permit(editor, allowed_video, "creation", "export")
    queued = await _queue(editor, export)
    await _permit(editor, allowed_video)
    assert (await w.client.get(previews[str(allowed_video.reference_id)])).status_code == 404

    with pytest.raises(ValidationAppError) as rejected:
        await _execute(editor, UUID(queued["node_run_id"]))
    assert rejected.value.details["code"] == "SOURCE_USE_BLOCKED"
    assert editor.reads == []
    async with w.admin() as db:
        row = await db.get(Export, UUID(export["id"]))
        assert row is not None and row.result_artifact_id is None
        assert (
            await db.scalar(
                select(func.count(ProviderOperation.id))
                .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
                .where(NodeRun.project_id == w.project.id)
            )
            == 0
        )
        # The rejected render cannot enqueue a second attempt or rewrite source production.
        assert (
            await db.scalar(
                select(func.count(NodeRun.id)).where(NodeRun.project_id == w.project.id)
            )
            == 3
        )
        assert (
            await db.scalar(
                select(func.count(ProjectPublicAssetLink.id)).where(
                    ProjectPublicAssetLink.project_id == w.project.id,
                )
            )
            == 0
        )


async def _seed_generated_private_member(
    editor: PrivateEdit,
    artifact: Artifact,
    *,
    reference: Artifact | None = None,
    omit_frozen_inputs: bool = False,
) -> tuple[Member, UUID]:
    """Seed prior local adoption and the original synthetic production receipt."""
    w = editor.world
    member = await _seed_member(editor, artifact, formal=True)
    async with w.admin() as db:
        result = await db.get(Artifact, artifact.id)
        assert result is not None
        run = await seed_generated_artifact_lineage(
            db,
            project=w.project,
            owner=w.owner,
            artifact=result,
            asset_id=member.asset_id,
        )
        if reference is not None or omit_frozen_inputs:
            operation = (
                await db.scalars(
                    select(ProviderOperation).where(
                        ProviderOperation.node_run_id == run.id,
                    )
                )
            ).one()
            identity = ExecutionIdentitySnapshot.model_validate(
                run.input_snapshot["execution_identity"]
            )
            source_evidence = {}
            if reference is None:
                frozen = identity.model_dump(mode="json", exclude={"resolved_references"})
                artifact_ids = []
            else:
                picked = ExecutionIdentityReference(
                    role="reference_image",
                    artifact_id=reference.id,
                    mime_type=reference.mime_type,
                    fingerprint=reference.content_hash,
                )
                frozen = identity.model_copy(update={"resolved_references": [picked]}).model_dump(
                    mode="json"
                )
                artifact_ids = [str(reference.id)]
                subject = await SourceUseService(db, project=w.project, actor=w.owner).find_subject(
                    artifact_id=reference.id,
                )
                assert subject is not None and subject.current_revision_id is not None
                source_evidence[PRODUCTION_SOURCE_GRANTS] = serialized_grants(
                    [
                        ProductionSourceGrant(
                            artifact_id=reference.id,
                            content_hash=reference.content_hash,
                            role=picked.role,
                            input_role="reference:0",
                            source_revisions={subject.id: subject.current_revision_id},
                        )
                    ]
                )
            run.input_snapshot = {
                **run.input_snapshot,
                "execution_identity": frozen,
                **source_evidence,
            }
            operation.selection_plan = {
                **(operation.selection_plan or {}),
                "execution_identity": frozen,
            }
            operation.request_summary = {
                **operation.request_summary,
                **source_evidence,
                "execution_identity": frozen,
                "reference_artifact_ids": artifact_ids,
            }
        await db.commit()
        return member, run.id


async def _extend_dependencies(
    editor: PrivateEdit,
    start: UUID,
    producer: UUID,
    depths: range,
) -> UUID:
    """Build a finite same-project source chain with current valid declarations."""
    w = editor.world
    cursor = start
    async with w.admin() as db:
        uses = SourceUseService(db, project=w.project, actor=w.owner)
        for depth in depths:
            # The one-pixel portable pixmap gives each synthetic upstream source its own bytes.
            blob = await editor.store.put_bytes(
                object_key=f"projects/{w.project.id}/depth/{depth}.ppm",
                data=b"P6\n1 1\n255\n" + bytes((depth, 42, 176)),
                mime_type="image/x-portable-pixmap",
            )
            parent = Artifact(
                project_id=w.project.id,
                artifact_type="image",
                storage_state="available",
                mime_type=blob.mime_type,
                byte_size=blob.byte_size,
                content_hash=blob.content_hash,
                object_key=blob.object_key,
                width=1,
                height=1,
            )
            db.add(parent)
            await db.flush()
            grant = await uses.declare(
                artifact_id=parent.id,
                allowed_uses=["creation", "export"],
                statement="合成依赖深度",
                request_key=f"i9-depth:{depth}",
            )
            await uses.record_artifact_source_use(
                artifact_id=cursor,
                source_subject_id=grant.subject_id,
                source_revision_id=grant.id,
                source_project_id=w.project.id,
                consumer_node_run_id=producer,
                input_role="visual",
            )
            cursor = parent.id
        await db.commit()
    return cursor


async def test_private_adopted_material_rejects_missing_or_overlong_source_lineage(
    editor: PrivateEdit,
    tmp_path: Path,
):
    w = editor.world
    session = await _empty_session(editor)
    media = await write_private_edit_media(tmp_path / "lineage-sources")
    upstream_path = tmp_path / "frozen-reference.png"
    unknown_path = tmp_path / "unknown-origin.png"
    ffmpeg = which("ffmpeg")
    assert ffmpeg
    for path, color in ((upstream_path, "white"), (unknown_path, "black")):
        await timeline_renderer._run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=160x90",
                "-frames:v",
                "1",
                "-threads:v",
                "1",
                str(path),
            ],
            timeout=15,
        )
    parent = await _put_source(editor, upstream_path)
    native, _ = await _seed_generated_private_member(
        editor,
        await _put_source(editor, media["green.png"], allowed=()),
    )
    unknown, _ = await _seed_generated_private_member(
        editor,
        await _put_source(editor, unknown_path, allowed=()),
        omit_frozen_inputs=True,
    )
    legacy = await _adopt(
        editor,
        await _put_source(editor, media["alternate.wav"], allowed=()),
        "旧导入音轨",
    )
    incomplete, incomplete_run = await _seed_generated_private_member(
        editor,
        await _put_source(editor, media["red.png"]),
        reference=parent,
    )
    bounded = await _adopt(editor, await _put_source(editor, media["blue.mp4"]), "本地闭包深度")
    async with w.admin() as db:
        local_media = await db.get(Artifact, bounded.artifact.id)
        assert local_media is not None
        local_run = await seed_media_run(
            db,
            project=w.project,
            owner=w.owner,
            artifact=local_media,
            node_type="composite",
            asset_id=bounded.asset_id,
        )
        bounded_run = local_run.id
        await db.commit()
    preview_path = f"{session}/preview-plan"
    native_request = _timeline([_clip(native, identifier="native")])
    derived_request = _timeline([_clip(incomplete, identifier="derived")])
    native_preview = await w.client.post(preview_path, json=native_request)
    assert native_preview.status_code == 200, native_preview.text
    legacy_clip = {**_clip(native, identifier="native"), "audio_source": legacy.clip_source()}
    for unreviewed in (
        _timeline([legacy_clip]),
        _timeline([_clip(unknown, identifier="unknown-origin")]),
    ):
        _failure(await w.client.post(preview_path, json=unreviewed), 422, "SOURCE_USE_BLOCKED")
        _failure(
            await w.client.patch(f"{session}/timeline", json=unreviewed), 422, "SOURCE_USE_BLOCKED"
        )
    derived_preview = await w.client.post(preview_path, json=derived_request)
    _failure(derived_preview, 422, "SOURCE_USE_BLOCKED")
    _failure(
        await w.client.patch(f"{session}/timeline", json=derived_request), 422, "SOURCE_USE_BLOCKED"
    )
    listed = await w.client.get(f"{editor.project_path}/editing/asset-sources")
    assert listed.status_code == 200, listed.text
    choices = {row["asset_version_reference_id"] for row in listed.json()["items"]}
    assert str(native.reference_id) in choices
    assert not {str(member.reference_id) for member in (incomplete, unknown, legacy)} & choices

    async with w.admin() as db:
        service = SourceUseService(db, project=w.project, actor=w.owner)
        recorded = await service.find_subject(artifact_id=parent.id)
        assert recorded is not None and recorded.current_revision_id is not None
        await service.record_artifact_source_use(
            artifact_id=incomplete.artifact.id,
            source_subject_id=recorded.id,
            source_revision_id=recorded.current_revision_id,
            source_project_id=w.project.id,
            consumer_node_run_id=incomplete_run,
            input_role="reference:0",
        )
        await db.commit()
    repaired_preview = await w.client.post(preview_path, json=derived_request)
    assert repaired_preview.status_code == 200, repaired_preview.text

    leaf = await _extend_dependencies(editor, bounded.artifact.id, bounded_run, range(1, 30))
    bounded_request = _timeline([_clip(bounded, identifier="depth")])
    within_limit = await w.client.post(preview_path, json=bounded_request)
    assert within_limit.status_code == 200, within_limit.text
    await _extend_dependencies(editor, leaf, bounded_run, range(30, 35))
    exceeded = await w.client.post(preview_path, json=bounded_request)
    _failure(exceeded, 422, "SOURCE_USE_BLOCKED")
    assert editor.reads == []
    assert (await w.client.get(session)).json()["version"] == 1

    saved_native = await w.client.patch(f"{session}/timeline", json=native_request)
    assert saved_native.status_code == 200, saved_native.text
    async with w.admin() as db:
        # Reconstruct a prior persisted Save made before unreviewed sources were blocked.
        row = await db.get(EditSession, UUID(session.rsplit("/", 1)[1]))
        assert row is not None and row.version == 2
        clip = row.timeline["clips"][0]
        row.timeline = {
            **row.timeline,
            "clips": [
                {
                    **clip,
                    "audio_source": legacy.clip_source(),
                    "audio_selection_snapshot": {
                        "kind": "asset_version",
                        "identity": legacy.clip_source(),
                        "media_kind": "audio",
                        "artifact_id": str(legacy.artifact.id),
                        "artifact_hash": legacy.artifact.content_hash,
                    },
                }
            ],
        }
        await db.commit()
    refused_export = await w.client.post(
        f"{session}/exports",
        json={"format": "mp4", "idempotency_key": "old-save-new-export"},
    )
    _failure(refused_export, 422, "SOURCE_USE_BLOCKED")
    async with w.admin() as db:
        assert (
            await db.scalar(select(func.count(Export.id)).where(Export.project_id == w.project.id))
            == 0
        )
        await SourceUseService(db, project=w.project, actor=w.owner).declare(
            artifact_id=legacy.artifact.id,
            allowed_uses=["creation", "export"],
            statement="明确批准旧私有音轨用于剪辑导出",
            request_key="review-legacy-audio",
        )
        await db.commit()
    reviewed_preview = await w.client.post(preview_path, json=_timeline([legacy_clip], version=2))
    assert reviewed_preview.status_code == 200, reviewed_preview.text
    private_url = reviewed_preview.json()["clips"][0]["audio_preview_url"]
    reviewed_bytes = await w.client.get(private_url)
    assert reviewed_bytes.status_code == 200
    assert sha256(reviewed_bytes.content).hexdigest() == legacy.artifact.content_hash
