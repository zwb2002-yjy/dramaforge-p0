"""Shared PostgreSQL setup and assertions for asset adoption."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from app.access.models import Project, User, Workspace
from app.assets.models import Asset, AssetVersion, AssetVersionReference
from app.assets.public_asset_models import PublicAssetPublication, PublicAssetPublicationItem
from app.assets.source_use import SourceUseService
from app.assets.voice import VoiceExecutionSpec
from app.config import clear_settings_cache, get_settings
from app.events.models import EventLog, OutboxEvent
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.main import create_app
from app.shared.db import get_session
from app.shared.security import CSRF_HEADER, hash_password
from pg_support import _async_url
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.fixtures.director_http_pg import HttpDatabase
from tests.fixtures.public_asset_seed import seed_generated_artifact_lineage, seed_media_run

DISPLAY = {
    "name": "桥边暮色",
    "description": "仅公开这段合成素材的展示说明",
    "style_labels": ["水墨"],
}
PRIVATE_DESCRIPTION = "原项目私有说明，不属于公共卡片"


@dataclass(frozen=True)
class AdoptionWorld:
    client: httpx.AsyncClient
    admin: async_sessionmaker[AsyncSession]
    project: Project
    owner: User

    @property
    def assets(self) -> str:
        return f"/api/v1/projects/{self.project.id}/assets"


@pytest.fixture
async def world(
    http_database: HttpDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AdoptionWorld]:
    password = "synthetic-r16-http-password"
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("SESSION_SECRET", "synthetic-r16-http-session-secret")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    clear_settings_cache()
    admin_engine = create_async_engine(_async_url(http_database.name))
    app_engine = create_async_engine(_async_url(http_database.name))
    admin = async_sessionmaker(admin_engine, expire_on_commit=False)
    app_sessions = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with admin() as db:
            owner = User(
                email=f"r16-{uuid4()}@example.com",
                display_name="R16 owner",
                password_hash=hash_password(password),
            )
            db.add(owner)
            await db.flush()
            workspace = Workspace(owner_user_id=owner.id, name="R16 synthetic")
            db.add(workspace)
            await db.flush()
            project = Project(
                workspace_id=workspace.id,
                name="R16 test project",
                aspect_ratio="9:16",
                budget_limit=0,
            )
            db.add(project)
            await db.commit()

        async def sessions() -> AsyncIterator[AsyncSession]:
            async with app_sessions() as db:
                yield db

        app = create_app(get_settings())
        app.dependency_overrides[get_session] = sessions
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            login = await client.post(
                "/api/v1/auth/login",
                json={"email": owner.email, "password": password},
            )
            assert login.status_code == 200, login.text
            client.headers["X-Workspace-Id"] = str(project.workspace_id)
            csrf = await client.get("/api/v1/auth/csrf")
            assert csrf.status_code == 200, csrf.text
            client.headers[CSRF_HEADER] = csrf.json()["csrf_token"]
            yield AdoptionWorld(client, admin, project, owner)
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()
        clear_settings_cache()


async def _media(
    w: AdoptionWorld,
    origin: str = "generated",
    *,
    source_can_share: bool = True,
    from_shot: bool = False,
) -> Artifact:
    media_type = "audio" if origin == "silence" else "video"
    mime, suffix = ("audio/wav", "wav") if media_type == "audio" else ("video/mp4", "mp4")
    identity = uuid4().hex
    async with w.admin() as db:
        artifact = Artifact(
            project_id=w.project.id,
            artifact_type=media_type,
            storage_state="available",
            object_key=f"synthetic-adoption/{identity}.{suffix}",
            content_hash=identity * 2,
            mime_type=mime,
            byte_size=512,
            duration_seconds=Decimal("2.000"),
        )
        if media_type == "video":
            artifact.width, artifact.height = 720, 1280
        db.add(artifact)
        await db.flush()
        if origin == "generated":
            asset_id = None
            if not from_shot:
                target = Asset(
                    project_id=w.project.id,
                    kind=media_type,
                    name=f"生产目标夹具 {identity[:8]}",
                    status="draft",
                )
                db.add(target)
                await db.flush()
                asset_id = target.id
            await seed_generated_artifact_lineage(
                db,
                project=w.project,
                owner=w.owner,
                artifact=artifact,
                asset_id=asset_id,
            )
        elif origin != "imported":
            ffmpeg = origin == "ffmpeg"
            run = await seed_media_run(
                db,
                project=w.project,
                owner=w.owner,
                artifact=artifact,
                node_type="export" if ffmpeg else "voice",
            )
            kind, provider, model, path = (
                (
                    "final_film.compose",
                    "local_ffmpeg",
                    "ffmpeg-timeline-v2",
                    "local-final-film-worker-v2",
                )
                if ffmpeg
                else ("voice.generate", "local_audio", "pcm-silence", "silent-voice-v1")
            )
            summary = {}
            if not ffmpeg:
                silence = VoiceExecutionSpec(engine="pcm-silence", voice="none", engine_version="1")
                summary = {"voice_execution": silence.model_dump(mode="json")}
            run.input_snapshot = {**run.input_snapshot, **summary, "execution_path": path}
            db.add(
                ProviderOperation(
                    node_run_id=run.id,
                    attempt_no=run.attempt_no,
                    purpose="primary",
                    operation_kind=kind,
                    actual_provider=provider,
                    actual_model=model,
                    status="succeeded",
                    request_fingerprint=run.input_hash,
                    execution_path_version=path,
                    submitted_at=run.started_at,
                    completed_at=run.finished_at,
                    request_summary=summary,
                    response_summary={**summary, "local": True},
                )
            )
        await db.flush()
        await SourceUseService(db, actor=w.owner, project=w.project).declare(
            artifact_id=artifact.id,
            allowed_uses=["library_reference"] if source_can_share else ["creation"],
            statement="隔离验收的合成来源声明",
            request_key=f"fixture:{identity}",
        )
        await db.commit()
        return artifact


def _from_artifact(artifact: Artifact) -> dict:
    return {
        "artifact_id": str(artifact.id),
        "kind": artifact.artifact_type,
        "name": "本项目素材",
        "reference_role": "primary",
        "description": PRIVATE_DESCRIPTION,
        "metadata": {"private_prompt": PRIVATE_DESCRIPTION},
    }


async def _eligibility(w: AdoptionWorld, **identity: str) -> dict:
    response = await w.client.get(f"{w.assets}/adoption-eligibility", params=identity)
    assert response.status_code == 200, response.text
    preview = response.json()
    fingerprint = preview["eligibility_fingerprint"]
    assert len(fingerprint) == 64 and int(fingerprint, 16) >= 0
    assert set(preview) == {
        "status",
        "generated_member_count",
        "generated_members",
        "eligibility_fingerprint",
    }
    return preview


def _display(preview: dict) -> dict:
    return {
        "public_display": DISPLAY,
        "eligibility_fingerprint": preview["eligibility_fingerprint"],
    }


def _failure(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body.get("details", {}).get("code", body["code"]) == code, body


async def _counts(w: AdoptionWorld) -> tuple[int, ...]:
    async with w.admin() as db:
        where = (
            (Asset, Asset.project_id),
            (AssetVersion, AssetVersion.project_id),
            (AssetVersionReference, AssetVersionReference.project_id),
            (PublicAssetPublication, PublicAssetPublication.source_project_id),
            (PublicAssetPublicationItem, PublicAssetPublicationItem.source_project_id),
            (EventLog, EventLog.project_id),
            (OutboxEvent, OutboxEvent.project_id),
            (NodeRun, NodeRun.project_id),
        )
        counts = [
            int(
                await db.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(
                        project_id == w.project.id,
                    )
                )
                or 0
            )
            for model, project_id in where
        ]
        operations = await db.scalar(
            select(func.count(ProviderOperation.id))
            .join(
                NodeRun,
                NodeRun.id == ProviderOperation.node_run_id,
            )
            .where(NodeRun.project_id == w.project.id)
        )
        return (*counts, int(operations or 0))
