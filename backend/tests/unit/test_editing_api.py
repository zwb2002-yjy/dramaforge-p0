"""P9-03A project-scoped EditingAdapter HTTP lifecycle tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.models import Asset, AssetVersion, Episode, Scene, Shot
from app.config import clear_settings_cache, get_settings
from app.director.proposal_models import DirectorProposal, DirectorProposalItem
from app.events.models import EventLog, OutboxEvent
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.main import create_app
from app.production.models import GraphVersion, ProductionGraph
from app.production.service import GraphService
from app.shared.base import Base
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture()
def api() -> Iterator[tuple[TestClient, async_sessionmaker[AsyncSession]]]:
    clear_settings_cache()
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    def run(coro: Any) -> Any:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    async def prepare() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    run(prepare())

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app = create_app(get_settings())
    app.dependency_overrides[get_session] = override_session
    with TestClient(app) as client:
        yield client, factory
    app.dependency_overrides.clear()
    run(engine.dispose())


def _run(factory: async_sessionmaker[AsyncSession], coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _csrf(client: TestClient) -> str:
    return str(client.get("/api/v1/auth/csrf").json()["csrf_token"])


def test_draft_preview_shares_export_clock_without_saving_or_creating(api) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Draft playback")
    _run(factory, _seed_formal_facts(factory, project_id))

    async def make_available() -> None:
        async with factory() as db:
            for artifact in (
                await db.scalars(select(Artifact).where(Artifact.project_id == UUID(project_id)))
            ).all():
                artifact.storage_state = "available"
            await db.commit()

    _run(factory, make_available())
    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    original = created.json()
    session_id = original["id"]
    clip = {
        **original["timeline"]["clips"][0],
        "source_in_seconds": 0.4,
        "source_out_seconds": 1.6,
        "duration_seconds": 0.6,
        "subtitle": " 第一行\n\n第二行 ",
        "muted": True,
        "audio_volume": 0.25,
    }
    timeline = {"clips": [clip], "metadata": {}}
    before = _run(factory, _formal_snapshot(factory, project_id))
    path = f"/api/v1/projects/{project_id}/edit-sessions/{session_id}"
    preview = client.post(
        path + "/preview-plan",
        json={"timeline": timeline, "expected_session_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["duration_ms"] == 600
    assert plan["clips"][0] == {
        "clip_id": clip["id"],
        "video_artifact_id": clip["artifact_id"],
        "visual_media_kind": "video",
        "visual_preview_url": None,
        "audio_preview_url": None,
        "start_ms": 0,
        "end_ms": 600,
        "source_in_ms": 400,
        "source_out_ms": 1600,
        "duration_ms": 600,
        "subtitle_text": "第一行\n第二行",
        "audio_artifact_id": None,
        "audio_state": "muted",
        "video_public_ref": None,
        "audio_public_ref": None,
        "audio_volume": 0.25,
    }
    assert plan["unsupported"] == []
    assert client.get(path).json() == original
    assert _run(factory, _formal_snapshot(factory, project_id)) == before
    saved = client.patch(
        path + "/timeline",
        json={"timeline": timeline, "expected_session_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["timeline"] == timeline
    stale = client.post(
        path + "/preview-plan",
        json={"timeline": timeline, "expected_session_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert stale.status_code == 422
    assert stale.json()["details"]["code"] == "TIMELINE_VERSION_MISMATCH"
    timeline["clips"][0]["audio_volume"] = 1.01
    invalid = client.patch(
        path + "/timeline",
        json={"timeline": timeline, "expected_session_version": 2},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert invalid.status_code == 422
    assert invalid.json()["details"]["code"] == "INVALID_TIMELINE_AUDIO_VOLUME"
    assert client.get(path).json()["version"] == 2


@pytest.mark.parametrize(
    ("scenario", "voice_seconds", "status"),
    [
        ("normal", "2.200", "extend"),
        ("still", "2.200", "extend"),
        ("normal", "1.900", "fits"),
        ("normal", "3.000", "picture_too_short"),
        ("normal", None, "unavailable"),
        ("retimed", "2.200", "manual"),
        ("crossfade_after", "2.200", "manual"),
        ("muted", "2.200", "unavailable"),
        ("revoked", "2.200", "unavailable"),
    ],
)
def test_editing_voice_fit_is_an_exact_read_only_draft_preview(
    api, scenario: str, voice_seconds: str | None, status: str,
) -> None:
    from app.assets.models import AssetVersionReference
    from app.assets.source_use import SourceUseService
    from app.delivery.models import Export

    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Fit existing narration")
    media_kind = "image" if scenario == "still" else "video"
    headers = {CSRF_HEADER: _csrf(client)}
    prefix = f"/api/v1/projects/{project_id}/edit-sessions"
    created = client.post(prefix, json={}, headers=headers)
    assert created.status_code == 201, created.text

    async def existing_media() -> tuple[dict[str, str], str]:
        async with factory() as db:
            project = await db.get(Project, UUID(project_id))
            assert project is not None
            workspace = await db.get(Workspace, project.workspace_id)
            assert workspace is not None
            owner = await db.get(User, workspace.owner_user_id)
            assert owner is not None
            picture = Artifact(
                project_id=project.id, artifact_type=media_kind, storage_state="available",
                object_key="voice-fit/known-picture.media", content_hash="a" * 64,
                mime_type="image/png" if scenario == "still" else "video/mp4", byte_size=1024,
                duration_seconds=None if scenario == "still" else Decimal("2.500"),
            )
            sound = Artifact(
                project_id=project.id, artifact_type="audio", storage_state="available",
                object_key="voice-fit/known-voice.wav", content_hash="b" * 64,
                mime_type="audio/wav",
                byte_size=1024, duration_seconds=Decimal(voice_seconds) if voice_seconds else None,
            )
            asset = Asset(project_id=project.id, kind=media_kind, name="Adopted take", version=1)
            db.add_all([picture, sound, asset])
            await db.flush()
            version = AssetVersion(
                project_id=project.id, asset_id=asset.id, name=asset.name, kind=asset.kind,
                version_number=1, status="formal", created_by=owner.id,
            )
            db.add(version)
            await db.flush()
            asset.current_version_id = version.id
            member = AssetVersionReference(
                project_id=project.id, asset_version_id=version.id, artifact_id=picture.id,
                reference_role="primary", label="Existing picture", sort_order=0,
            )
            db.add(member)
            declarations = SourceUseService(db, actor=owner, project=project)
            for media in (picture, sound):
                declared = await declarations.declare(
                    artifact_id=media.id, allowed_uses=["creation", "export"],
                    statement="Existing synthetic media", request_key=f"voice-fit-{media.id}",
                )
            if scenario == "revoked":
                await declarations.declare(
                    artifact_id=sound.id, allowed_uses=[], statement="No longer usable",
                    state="revoked", expected_version=declared.result_version,
                    request_key="voice-fit-revoked",
                )
            await db.commit()
            return {
                "kind": "asset_version",
                "asset_id": str(asset.id),
                "asset_version_id": str(version.id),
                "asset_version_reference_id": str(member.id),
            }, str(sound.id)

    async def assert_no_creation() -> None:
        async with factory() as db:
            for model in (NodeRun, ProviderOperation, DirectorProposal, Export):
                assert (await db.scalars(select(model.id))).first() is None

    visual, audio = _run(factory, existing_media())
    clips = [
        {
            "id": "known-a", "order": 1, "source": visual, "audio_id": audio,
            "duration_seconds": 2, "source_in_seconds": 0,
            "source_out_seconds": None if scenario == "still"
            else 2.5 if scenario == "retimed" else 2,
            "subtitle": "Narration", "muted": scenario == "muted",
        },
        {"id": "known-b", "order": 2, "source": visual, "duration_seconds": 1, "subtitle": "Next"},
    ]
    if scenario == "crossfade_after":
        clips[1]["transition"] = {"kind": "crossfade", "duration_seconds": 0.25}
    timeline = {"schema_version": 2, "clips": clips, "metadata": {}}
    path = f"{prefix}/{created.json()['id']}"

    def preview(clip_id: str | None = None):
        return client.post(
            path + "/preview-plan", params={"voice_fit_clip_id": clip_id} if clip_id else None,
            json={"timeline": timeline, "expected_session_version": 1}, headers=headers,
        )

    response = preview("known-a")
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["voice_fit"] == {
        "clip_id": "known-a",
        "status": status,
        "current_duration_ms": 2000,
        "voice_duration_ms": int(Decimal(voice_seconds) * 1000)
        if status != "unavailable" and voice_seconds else None,
        "picture_duration_ms": 2500 if status != "unavailable" and scenario != "still" else None,
        "visual_media_kind": media_kind,
        "later_clips": 1,
    }
    assert "voice_fit" not in preview().json()
    assert "voice_fit" not in preview("absent").json()
    assert client.get(path).json() == created.json()
    _run(factory, assert_no_creation())

    if status == "extend":
        # Apply the same regular draft changes the UI sends only on explicit Save.
        clips[0]["duration_seconds"] = 2.2
        if scenario != "still":
            clips[0]["source_out_seconds"] = 2.2
        updated = preview().json()["clips"]
        assert updated[0]["source_out_ms"] == updated[0]["duration_ms"] == 2200
        assert updated[1]["start_ms"] == 2200
        assert updated[0]["audio_artifact_id"] == audio
        assert updated[0]["subtitle_text"] == "Narration"
        assert client.get(path).json() == created.json()
        saved = client.patch(
            path + "/timeline",
            json={"timeline": timeline, "expected_session_version": 1},
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["version"] == 2
        stale = preview("known-a")
        assert stale.status_code == 422
        _run(factory, assert_no_creation())


def test_private_video_original_sound_is_an_explicit_clip_choice_over_http(api) -> None:
    from app.assets.source_use import SourceUseService
    from tests.unit.test_editing_timeline_schema import _adopted_version

    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Original audio HTTP")
    headers = {CSRF_HEADER: _csrf(client)}
    prefix = f"/api/v1/projects/{project_id}/edit-sessions"
    created = client.post(prefix, json={}, headers=headers)
    assert created.status_code == 201, created.text
    path = f"{prefix}/{created.json()['id']}"

    async def scenario(*, revoke: UUID | None = None):
        async with factory() as db:
            project = await db.get(Project, UUID(project_id))
            assert project is not None
            workspace = await db.get(Workspace, project.workspace_id)
            assert workspace is not None
            owner = await db.get(User, workspace.owner_user_id)
            assert owner is not None
            if revoke is not None:
                declarations = SourceUseService(db, actor=owner, project=project)
                subject = await declarations.find_subject(artifact_id=revoke)
                assert subject is not None
                await declarations.declare(
                    artifact_id=revoke, allowed_uses=[], statement="Local fixture withdrew source",
                    state="revoked", expected_version=subject.version,
                    request_key="withdraw-original-source",
                )
                await db.commit()
                return None
            asset, version, media, member = await _adopted_version(db, project=project, user=owner)
            await db.commit()
            return media.id, {
                "kind": "asset_version",
                "asset_id": str(asset.id),
                "asset_version_id": str(version.id),
                "asset_version_reference_id": str(member.id),
            }

    artifact_id, source = _run(factory, scenario())
    clip = {"id": "original", "order": 1, "duration_seconds": 2, "source": source}
    payload = {
        "timeline": {"schema_version": 2, "clips": [clip], "metadata": {}},
        "expected_session_version": 1,
    }
    plain = client.post(path + "/preview-plan", json=payload, headers=headers)
    assert plain.status_code == 200, plain.text
    assert "retain_source_audio" not in plain.json()["clips"][0]

    clip["retain_source_audio"] = True
    preview = client.post(path + "/preview-plan", json=payload, headers=headers)
    assert preview.status_code == 200, preview.text
    instruction = preview.json()["clips"][0]
    assert instruction["retain_source_audio"] is True
    assert instruction["audio_artifact_id"] is None
    assert instruction["video_artifact_id"] == str(artifact_id)
    assert client.get(path).json() == created.json()

    clip["muted"] = True
    invalid = client.patch(path + "/timeline", json=payload, headers=headers)
    assert invalid.status_code == 422
    assert invalid.json()["details"]["code"] == "EDIT_SOURCE_AUDIO_CONFLICT"
    del clip["muted"]
    saved = client.patch(path + "/timeline", json=payload, headers=headers)
    assert saved.status_code == 200, saved.text
    loaded = client.get(path).json()
    assert loaded["version"] == saved.json()["version"]
    assert loaded["timeline"] == saved.json()["timeline"]
    assert loaded["timeline"]["clips"][0]["retain_source_audio"] is True
    _run(factory, scenario(revoke=artifact_id))
    payload["expected_session_version"] = saved.json()["version"]
    blocked = client.post(path + "/preview-plan", json=payload, headers=headers)
    assert blocked.status_code == 422
    assert blocked.json()["details"]["code"] == "SOURCE_USE_BLOCKED"
    assert client.get(path).json() == loaded

def test_preview_marks_unavailable_voice_crossfade_and_music_without_preparing(api) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Unsupported preview")
    _run(factory, _seed_formal_facts(factory, project_id))

    async def make_available() -> None:
        async with factory() as db:
            for artifact in (
                await db.scalars(select(Artifact).where(Artifact.project_id == UUID(project_id)))
            ).all():
                artifact.storage_state = "available"
            await db.commit()

    _run(factory, make_available())
    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    ).json()
    first = {**created["timeline"]["clips"][0], "duration_seconds": 1, "order": 1}
    second = {
        **first,
        "id": "copy",
        "order": 2,
        "transition": {"kind": "crossfade", "duration_seconds": 0.25},
    }
    before = _run(factory, _formal_snapshot(factory, project_id))
    response = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{created['id']}/preview-plan",
        json={
            "timeline": {"clips": [first, second], "metadata": {"music_artifact_id": str(uuid4())}},
            "expected_session_version": 1,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["duration_ms"] == 1750
    assert set(response.json()["unsupported"]) == {
        "crossfade",
        "background_music",
        "voice_unavailable",
    }
    assert _run(factory, _formal_snapshot(factory, project_id)) == before


def test_artifact_byte_ranges_are_scoped_and_support_native_seeking(api) -> None:
    from app.storage.minio_store import get_object_store

    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Media ranges")
    _run(factory, _seed_formal_facts(factory, project_id))

    async def store_content() -> str:
        async with factory() as db:
            artifact = await db.scalar(
                select(Artifact).where(
                    Artifact.project_id == UUID(project_id), Artifact.artifact_type == "video"
                )
            )
            assert artifact is not None
            await get_object_store().put_bytes(
                object_key=artifact.object_key, data=b"0123456789", mime_type="video/mp4"
            )
            artifact.storage_state = "available"
            await db.commit()
            return str(artifact.id)

    artifact_id = _run(factory, store_content())
    path = f"/api/v1/projects/{project_id}/artifacts/{artifact_id}/content"

    # A range request must read only the requested segment from the object
    # store (backend-review 1.3), never the whole object first.
    full_reads: list[str] = []
    store = get_object_store()
    original_get_bytes = store.get_bytes

    async def counting_get_bytes(*, object_key: str) -> bytes:
        full_reads.append(object_key)
        return await original_get_bytes(object_key=object_key)

    store.get_bytes = counting_get_bytes  # type: ignore[method-assign]
    try:
        for header, content, expected_range in [
            ("bytes=2-4", b"234", "bytes 2-4/10"),
            ("bytes=7-", b"789", "bytes 7-9/10"),
            ("bytes=-3", b"789", "bytes 7-9/10"),
        ]:
            response = client.get(path, headers={"Range": header})
            assert response.status_code == 206
            assert response.content == content
            assert response.headers["Content-Range"] == expected_range
        complete = client.get(path)
        assert complete.status_code == 200 and complete.content == b"0123456789"
        assert full_reads == [], "content delivery must stream instead of materializing the object"
    finally:
        store.get_bytes = original_get_bytes  # type: ignore[method-assign]

    complete = client.get(path)
    assert complete.status_code == 200 and complete.content == b"0123456789"
    for invalid in ["bytes=20-", "bytes=4-2", "bytes=-0", "bytes=0-1,4-5"]:
        response = client.get(path, headers={"Range": invalid})
        assert response.status_code == 416
        assert response.headers["Content-Range"] == "bytes */10"
    assert client.get(path, headers={"Range": "bytes=2-4", "If-Range": '"old"'}).status_code == 200
    foreign_id = _create_project(client, name="Another project")
    assert (
        client.get(path.replace(project_id, foreign_id), headers={"Range": "bytes=2-4"}).status_code
        == 404
    )


def test_artifact_range_fails_closed_on_metadata_inconsistency(api) -> None:
    """Metadata-driven Content-Range must never describe bytes that are absent."""

    from app.storage.minio_store import get_object_store

    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Range metadata")
    _run(factory, _seed_formal_facts(factory, project_id))

    async def artifact_id_with_bytes(data: bytes, byte_size: int) -> str:
        async with factory() as db:
            artifact = await db.scalar(
                select(Artifact).where(
                    Artifact.project_id == UUID(project_id), Artifact.artifact_type == "video"
                )
            )
            assert artifact is not None
            artifact.byte_size = byte_size
            artifact.storage_state = "available"
            await get_object_store().put_bytes(
                object_key=artifact.object_key, data=data, mime_type="video/mp4"
            )
            await db.commit()
            return str(artifact.id)

    def artifact_path(data: bytes, byte_size: int) -> str:
        artifact_id = _run(factory, artifact_id_with_bytes(data, byte_size))
        return f"/api/v1/projects/{project_id}/artifacts/{artifact_id}/content"

    # byte_size larger than the stored object: the promised segment cannot
    # exist; the route must fail closed instead of serving a lying 206.
    path = artifact_path(b"0123456789", byte_size=100)
    response = client.get(path, headers={"Range": "bytes=0-99"})
    assert response.status_code == 422, response.text
    assert "ARTIFACT_SIZE_MISMATCH" in response.text
    # A fully out-of-range offset under overstated metadata fails the same way.
    response = client.get(path, headers={"Range": "bytes=20-40"})
    assert response.status_code == 422
    assert "ARTIFACT_SIZE_MISMATCH" in response.text
    # Without a Range header the object is still served whole (metadata is
    # only the range authority).
    response = client.get(path)
    assert response.status_code == 200 and response.content == b"0123456789"

    # Zero metadata cannot claim an empty object when stored bytes exist.
    path = artifact_path(b"0123456789", byte_size=0)
    response = client.get(path, headers={"Range": "bytes=0-4"})
    assert response.status_code == 422
    assert "ARTIFACT_SIZE_MISMATCH" in response.text
    response = client.get(path)
    assert response.status_code == 200 and response.content == b"0123456789"

    # Understated metadata must not emit a false total in Content-Range.
    path = artifact_path(b"0123456789", byte_size=5)
    response = client.get(path, headers={"Range": "bytes=0-4"})
    assert response.status_code == 422
    assert "ARTIFACT_SIZE_MISMATCH" in response.text

    # Even a small satisfiable slice exposes overstated metadata.
    path = artifact_path(b"0123456789", byte_size=100)
    response = client.get(path, headers={"Range": "bytes=0-4"})
    assert response.status_code == 422
    assert "ARTIFACT_SIZE_MISMATCH" in response.text

    path = artifact_path(b"", byte_size=0)
    response = client.get(path, headers={"Range": "bytes=0-4"})
    assert response.status_code == 416
    assert response.headers["Content-Range"] == "bytes */0"


def _register(client: TestClient) -> str:
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"editing-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Editing Owner",
        },
    )
    assert registered.status_code in {200, 201}, registered.text
    workspace_id = str(client.get("/api/v1/workspaces").json()[0]["id"])
    client.headers["X-Workspace-Id"] = workspace_id
    return workspace_id


def _create_project(client: TestClient, *, name: str) -> str:
    response = client.post(
        "/api/v1/projects",
        json={
            "work_type": "serial_comic",
            "workspace_id": client.headers["X-Workspace-Id"],
            "name": name,
            "aspect_ratio": "16:9",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _seed_formal_facts(factory: async_sessionmaker[AsyncSession], project_id: str) -> None:
    async with factory() as session:
        project = await session.get(Project, UUID(project_id))
        assert project is not None
        workspace = await session.get(Workspace, project.workspace_id)
        assert workspace is not None
        user = await session.get(User, workspace.owner_user_id)
        assert user is not None

        episode = Episode(project_id=project.id, episode_number=1, title="Episode 1", synopsis="")
        session.add(episode)
        await session.flush()
        scene = Scene(
            episode_id=episode.id,
            scene_number=1,
            location_name="Studio",
            time_of_day="day",
            synopsis="Editing API scene",
        )
        session.add(scene)
        await session.flush()

        asset = Asset(
            project_id=project.id,
            kind="character",
            name="Lead",
            description="Lead asset",
            status="active",
            metadata_json={"role": "lead"},
            version=1,
        )
        session.add(asset)
        await session.flush()
        asset_version = AssetVersion(
            project_id=project.id,
            asset_id=asset.id,
            version_number=1,
            kind="character",
            name="Lead",
            description="Lead asset",
            metadata_json={"role": "lead"},
            status="formal",
            created_by=user.id,
        )
        session.add(asset_version)
        await session.flush()
        asset.current_version_id = asset_version.id

        shot = Shot(
            project_id=project.id,
            scene_id=scene.id,
            shot_number=1,
            shot_type="medium",
            camera_move="static",
            visual_description="Lead looks toward camera",
            dialogue="Hello",
            duration_seconds=Decimal("2.500"),
            status="completed",
            sort_order=1,
            version=4,
            image_prompt="formal image prompt",
            video_prompt="formal video prompt",
        )
        session.add(shot)
        await session.flush()

        graph = await GraphService(session).create_graph(
            project_id=project.id,
            scope_type="shot",
            scope_entity_id=shot.id,
            template_key="editing-api-test",
            created_by=user.id,
            definition={"nodes": ["video"], "edges": []},
        )
        assert graph.current_version_id is not None
        materialized = await GraphService(session).materialize_definition(
            version_id=graph.current_version_id
        )
        node = materialized.nodes["video"]
        run = NodeRun(
            project_id=project.id,
            graph_version_id=graph.current_version_id,
            graph_node_id=node.id,
            idempotency_key=f"editing-api:{uuid4().hex}",
            input_hash="a" * 64,
            status="queued",
            input_snapshot={"shot_id": str(shot.id), "stage": "video"},
            output_summary={"source": "editing-api-test"},
            result_artifact_id=None,
            created_by=user.id,
        )
        session.add(run)
        await session.flush()
        artifact = Artifact(
            project_id=project.id,
            artifact_type="video",
            storage_state="stored",
            object_key=f"editing-api/{uuid4().hex}.mp4",
            content_hash="b" * 64,
            mime_type="video/mp4",
            byte_size=10,
            duration_seconds=Decimal("2.500"),
            produced_by_run_id=run.id,
        )
        session.add(artifact)
        await session.flush()
        run.result_artifact_id = artifact.id
        run.status = "completed"
        shot.formal_video_artifact_id = artifact.id
        operation = ProviderOperation(
            node_run_id=run.id,
            attempt_no=1,
            purpose="primary",
            operation_kind="video.generate",
            actual_provider="fake",
            actual_model="fake-video",
            request_fingerprint="c" * 64,
            status="succeeded",
            request_summary={"test": True},
            response_summary={"test": True},
            token_usage={},
            submitted_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
        )
        session.add(operation)
        await session.commit()


async def _formal_snapshot(
    factory: async_sessionmaker[AsyncSession], project_id: str
) -> dict[str, object]:
    async with factory() as session:
        shot = (
            await session.execute(select(Shot).where(Shot.project_id == UUID(project_id)))
        ).scalar_one()
        asset = (
            await session.execute(select(Asset).where(Asset.project_id == UUID(project_id)))
        ).scalar_one()
        graph = (
            await session.execute(
                select(ProductionGraph).where(ProductionGraph.project_id == UUID(project_id))
            )
        ).scalar_one()
        graph_version = (
            await session.execute(select(GraphVersion).where(GraphVersion.graph_id == graph.id))
        ).scalar_one()
        run = (
            await session.execute(select(NodeRun).where(NodeRun.project_id == UUID(project_id)))
        ).scalar_one()
        operation = (
            await session.execute(
                select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
            )
        ).scalar_one()
        return {
            "shot": (
                shot.id,
                shot.version,
                shot.image_prompt,
                shot.video_prompt,
                dict(shot.director_state),
                shot.formal_video_artifact_id,
            ),
            "asset": (asset.id, asset.version, asset.current_version_id, asset.status),
            "graph": (graph.id, graph.version, graph.current_version_id, graph.status),
            "graph_version": (
                graph_version.id,
                graph_version.definition_hash,
                dict(graph_version.definition),
            ),
            "run": (
                run.id,
                run.status,
                run.input_hash,
                dict(run.input_snapshot),
                run.result_artifact_id,
            ),
            "operation": (
                operation.id,
                operation.status,
                operation.actual_provider,
                operation.actual_model,
                operation.request_fingerprint,
            ),
        }


async def _delivery_notices(
    factory: async_sessionmaker[AsyncSession], project_id: str,
) -> list[tuple[EventLog, OutboxEvent]]:
    async with factory() as session:
        rows = await session.execute(
            select(EventLog, OutboxEvent)
            .join(OutboxEvent, OutboxEvent.event_id == EventLog.event_id)
            .where(
                EventLog.project_id == UUID(project_id),
                EventLog.event_type == "delivery_facts_changed",
                OutboxEvent.topic == "production.facts.v1",
            )
        )
        return [(event, outbox) for event, outbox in rows]


def test_editing_json_and_export_receipts_omit_source_proofs(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    from app.delivery.models import Export
    from app.editing.models import EditSession
    from app.shared.production_source_evidence import RENDER_CONTEXT_SOURCE_EVIDENCE

    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Editing projection")
    source_project = _create_project(client, name="Unrelated source")
    _run(factory, _seed_formal_facts(factory, project_id))
    base = f"/api/v1/projects/{project_id}/edit-sessions"
    headers = {CSRF_HEADER: _csrf(client)}
    created = client.post(base, json={}, headers=headers)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    file_id, source_subject, source_revision, link_id = (str(uuid4()) for _ in range(4))
    proof = {"project_id": source_project, "file_id": file_id,
             "source_revisions": {source_subject: source_revision}}
    caption = "Keep source_basis as caption text."

    async def seed_timeline() -> None:
        async with factory() as db:
            row = await db.get(EditSession, UUID(session_id))
            assert row is not None
            clip = {
                **row.timeline["clips"][0],
                "subtitle": caption,
                "selection_snapshot": {"source_revisions": proof["source_revisions"]},
            }
            row.timeline = {**row.timeline, "clips": [clip], "metadata": {"source_basis": "note"}}
            await db.commit()

    _run(factory, seed_timeline())
    export_body = {"format": "timeline_json", "idempotency_key": "keep-install-hash"}
    first = client.post(f"{base}/{session_id}/exports", json=export_body, headers=headers)
    assert first.status_code == 201, first.text
    first_receipt = first.json()

    async def seed_receipt() -> None:
        async with factory() as db:
            row = await db.get(Export, UUID(first_receipt["id"]))
            assert row is not None
            row.manifest = {
                **row.manifest, RENDER_CONTEXT_SOURCE_EVIDENCE: proof,
                "public_inputs": [{"public_asset_link_id": link_id}],
            }
            await db.commit()

    _run(factory, seed_receipt())
    replay = client.post(f"{base}/{session_id}/exports", json=export_body, headers=headers)
    reopened = client.get(f"{base}/{session_id}")
    exported = client.get(f"{base}/{session_id}/export")
    assert replay.status_code == reopened.status_code == exported.status_code == 200
    for result in (replay, reopened, exported):
        assert result.json()["source_evidence_redacted"] is True
        assert all(identity not in result.text for identity in (
            source_project, file_id, source_subject, source_revision,
        ))
    assert replay.json()["timeline_hash"] == first_receipt["timeline_hash"]
    assert replay.json()["manifest"]["public_inputs"] == [{"public_asset_link_id": link_id}]
    assert reopened.json()["timeline"]["metadata"] == {"source_basis": "note"}
    assert exported.json()["clips"][0]["subtitle"] == caption
    assert "source_revisions" not in exported.json()["clips"][0]["selection_snapshot"]

    async def check_original() -> None:
        async with factory() as db:
            edit = await db.get(EditSession, UUID(session_id))
            export = await db.get(Export, UUID(first_receipt["id"]))
            assert edit is not None and export is not None
            assert edit.timeline["clips"][0]["selection_snapshot"] == {
                "source_revisions": proof["source_revisions"],
            }
            assert export.manifest[RENDER_CONTEXT_SOURCE_EVIDENCE] == proof
            assert export.timeline_hash == first_receipt["timeline_hash"]

    _run(factory, check_original())


def test_editing_http_lifecycle_preserves_formal_facts(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Editing API Project")
    _run(factory, _seed_formal_facts(factory, project_id))
    before = _run(factory, _formal_snapshot(factory, project_id))

    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    session_id = created_body["id"]
    assert created_body["name"] == "Long-form Edit"
    assert created_body["timeline"]["clips"][0]["artifact_id"]
    assert created_body["production_lineage"]["lineage_readonly"] is True

    loaded = client.get(f"/api/v1/projects/{project_id}/edit-sessions/{session_id}")
    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["timeline"] == created_body["timeline"]

    async def seed_turn():
        from app.access.models import Project, Workspace
        from app.director.turn_models import DirectorTurn

        async with factory() as db:
            project = await db.get(Project, UUID(project_id))
            workspace = await db.get(Workspace, project.workspace_id)
            turn = DirectorTurn(
                project_id=project.id,
                workspace_id=workspace.id,
                actor_id=workspace.owner_user_id,
                scope_type="edit_session",
                scope_entity_id=UUID(session_id),
                request_key="manual-edit:turn",
                context_hash="f" * 64,
                status="awaiting_user",
                step_count=1,
            )
            db.add(turn)
            await db.commit()
            return str(turn.id)

    turn_id = _run(factory, seed_turn())
    edited_timeline = {
        "clips": [{**created_body["timeline"]["clips"][0], "duration_seconds": 1.25}],
        "metadata": {"edited": True, "notes": "manual trim"},
    }
    saved = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/timeline",
        json={"timeline": edited_timeline, "expected_session_version": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["timeline"] == edited_timeline
    assert saved.json()["production_lineage"] == created_body["production_lineage"]
    stale = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/timeline",
        json={
            "timeline": {"clips": [], "metadata": {"stale": True}},
            "expected_session_version": 1,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["details"] == {
        "expected_session_version": 1,
        "actual_session_version": 2,
    }
    stale_turn = client.get(f"/api/v1/projects/{project_id}/director/turns/{turn_id}")
    assert stale_turn.status_code == 200, stale_turn.text
    assert stale_turn.json()["status"] == "stale"
    assert stale_turn.json()["wait_reason"] == "context_changed"

    reopened = client.get(f"/api/v1/projects/{project_id}/edit-sessions/{session_id}")
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["timeline"] == edited_timeline

    exported = client.get(f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/export")
    assert exported.status_code == 200, exported.text
    assert exported.json()["session_id"] == session_id
    assert exported.json()["clip_count"] == 1
    assert exported.json()["duration_seconds"] == 1.25
    assert exported.json()["production_lineage"] == created_body["production_lineage"]
    assert _run(factory, _formal_snapshot(factory, project_id)) == before
    unchanged = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/episode",
        json={"episode_id": None, "expected_session_version": 2},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert unchanged.status_code == 200 and unchanged.json()["version"] == 2
    notices = _run(factory, _delivery_notices(factory, project_id))
    assert len(notices) == 2
    for event, outbox in notices:
        assert event.aggregate_type == "project" and event.aggregate_id == UUID(project_id)
        assert outbox.payload == event.payload == {
            "project_id": project_id,
            "actor_id": str(event.actor_id),
            "notice": {"kind": "delivery_facts_changed", "project_id": project_id},
        }


def test_new_episode_import_notifies_once_after_success(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Episode fact notices")
    url = f"/api/v1/projects/{project_id}/scripts/import"
    body = {
        "filename": "episode.md",
        "text": "# Episode 1 — A Day\n## Scene 1 — Studio / night\n### Shot 1 — medium\n"
        "Visual: The lantern lights the room.\nDialogue: Welcome.\n",
    }
    first = client.post(url, json=body, headers={CSRF_HEADER: _csrf(client)})
    replay = client.post(url, json=body, headers={CSRF_HEADER: _csrf(client)})
    assert first.status_code == replay.status_code == 200, (first.text, replay.text)
    assert first.json()["import_outcome"] == "created"
    assert replay.json()["import_outcome"] == "reused"
    assert first.json()["episode_id"] == replay.json()["episode_id"]
    assert len(_run(factory, _delivery_notices(factory, project_id))) == 1


def test_editing_http_rejects_lineage_and_missing_csrf(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Editing Validation Project")
    _run(factory, _seed_formal_facts(factory, project_id))
    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={"name": "Validation Edit"},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    no_csrf = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/timeline",
        json={"timeline": {"clips": [], "metadata": {}}, "expected_session_version": 1},
    )
    assert no_csrf.status_code == 403, no_csrf.text

    top_level_lineage = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/timeline",
        json={
            "timeline": {"clips": [], "metadata": {}},
            "expected_session_version": 1,
            "production_lineage": {"tamper": True},
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert top_level_lineage.status_code == 422, top_level_lineage.text

    nested_lineage = client.patch(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/timeline",
        json={
            "timeline": {
                "clips": [],
                "metadata": {},
                "production_lineage": {"tamper": True},
            },
            "expected_session_version": 1,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert nested_lineage.status_code == 422, nested_lineage.text
    loaded = client.get(f"/api/v1/projects/{project_id}/edit-sessions/{session_id}")
    assert loaded.json()["timeline"]["clips"]


def test_editing_director_suggestion_http_returns_exact_persisted_identity(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Editing Suggestion API Project")
    _run(factory, _seed_formal_facts(factory, project_id))
    formal_before = _run(factory, _formal_snapshot(factory, project_id))
    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    from app.director.editing_suggestion import (
        DeterministicEditingDirectorSuggestionTransport,
        EditingDirectorSuggestionService,
    )

    monkeypatch.setattr(
        "app.api.v1.review_editing.EditingDirectorSuggestionService",
        lambda session: EditingDirectorSuggestionService(
            session,
            transport=DeterministicEditingDirectorSuggestionTransport(),
        ),
    )

    response = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 1,
            "user_instruction": "放慢节奏",
            "request_key": f"editing-suggestion:{uuid4()}",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    suggestion = body["suggestion"]
    assert body["proposal_id"]
    assert body["item_id"]
    assert suggestion["base_session_version"] == 1
    assert suggestion["plan"]["operations"]

    async def persisted_identity() -> tuple[UUID, UUID, str, int | None, dict[str, object]]:
        async with factory() as session:
            proposal = await session.get(DirectorProposal, UUID(body["proposal_id"]))
            item = await session.get(DirectorProposalItem, UUID(body["item_id"]))
            assert proposal is not None
            assert item is not None
            return (
                proposal.id,
                item.id,
                item.command,
                item.expected_target_version,
                dict(item.payload),
            )

    proposal_id, item_id, command, expected_version, payload = _run(factory, persisted_identity())
    assert str(proposal_id) == body["proposal_id"]
    assert str(item_id) == body["item_id"]
    assert command == "edit_session.apply_timeline_plan"
    assert expected_version == 1
    assert payload == {
        "edit_session_id": session_id,
        "plan": suggestion["plan"],
    }

    async def seed_turn():
        from app.access.models import Project, Workspace
        from app.director.turn_models import DirectorTurn

        async with factory() as session:
            project = await session.get(Project, UUID(project_id))
            workspace = await session.get(Workspace, project.workspace_id)
            turn = DirectorTurn(
                project_id=project.id,
                workspace_id=workspace.id,
                actor_id=workspace.owner_user_id,
                scope_type="edit_session",
                scope_entity_id=UUID(session_id),
                request_key="editing:reject",
                context_hash="d" * 64,
                proposal_id=proposal_id,
                status="awaiting_user",
                step_count=1,
                request_summary={"max_steps": 4},
            )
            session.add(turn)
            await session.commit()
            return turn.id

    turn_id = _run(factory, seed_turn())
    reject_url = (
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}"
        f"/director-suggestions/{proposal_id}/reject"
    )
    assert client.post(reject_url, json={"expected_session_version": 1}).status_code == 403
    assert (
        client.post(
            reject_url, json={"expected_session_version": 9}, headers={CSRF_HEADER: _csrf(client)}
        ).status_code
        == 409
    )
    assert (
        client.post(
            reject_url.replace(session_id, str(uuid4())),
            json={"expected_session_version": 1},
            headers={CSRF_HEADER: _csrf(client)},
        ).status_code
        == 404
    )
    assert (
        client.post(
            reject_url,
            json={"expected_session_version": 1, "execute": True},
            headers={CSRF_HEADER: _csrf(client)},
        ).status_code
        == 422
    )
    rejected = client.post(
        reject_url, json={"expected_session_version": 1}, headers={CSRF_HEADER: _csrf(client)}
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["rejected_item_ids"] == [str(item_id)]
    replay = client.post(
        reject_url, json={"expected_session_version": 1}, headers={CSRF_HEADER: _csrf(client)}
    )
    assert replay.json() == rejected.json()
    turn = client.get(f"/api/v1/projects/{project_id}/director/turns/{turn_id}").json()
    assert turn["status"] == "awaiting_user"

    # Runtime progression is handled by the Director worker from the persisted
    # ProposalDecided event; this HTTP test only proves the editing decision is
    # durable and does not mutate the EditSession or Formal facts.

    reopened = client.get(f"/api/v1/projects/{project_id}/edit-sessions/{session_id}")
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["version"] == 1
    assert _run(factory, _formal_snapshot(factory, project_id)) == formal_before


def test_editing_director_suggestion_http_fails_closed_for_request_scope_stale_and_csrf(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, factory = api
    _register(client)
    project_id = _create_project(client, name="Editing Suggestion Validation Project")
    other_project_id = _create_project(client, name="Other Suggestion Project")
    _run(factory, _seed_formal_facts(factory, project_id))
    created = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    missing_csrf = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 1,
            "user_instruction": "要求",
            "request_key": f"editing-suggestion:{uuid4()}",
        },
    )
    assert missing_csrf.status_code == 403, missing_csrf.text

    extra = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 1,
            "user_instruction": "要求",
            "request_key": f"editing-suggestion:{uuid4()}",
            "timeline": {},
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert extra.status_code == 422, extra.text

    stale = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 2,
            "user_instruction": "要求",
            "request_key": f"editing-suggestion:{uuid4()}",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["details"]["code"] == "EDITING_SUGGESTION_STALE"

    foreign = client.post(
        f"/api/v1/projects/{other_project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 1,
            "user_instruction": "要求",
            "request_key": f"editing-suggestion:{uuid4()}",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert foreign.status_code == 404, foreign.text

    assert (
        client.post("/api/v1/auth/logout", headers={CSRF_HEADER: _csrf(client)}).status_code == 204
    )
    registered = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"editing-suggestion-non-owner-{uuid4().hex}@example.com",
            "password": "password123",
            "display_name": "Not Owner",
        },
    )
    assert registered.status_code == 201, registered.text
    other_workspace_id = client.get("/api/v1/workspaces").json()[0]["id"]
    client.headers["X-Workspace-Id"] = other_workspace_id
    non_owner = client.post(
        f"/api/v1/projects/{project_id}/edit-sessions/{session_id}/director-suggestion",
        json={
            "expected_session_version": 1,
            "user_instruction": "要求",
            "request_key": f"editing-suggestion:{uuid4()}",
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    # The selected-workspace dependency may hide the foreign project as 404;
    # either status is a fail-closed non-owner response.
    assert non_owner.status_code in {403, 404}, non_owner.text

    async def count_rows() -> tuple[int, int]:
        async with factory() as session:
            proposals = await session.execute(
                select(DirectorProposal).where(DirectorProposal.project_id == UUID(project_id))
            )
            items = await session.execute(
                select(DirectorProposalItem).where(
                    DirectorProposalItem.project_id == UUID(project_id)
                )
            )
            return len(proposals.scalars().all()), len(items.scalars().all())

    assert _run(factory, count_rows()) == (0, 0)


def test_editing_http_is_project_scoped(
    api: tuple[TestClient, async_sessionmaker[AsyncSession]],
) -> None:
    client, _factory = api
    _register(client)
    project_a = _create_project(client, name="Editing Project A")
    project_b = _create_project(client, name="Editing Project B")
    created_a = client.post(
        f"/api/v1/projects/{project_a}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    created_b = client.post(
        f"/api/v1/projects/{project_b}/edit-sessions",
        json={},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert created_a.status_code == 201, created_a.text
    assert created_b.status_code == 201, created_b.text
    session_a = created_a.json()["id"]
    session_b = created_b.json()["id"]

    foreign_get = client.get(f"/api/v1/projects/{project_a}/edit-sessions/{session_b}")
    assert foreign_get.status_code == 404, foreign_get.text
    reverse_get = client.get(f"/api/v1/projects/{project_b}/edit-sessions/{session_a}")
    assert reverse_get.status_code == 404, reverse_get.text
    unknown_get = client.get(f"/api/v1/projects/{project_a}/edit-sessions/{uuid4()}")
    assert unknown_get.status_code == 404, unknown_get.text


def test_list_sessions_is_project_scoped_and_never_creates_a_session(api: Any) -> None:
    client, _factory = api
    _register(client)
    project_id = _create_project(client, name="Session recovery")
    other_project = _create_project(client, name="Other project")
    base = f"/api/v1/projects/{project_id}/edit-sessions"
    assert client.get(base).json() == []
    created = client.post(base, json={"name": "Existing cut"}, headers={CSRF_HEADER: _csrf(client)})
    assert created.status_code == 201, created.text
    rows = client.get(base)
    assert rows.status_code == 200, rows.text
    assert [row["id"] for row in rows.json()] == [created.json()["id"]]
    assert rows.json()[0]["clip_count"] == 0
    assert "timeline" not in rows.json()[0]
    assert client.get(f"/api/v1/projects/{other_project}/edit-sessions").json() == []
    assert client.get(base).json() == rows.json()
    client.headers.pop("X-Workspace-Id")
    assert client.get(base).status_code in {400, 403, 422}
