"""Create the disposable Full-gate database; never connect to a local instance."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

ADMIN = "postgresql://dramaforge:quality-postgres-password@postgres-quality:5432/dramaforge"
DATABASE = "dramaforge_institution"
PROXY_DATABASE = "litellm_institution"
GATEWAY = "http://institution-litellm-quality:4000"
DEMO_EMAIL = "n13-institution@example.com"
DEMO_PASSWORD = "Synthetic-N13-journey-2026"


def _fixture_settings():
    from app.config import get_settings

    settings = get_settings()
    target = urlsplit(settings.database_url)
    if (
        target.hostname != "postgres-quality" or target.path != f"/{DATABASE}"
        or target.username != "dramaforge_app" or settings.litellm_gateway_url != GATEWAY
        or settings.minio_endpoint != "http://minio-quality:9000"
        or settings.minio_bucket != "quality-institution"
    ):
        raise RuntimeError("Film setup requires the fixed isolated database and text gateway")
    return settings


async def _seed_film_projects() -> None:
    from app.access.models import Workspace
    from app.access.project_intent import WorkType
    from app.access.projects import ProjectService
    from app.access.service import AccessService
    from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
    from app.assets.source_use import SourceUseService
    from app.execution.models import Artifact
    from app.shared.db import get_session_factory, set_rls_context
    from app.shared.model_registry import load_all_models
    from app.storage.minio_store import MinioObjectStore
    from mock_llm_server import FILM_SHAPES, FILM_STILL
    from PIL import Image
    from sqlalchemy import select

    load_all_models()
    settings = _fixture_settings()
    store = MinioObjectStore(settings)
    image = BytesIO()
    Image.new("RGB", (192, 108), "#204060").save(image, format="PNG")
    types: dict[str, WorkType] = {
        "宣传片": "animation_promo", "单集": "single_comic", "两集": "serial_comic",
    }
    async with get_session_factory(settings)() as session:
        actor = await AccessService(session).register(
            email=DEMO_EMAIL, password=DEMO_PASSWORD, display_name="机构样片测试账号",
            public_registration_enabled=True,
        )
        workspace = (await session.scalars(select(Workspace).where(
            Workspace.owner_user_id == actor.id,
        ))).one()
        for label, (name, count) in FILM_SHAPES.items():
            await set_rls_context(session, user_id=actor.id, workspace_id=workspace.id)
            session.info["selected_workspace_id"] = workspace.id
            project = await ProjectService(session).create_project(
                workspace_id=workspace.id, actor=actor, name=name, aspect_ratio="16:9",
                work_type=types[label], creative_goal="使用许可静图制作合成样片",
                audience="隔离工作台验收",
                planned_episode_count=None if label == "宣传片" else count,
            )
            stored = await store.put_bytes(
                object_key=f"projects/{project.id}/institution-film/blue-still.png",
                data=image.getvalue(), mime_type="image/png",
            )
            artifact = Artifact(
                project_id=project.id, artifact_type="image", storage_state="available",
                mime_type="image/png", content_hash=stored.content_hash, byte_size=stored.byte_size,
                object_key=stored.object_key, width=192, height=108,
            )
            session.add(artifact)
            await session.flush()
            await SourceUseService(session, actor=actor, project=project).declare(
                artifact_id=artifact.id, allowed_uses=["creation", "export"],
                statement="合成测试色卡，许可制作和本地导出。",
                request_key="institution-film-still",
            )
            await AssetFromArtifactService(session).create_with_receipt(
                project_id=project.id, actor=actor, request_key="institution-film-adopt-still",
                request=AssetFromArtifactRequest(
                    kind="image", name=FILM_STILL, artifact_id=artifact.id,
                ),
            )
            await session.commit()


async def _seed_film_gateway() -> None:
    from uuid import uuid4

    from app.access.models import Project, Workspace
    from app.access.service import AccessService
    from app.providers.litellm_gateway.management import GatewayModelWrite, GatewayReference
    from app.providers.litellm_gateway.management_service import GatewayModelService
    from app.providers.model_profiles.models import ModelSlotBinding
    from app.providers.model_profiles.schemas import ProjectProfileUpdate
    from app.providers.model_profiles.service import ProductionModelProfileService
    from app.providers.model_profiles.slots import ModelSlot
    from app.shared.db import get_session_factory, set_rls_context
    from app.shared.model_registry import load_all_models
    from mock_llm_server import FILM_MODEL, FILM_SHAPES
    from pydantic import SecretStr
    from sqlalchemy import select

    settings = _fixture_settings()
    subprocess.run(
        [sys.executable, "/etc/dramaforge-litellm/bootstrap_keys.py"], check=True,
        env={**os.environ, "LITELLM_BOOTSTRAP_PROXY_URL": GATEWAY},
    )
    load_all_models()
    async with get_session_factory(settings)() as session:
        actor = await AccessService(session).authenticate(email=DEMO_EMAIL, password=DEMO_PASSWORD)
        await set_rls_context(session, user_id=actor.id)
        workspace = (await session.scalars(select(Workspace).where(
            Workspace.owner_user_id == actor.id,
        ))).one()
        await set_rls_context(session, user_id=actor.id, workspace_id=workspace.id)
        session.info["selected_workspace_id"] = workspace.id
        connection = await GatewayModelService(session, settings=settings).register(
            workspace_id=workspace.id, actor=actor, body=GatewayModelWrite(
                request_id=uuid4(), display_name="机构样片合成文本替身",
                base_url="http://institution-upstream-quality:9000/n13-film/v1",
                model_id=FILM_MODEL, api_key=SecretStr("synthetic-institution-upstream-key"),
                contract_profile="chat_tools_v1",
            ),
        )
        reference = GatewayReference.model_validate(connection.gateway_ref)
        if reference.state != "ready":
            raise RuntimeError("Synthetic film model was not registered by the real gateway")
        binding = ModelSlotBinding(
            slot=ModelSlot.PLANNING_SCRIPT, model_id=f"litellm/{connection.id}/{reference.alias}",
        )
        for project in await session.scalars(select(Project).where(
            Project.workspace_id == workspace.id,
            Project.name.in_({name for name, _ in FILM_SHAPES.values()}),
        )):
            await set_rls_context(
                session, user_id=actor.id, workspace_id=workspace.id, project_id=project.id,
            )
            await ProductionModelProfileService(session).save_project_configuration(
                project=project, actor_id=actor.id, body=ProjectProfileUpdate(expected_version=0),
                bindings={ModelSlot.PLANNING_SCRIPT: binding},
            )
        await session.commit()


def main() -> None:
    if os.environ.get("INSTITUTION_QUALITY_FIXTURE") != "1":
        raise RuntimeError("This fixture requires the isolated quality Compose service")
    if sys.argv[1:] == ["gateway"]:
        asyncio.run(_seed_film_gateway())
        return
    if sys.argv[1:]:
        raise RuntimeError("Unknown institution setup stage")
    _fixture_settings()
    # Exact, synthetic destination. No DATABASE_URL from the caller is consumed.
    with psycopg.connect(ADMIN, autocommit=True) as connection:
        if connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE,),
        ).fetchone():
            raise RuntimeError(
                "Institution fixture database already exists; use a fresh quality run"
            )
        connection.execute("CREATE DATABASE dramaforge_institution")
        connection.execute(
            "CREATE ROLE litellm_institution LOGIN NOINHERIT NOBYPASSRLS "
            "PASSWORD 'quality-institution-proxy-password'"
        )
        connection.execute("CREATE DATABASE litellm_institution OWNER litellm_institution")
    # The NOINHERIT proxy login needs direct DDL rights in its own fixture database.
    with psycopg.connect(ADMIN, dbname=PROXY_DATABASE, autocommit=True) as connection:
        connection.execute("GRANT USAGE, CREATE ON SCHEMA public TO litellm_institution")
    backend = Path(__file__).resolve().parents[2]
    database_url = ADMIN.replace("postgresql://", "postgresql+asyncpg://").rsplit("/", 1)[0]
    environment = {
        **os.environ,
        "APP_ENV": "test",
        "DATABASE_URL": f"{database_url}/{DATABASE}",
    }
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=backend, env=environment, check=True,
    )
    with psycopg.connect(ADMIN, autocommit=True) as connection:
        connection.execute(
            "ALTER ROLE dramaforge_app LOGIN NOINHERIT NOBYPASSRLS "
            "PASSWORD 'quality-institution-app-password'"
        )
        connection.execute(
            "ALTER ROLE dramaforge_director_checkpoint LOGIN NOINHERIT NOBYPASSRLS "
            "PASSWORD 'quality-institution-checkpoint-password'"
        )
        roles = connection.execute(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname IN ('dramaforge_app', 'dramaforge_director_checkpoint')"
        ).fetchall()
        if len(roles) != 2 or any(superuser or bypass for _, superuser, bypass in roles):
            raise RuntimeError("Fixture application roles must not bypass RLS")
    print("Institution fixture migrated; application/checkpoint roles enforce RLS", flush=True)
    asyncio.run(_seed_film_projects())


if __name__ == "__main__":
    main()
