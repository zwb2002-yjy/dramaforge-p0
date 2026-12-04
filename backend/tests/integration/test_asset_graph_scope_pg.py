"""Place one confirmed asset graph and its execution receipt on migrated PostgreSQL."""

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import httpx
import pytest
from app.assets.models import Asset
from app.config import clear_settings_cache, get_settings
from app.execution.models import NodeRun, ProviderOperation
from app.main import create_app
from app.production.models import ProductionGraph
from app.production.service import GraphService
from app.shared.db import get_session
from app.shared.errors import ValidationAppError
from app.shared.security import CSRF_HEADER, hash_password
from pg_support import alembic_head
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from test_director_agent_http_pg import HttpDatabase
from test_director_agent_http_pg import http_database as http_database
from test_director_turn_lifecycle_pg import BACKEND, _async_url
from test_director_turn_lifecycle_pg import pytestmark as pytestmark
from tests.unit.test_asset_commands import _plan_body, seed_asset_command_world


def _migrate(dbname: str, *command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *command],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": _async_url(dbname)},
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


async def test_migrated_asset_scope_keeps_one_receipt_and_retains_data_on_downgrade(
    http_database: HttpDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = "20261125_0136"
    downgraded = _migrate(http_database.name, "downgrade", previous)
    assert downgraded.returncode == 0, downgraded.stderr
    upgraded = _migrate(http_database.name, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr
    checked = _migrate(http_database.name, "check")
    assert checked.returncode == 0, checked.stderr

    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    clear_settings_cache()
    admin_engine = create_async_engine(_async_url(http_database.name))
    app_engine = create_async_engine(
        _async_url(http_database.name),
        connect_args={"server_settings": {"role": "dramaforge_app"}},
    )
    admin = async_sessionmaker(admin_engine, expire_on_commit=False)
    app_sessions = async_sessionmaker(app_engine, expire_on_commit=False)
    try:
        async with admin() as db:
            fixture = await seed_asset_command_world(db)
            owner, project, asset = fixture["user"], fixture["project"], fixture["asset"]
            password = "isolated-asset-graph-password"
            owner.password_hash = hash_password(password)
            with pytest.raises(ValidationAppError) as invalid:
                await GraphService(db).create_graph(
                    project_id=project.id,
                    scope_type="asset",
                    scope_entity_id=uuid4(),
                    template_key="asset-image-v1",
                    created_by=owner.id,
                )
            assert invalid.value.details["code"] == "GRAPH_ASSET_SCOPE_INVALID"
            await db.commit()

        async def sessions() -> AsyncIterator[AsyncSession]:
            async with app_sessions() as db:
                assert await db.scalar(text("SELECT current_user")) == "dramaforge_app"
                yield db

        app = create_app(get_settings())
        app.dependency_overrides[get_session] = sessions
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            assert (
                await client.post(
                    "/api/v1/auth/login",
                    json={
                        "email": owner.email,
                        "password": password,
                    },
                )
            ).status_code == 200
            client.headers["X-Workspace-Id"] = str(project.workspace_id)
            csrf = await client.get("/api/v1/auth/csrf")
            assert csrf.status_code == 200, csrf.text
            client.headers[CSRF_HEADER] = csrf.json()["csrf_token"]
            base = f"/api/v1/projects/{project.id}/assets/{asset.id}"
            request = _plan_body().model_dump(mode="json")
            preview = await client.post(
                f"{base}/execution-plan",
                json={
                    "stage": "asset_image",
                    "request": request,
                },
            )
            assert preview.status_code == 200, preview.text
            plan = preview.json()
            assert plan["egress"]["blockers"] == []
            async with admin() as db:
                assert await db.scalar(select(func.count()).select_from(ProductionGraph)) == 0
                assert await db.scalar(select(func.count()).select_from(NodeRun)) == 0

            body = {
                "stage": "asset_image",
                "request": {
                    **request,
                    "plan_fingerprint": plan["plan_fingerprint"],
                },
            }
            headers = {"Idempotency-Key": "confirmed-asset-graph-revision"}
            accepted = await client.post(f"{base}/executions", headers=headers, json=body)
            assert accepted.status_code == 200, accepted.text
            receipt = accepted.json()
            assert receipt["status"] == "queued"
            replay = await client.post(f"{base}/executions", headers=headers, json=body)
            assert replay.status_code == 200 and replay.json() == receipt, replay.text

        blocked = _migrate(http_database.name, "downgrade", previous)
        assert blocked.returncode != 0
        assert "Cannot downgrade while asset-scoped production graphs exist" in blocked.stderr
        async with admin() as db:
            assert (
                await db.scalar(text("SELECT version_num FROM alembic_version")) == alembic_head()
            )
            graph = (await db.scalars(select(ProductionGraph))).one()
            assert str(graph.id) == receipt["graph_id"] and graph.scope_type == "asset"
            assert graph.project_id == project.id and graph.scope_entity_id == asset.id
            persisted_asset = await db.get(Asset, graph.scope_entity_id)
            assert persisted_asset is not None and persisted_asset.project_id == graph.project_id
            run = (await db.scalars(select(NodeRun))).one()
            assert run.id == UUID(receipt["node_run_id"]) and run.status == "queued"
            assert run.input_snapshot["asset_id"] == str(asset.id)
            assert await db.scalar(select(func.count()).select_from(ProviderOperation)) == 0
    finally:
        await app_engine.dispose()
        await admin_engine.dispose()
        clear_settings_cache()
