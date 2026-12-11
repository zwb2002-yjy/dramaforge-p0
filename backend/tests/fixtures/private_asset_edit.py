"""Shared private asset and editing session fixtures for PostgreSQL tests."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from app.access.models import Project
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.source_use import SourceUseService
from app.execution.models import Artifact
from app.production import timeline_renderer
from app.storage.minio_store import InMemoryObjectStore, reset_object_store_for_tests
from pg_support import _async_url
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.fixtures.asset_adoption import AdoptionWorld
from tests.fixtures.director_http_pg import HttpDatabase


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
    engine = create_async_engine(_async_url(http_database.name))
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
