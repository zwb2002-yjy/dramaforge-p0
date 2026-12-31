"""Both browser content paths use current permissions, even across Owner workspaces."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.public_assets import (
    PublicAssetService,
    PublicDisplay,
)
from app.assets.source_use import SourceUseService
from app.assets.source_use_models import SourceUseRevision
from app.execution.models import Artifact
from app.storage.minio_store import reset_object_store_for_tests
from pg_support import _async_url
from pg_support import pytestmark as pytestmark
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database

from fixtures.public_asset_seed import _seed_asset
from fixtures.reference_delivery_seed import seed_reference_result


async def _seed_upstream_library_permissions(
    db, *, project: Project, owner: User, result: Artifact,
) -> tuple[Artifact, SourceUseRevision]:
    leaf, intermediate = [
        Artifact(
            project_id=project.id, artifact_type="image", storage_state="available",
            object_key=f"fixture/input-{uuid4()}.png", content_hash=uuid4().hex * 2,
            byte_size=16, mime_type="image/png",
        )
        for _ in range(2)
    ]
    db.add_all([leaf, intermediate])
    await db.flush()
    uses = SourceUseService(db, project=project, actor=owner)
    leaf_permission = await uses.declare(
        artifact_id=leaf.id, allowed_uses=["creation", "external_processing"],
        statement="Synthetic source permission", request_key="upstream-leaf",
    )
    await seed_reference_result(
        db, project=project, owner=owner, artifact=intermediate, source=leaf,
        source_revision=leaf_permission,
    )
    intermediate_permission = await uses.declare(
        artifact_id=intermediate.id,
        allowed_uses=["creation", "external_processing", "library_reference"],
        statement="Synthetic intermediate permission", request_key="upstream-intermediate",
    )
    await seed_reference_result(
        db, project=project, owner=owner, artifact=result, source=intermediate,
        source_revision=intermediate_permission, inherited_revisions=(leaf_permission,),
    )
    return leaf, leaf_permission


@pytest.mark.parametrize("change", ["direct_revocation", "upstream_revocation", "soft_delete"])
async def test_public_content_rechecks_before_storage(http_agent, monkeypatch, change):
    agent = http_agent
    engine = create_async_engine(_async_url(agent.database.name))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = reset_object_store_for_tests()
    payload = b"0123456789abcdef"
    accesses = []

    def counted(method):
        original = getattr(store, method)

        async def observe(**kwargs):
            accesses.append(method)
            return await original(**kwargs)

        return observe

    for method in ("get_bytes", "get_size", "get_range"):
        monkeypatch.setattr(store, method, counted(method))
    original_iter = store.iter_bytes

    def observed_iter(**kwargs):
        accesses.append("iter_bytes")
        return original_iter(**kwargs)

    monkeypatch.setattr(store, "iter_bytes", observed_iter)

    try:
        async with factory() as db:
            source = await db.get(Project, agent.project_id)
            ws = await db.get(Workspace, source.workspace_id)
            owner = await db.get(User, ws.owner_user_id)
            dest = Project(
                workspace_id=agent.other_workspace_id,
                name="Consumer",
                aspect_ratio="16:9",
                budget_limit=0,
                work_type="single_comic",
            )
            db.add(dest)
            await db.flush()
            version, artifact = await _seed_asset(
                db, project=source, owner=owner, seed_lineage=change != "upstream_revocation",
            )
            upstream = None
            if change == "upstream_revocation":
                upstream = await _seed_upstream_library_permissions(
                    db, project=source, owner=owner, result=artifact,
                )
            await store.put_bytes(
                object_key=artifact.object_key, data=payload, mime_type="image/png"
            )
            publication = await PublicAssetService(db, actor=owner).publish(
                version.id, display=PublicDisplay(name="Fixture", description="", style_labels=[])
            )
            await db.commit()
        item = publication.items[0].id
        paths = [
            f"/api/v1/public-assets/{publication.id}/items/{item}/content",
        ]
        headers = {"X-Workspace-Id": str(dest.workspace_id)}

        link_path = f"/api/v1/projects/{dest.id}/public-asset-links"
        intent = {
            "publication_id": str(publication.id),
            "request_key": "attach", "local_label": "Fixture",
        }
        write_headers = {**headers, **agent.headers}

        async def listing(status):
            response = await agent.client.get("/api/v1/public-assets", headers=headers, params={
                "status": status, "q": "Fixture", "limit": 1,
            })
            assert response.status_code == 200, response.text
            return response.json()

        restricted = await listing("restricted")
        assert restricted["total"] == 1
        assert not restricted["items"][0]["items"][0]["preview_available"]
        assert (await listing("available"))["total"] == 0
        blocked = await agent.client.post(link_path, headers=write_headers, json=intent)
        assert blocked.status_code == 409

        async def denied(url):
            before = list(accesses)
            for method, extra in [("GET", {}), ("GET", {"Range": "bytes=1-3"}), ("HEAD", {})]:
                r = await agent.client.request(method, url, headers={**headers, **extra})
                assert r.status_code == 404, (method, r.status_code)
                assert "object_key" not in r.text
            assert accesses == before

        for url in paths:
            await denied(url)  # Publication alone does not grant the library use.

        async with factory() as db:
            uses = SourceUseService(db, project=source, actor=owner)
            grant = await uses.declare(
                artifact_id=artifact.id,
                allowed_uses=["library_reference"],
                statement="Synthetic library use",
                request_key="direct",
            )
            if upstream is not None:
                leaf, admitted = upstream
                # Production permission does not give the library a current use.
                available = await uses.declare(
                    artifact_id=leaf.id, expected_version=admitted.result_version,
                    allowed_uses=["creation", "external_processing", "library_reference"],
                    statement="Synthetic library extension", request_key="upstream-library",
                )
                upstream = (leaf, available)
            await db.commit()
        allowed = await listing("available")
        assert allowed["total"] == 1
        summary = allowed["items"][0]["items"][0]
        assert summary["media_kind"] == "image" and summary["width"] == 1024
        assert summary["preview_available"] and summary["role"] == "primary"
        created = await agent.client.post(link_path, headers=write_headers, json=intent)
        assert created.status_code == 201, created.text
        link_id = created.json()["id"]
        replay = await agent.client.post(link_path, headers=write_headers, json=intent)
        assert replay.status_code == 200 and replay.json()["id"] == link_id
        paths.append(f"{link_path}/{link_id}/items/{item}/content")
        if change == "soft_delete":
            async with factory() as db:
                archived = await db.get(Project, source.id)
                archived.deleted_at = datetime.now(UTC)
                await db.commit()
        private_url = f"/api/v1/projects/{dest.id}/artifacts/{artifact.id}/content"
        before = list(accesses)
        for private_headers in (headers, {**headers, "Range": "bytes=1-3"}):
            private = await agent.client.get(private_url, headers=private_headers)
            assert private.status_code == 404 and "object_key" not in private.text
        assert accesses == before
        for url in paths:
            head = await agent.client.head(url, headers=headers)
            assert head.status_code == 200 and head.headers["Content-Length"] == str(len(payload))
            assert (await agent.client.get(url, headers=headers)).content == payload
            partial = await agent.client.get(url, headers={**headers, "Range": "bytes=1-3"})
            assert partial.status_code == 206 and partial.content == payload[1:4]
        assert accesses == ["iter_bytes", "iter_bytes"] * 2
        await denied(paths[0].replace(str(item), str(uuid4())))
        await denied(paths[1].replace(link_id, str(uuid4())))
        if change == "direct_revocation":
            import httpx

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=agent.app), base_url="http://testserver"
            ) as outsider:
                reg = await outsider.post(
                    "/api/v1/auth/register",
                    json={
                        "email": f"other-{uuid4()}@example.com",
                        "password": "Synthetic-owner-2026",
                        "display_name": "Other owner",
                    },
                )
                assert reg.status_code == 201, reg.text
                own = (await outsider.get("/api/v1/workspaces")).json()[0]["id"]
                before = list(accesses)
                for url in paths:
                    assert (
                        await outsider.get(url, headers={"X-Workspace-Id": own})
                    ).status_code == 404
                assert accesses == before
        async with factory() as db:
            if change == "soft_delete":
                row = await db.get(Artifact, artifact.id)
                # A still-available storage_state must not override the soft deletion.
                row.deleted_at = datetime.now(UTC)
            else:
                revoked_artifact, revoked_grant = upstream or (artifact, grant)
                await SourceUseService(db, project=source, actor=owner).declare(
                    artifact_id=revoked_artifact.id,
                    expected_version=revoked_grant.result_version,
                    state="revoked",
                    allowed_uses=[],
                    statement="",
                    request_key="revoke",
                )
            await db.commit()
        assert (await listing("available"))["total"] == 0
        assert (await listing("restricted"))["total"] == 1
        links = await agent.client.get(link_path, headers=headers)
        assert links.json()["items"][0]["availability"] == "restricted"
        for url in paths:
            await denied(url)
    finally:
        await engine.dispose()
