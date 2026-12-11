"""The library's two scopes through authenticated HTTP and the Director reader."""

import asyncio
from uuid import UUID

import pytest
from app.access.models import Project, User, Workspace
from app.assets.public_assets import PublicAssetService, PublicDisplay
from app.assets.source_use import SourceUseService
from app.director.library_tools import KnowledgeReadInput, KnowledgeSearchInput, read_library
from app.shared.security import CSRF_HEADER
from app.storage.minio_store import reset_object_store_for_tests
from app.workers.project_files import process_project_files
from tests.fixtures.public_asset_seed import _seed_asset
from tests.unit.test_director_turn_api import _csrf, _project, _register
from tests.unit.test_director_turn_api import api as api
from tests.unit.test_source_parser import _pdf_bytes


@pytest.fixture
def library_http(api):
    client, factory = api
    store = reset_object_store_for_tests()
    workspace = _register(client)
    headers = {CSRF_HEADER: _csrf(client)}
    yield client, factory, store, workspace, headers
    reset_object_store_for_tests()


@pytest.mark.parametrize("extension", ["txt", "pdf"])
def test_institution_original_is_searchable_as_soon_as_upload_returns(library_http, extension):
    client, _, _, _, headers = library_http
    if extension == "txt":
        original = ("旧渡碑文记载古桥迁建。\n" * 80).encode()
        query, location = "旧渡碑文", {"kind": "paragraph", "paragraph_start": 0}
    else:
        original = _pdf_bytes("Archive Bridge")
        query, location = "Archive Bridge", {"kind": "page_region", "page_start": 0}

    uploaded = client.post(
        "/api/v1/library/originals",
        params={
            "filename": f"地方档案.{extension}",
            "title": "地方档案", "tags": "碑刻", "request_key": extension,
        },
        headers=headers,
        content=original,
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()
    assert item["scope"] == "institution" and item["has_original"] and item["can_edit"]

    listed = client.get(
        "/api/v1/library/items", params={"scope": "institution", "category": "碑刻"},
    )
    assert listed.status_code == 200, listed.text
    assert [row["source_id"] for row in listed.json()["items"]] == [item["source_id"]]
    assert listed.json()["total"] == 1

    result = client.get(
        "/api/v1/library/search", params={"scope": "institution", "category": "碑刻", "q": query},
    )
    assert result.status_code == 200, result.text
    hit = next(row for row in result.json() if row["chunk_index"] == 0)
    assert hit["revision_id"] == item["revision_id"] and query in hit["text"]
    assert all(hit["locator"][key] == expected for key, expected in location.items())
    assert "object_key" not in hit

    chunk = f"/api/v1/library/chunks/{hit['chunk_id']}"
    exact = client.get(chunk, params={"expected_hash": hit["content_hash"]})
    assert exact.status_code == 200, exact.text
    assert exact.json()["text"] == hit["text"] and exact.json()["locator"] == hit["locator"]
    assert client.get(chunk, params={"expected_hash": "0" * 64}).status_code == 404

    downloaded = client.get(f"/api/v1/library/originals/{item['revision_id']}")
    assert downloaded.status_code == 200 and downloaded.content == original
    assert downloaded.headers["Content-Disposition"].startswith("attachment;")
    saved = client.get(f"/api/v1/knowledge/entries/{item['source_id']}").json()
    assert "export" in saved["allowed_uses"]


def test_text_edit_preserves_permissions_and_old_citations(library_http):
    client, factory, _, workspace, _ = library_http
    project = _project(client, workspace, "Director library test")
    headers = {CSRF_HEADER: _csrf(client)}
    entries = "/api/v1/knowledge/entries"
    first = client.post(entries, headers=headers, json={
        "workspace_id": workspace, "kind": "summary", "title": "旧河工手记",
        "body": {"text": "旧河工手记原文"}, "tags": ["河工"], "request_key": "entry",
        "allow_ai": False,
    })
    assert first.status_code == 201, first.text
    created = first.json()
    entry = created["entry_id"]
    assert created["publication_status"] == "published"
    first_search = client.get("/api/v1/library/search", params={"q": "原文", "category": "河工"})
    assert first_search.status_code == 200, first_search.text
    [old] = first_search.json()
    before = client.get(f"{entries}/{entry}").json()
    assert "export" in before["allowed_uses"]

    change = {
        "expected_version": created["result_entry_version"], "title": "河工修订手记",
        "body": {"text": "修订手记正文"}, "request_key": "replacement",
    }
    edited = client.post(f"{entries}/{entry}/revisions", headers=headers, json=change)
    assert edited.status_code == 201, edited.text
    latest = edited.json()
    assert latest["revision_id"] != old["revision_id"]
    assert latest["result_entry_version"] == created["result_entry_version"] + 1
    assert client.post(
        f"{entries}/{entry}/revisions", headers=headers,
        json={**change, "title": "过期改动", "request_key": "stale-edit"},
    ).status_code == 409
    assert client.get(f"{entries}/{entry}").json()["allowed_uses"] == before["allowed_uses"]

    page = client.get("/api/v1/library/items", params={"scope": "institution", "category": "河工"})
    assert page.status_code == 200, page.text
    [item] = page.json()["items"]
    assert item["revision_id"] == latest["revision_id"] and item["tags"] == ["河工"]
    assert item["permission"] == "internal_only" and item["permission_revision"] == 1
    assert client.get("/api/v1/library/search", params={"q": "原文"}).json() == []
    restored = client.get(f"/api/v1/library/chunks/{old['chunk_id']}")
    assert restored.status_code == 200 and restored.json()["text"] == "旧河工手记原文"

    async def director_read():
        async with factory() as session:
            owned_workspace = await session.get(Workspace, UUID(workspace))
            assert owned_workspace is not None
            inputs = KnowledgeReadInput(doc_id=UUID(entry), chunk_range={"start": 0, "end": 0})
            return await read_library(
                session, actor_id=owned_workspace.owner_user_id, workspace_id=UUID(workspace),
                project_id=UUID(project), request=inputs,
            )

    visible, references = asyncio.run(director_read())
    assert visible.items == [] and references == []
    permissions_path = f"/api/v1/library/items/knowledge/{entry}/permission"
    enable = {
        "permission": "ai_reference", "expected_permission_revision": item["permission_revision"],
    }
    enabled = client.put(
        permissions_path, headers=headers, json=enable,
    )
    assert enabled.status_code == 200
    assert enabled.json() == {"permission": "ai_reference", "permission_revision": 2}
    assert client.put(permissions_path, headers=headers, json=enable).json() == enabled.json()
    visible, references = asyncio.run(director_read())
    assert [item.text for item in visible.items] == ["修订手记正文"]
    assert len(references) == 1
    permissions = client.put(
        permissions_path, headers=headers,
        json={"permission": "internal_only", "expected_permission_revision": 2},
    )
    assert permissions.status_code == 200
    assert permissions.json() == {"permission": "internal_only", "permission_revision": 3}
    assert client.put(permissions_path, headers=headers, json=enable).status_code == 409
    visible, references = asyncio.run(director_read())
    assert visible.items == [] and references == []
    result = client.get("/api/v1/library/search", params={"q": "修订手记"})
    assert result.status_code == 200, result.text
    [internal] = result.json()
    assert internal["permission"] == "internal_only" and internal["text"] == "修订手记正文"


def test_delayed_cloud_enable_cannot_reverse_a_later_revocation(library_http):
    client, _, _, workspace, _ = library_http
    project = _project(client, workspace, "合成馆藏制作")
    headers = {CSRF_HEADER: _csrf(client)}
    path = f"/api/v1/projects/{project}/library/cloud-access"

    initial = client.get(path)
    assert initial.status_code == 200, initial.text
    assert initial.json() == {"allow_external_cloud": False, "permission_revision": 1}
    enable = {"allow_external_cloud": True, "expected_permission_revision": 1}
    first = client.put(path, headers=headers, json=enable)
    assert first.status_code == 200, first.text
    assert first.json() == {"allow_external_cloud": True, "permission_revision": 2}
    assert client.put(path, headers=headers, json=enable).json() == first.json()
    disabled = client.put(
        path, headers=headers,
        json={"allow_external_cloud": False, "expected_permission_revision": 2},
    )
    assert disabled.status_code == 200 and disabled.json() == {
        "allow_external_cloud": False, "permission_revision": 3,
    }
    assert client.put(path, headers=headers, json=enable).status_code == 409
    assert client.get(path).json() == disabled.json()


def test_project_upload_and_parsing_stays_outside_institution_and_other_projects(library_http):
    client, factory, store, workspace, _ = library_http
    project = _project(client, workspace, "工事档案")
    other = _project(client, workspace, "另一项目")
    headers = {CSRF_HEADER: _csrf(client)}
    path = f"/api/v1/projects/{project}/files"
    uploaded = client.post(
        path, headers=headers, content=("# 旧渠测绘\n旧渠测绘记录。\n" * 60).encode(),
        params={"filename": "旧渠.md", "request_key": "project-source", "allow_ai": "false"},
    )
    assert uploaded.status_code == 201, uploaded.text
    pending = uploaded.json()
    assert pending["status"] == "pending"
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 1, "failed": 0}
    listed = client.get(path)
    assert listed.status_code == 200 and listed.json()[0]["status"] == "parsed"

    params = {"scope": "project", "project_id": project, "q": "旧渠测绘"}
    matches = client.get("/api/v1/library/search", params=params)
    assert matches.status_code == 200, matches.text
    hit = matches.json()[0]
    assert hit["kind"] == "project_file" and hit["revision_id"] == pending["revision_id"]
    assert hit["permission"] == "internal_only" and hit["locator"]["section"] == "旧渠测绘"
    assert client.get(
        "/api/v1/library/search", params={"scope": "institution", "q": "旧渠测绘"},
    ).json() == []
    assert client.get("/api/v1/library/search", params={**params, "project_id": other}).json() == []
    path = f"/api/v1/library/chunks/{hit['chunk_id']}"
    assert client.get(path, params={"project_id": project}).json()["text"] == hit["text"]
    assert client.get(path, params={"project_id": other}).status_code == 404
    assert client.get(path).status_code == 404

    async def director_search():
        async with factory() as session:
            owned_workspace = await session.get(Workspace, UUID(workspace))
            assert owned_workspace is not None
            return await read_library(
                session, actor_id=owned_workspace.owner_user_id, workspace_id=UUID(workspace),
                project_id=UUID(project),
                request=KnowledgeSearchInput(query="旧渠测绘", scope="project"),
            )

    visible, references = asyncio.run(director_search())
    assert visible.items == [] and references == []


def test_shared_institution_items_require_switching_to_their_workspace_to_edit(library_http):
    client, factory, _, workspace, _ = library_http
    project = _project(client, workspace, "Publication project")
    headers = {CSRF_HEADER: _csrf(client)}
    other = client.post("/api/v1/workspaces", headers=headers, json={"name": "共享视图"})
    assert other.status_code == 201, other.text
    elsewhere = {**headers, "X-Workspace-Id": other.json()["id"]}
    entries = "/api/v1/knowledge/entries"
    payload = {
        "workspace_id": workspace, "kind": "summary", "title": "馆藏手记",
        "body": {"text": "馆藏正文"}, "request_key": "scoped-note",
    }
    assert client.post(entries, headers=elsewhere, json=payload).status_code == 404
    response = client.post(entries, headers=headers, json=payload)
    assert response.status_code == 201, response.text
    note = response.json()

    async def publish_media():
        async with factory() as session:
            selected = await session.get(Workspace, UUID(workspace))
            owning_project = await session.get(Project, UUID(project))
            assert selected is not None and owning_project is not None
            owner = await session.get(User, selected.owner_user_id)
            assert owner is not None
            version, artifact = await _seed_asset(session, project=owning_project, owner=owner)
            await SourceUseService(session, actor=owner, project=owning_project).declare(
                artifact_id=artifact.id, allowed_uses=["library_reference"],
                statement="合成馆藏影像已允许浏览", request_key="library-image",
            )
            publication = await PublicAssetService(session, actor=owner).publish(
                version.id, display=PublicDisplay("馆藏影像", "合成影像", []),
            )
            await session.commit()
            return publication

    media = asyncio.run(publish_media())
    listed = client.get("/api/v1/library/items", params={"scope": "institution"}, headers=elsewhere)
    assert listed.status_code == 200, listed.text
    assert {(item["source_id"], item["can_edit"]) for item in listed.json()["items"]} == {
        (note["entry_id"], False), (str(media.id), False),
    }

    update = {
        "expected_version": note["result_entry_version"], "request_key": "edit",
        "title": "馆藏手记重订", "body": {"text": "新正文"},
    }
    note_path = f"{entries}/{note['entry_id']}"
    media_path = f"/api/v1/public-assets/{media.id}"
    withdrawal = {"expected_revision": media.revision, "withdrawn": True}
    assert client.post(f"{note_path}/revisions", headers=elsewhere, json=update).status_code == 404
    assert client.post(f"{note_path}/withdraw", headers=elsewhere, json={
        "expected_version": note["result_entry_version"], "request_key": "withdraw",
    }).status_code == 404
    assert client.patch(media_path, headers=elsewhere, json=withdrawal).status_code == 404

    for kind, source_id in (("knowledge", note["entry_id"]), ("public_asset", media.id)):
        permission = f"/api/v1/library/items/{kind}/{source_id}/permission"
        payload = {"permission": "internal_only", "expected_permission_revision": 1}
        assert client.put(permission, headers=elsewhere, json=payload).status_code == 404
        restored = client.put(permission, headers=headers, json=payload)
        assert restored.status_code == 200
        assert restored.json() == {"permission": "internal_only", "permission_revision": 2}

    assert client.post(f"{note_path}/revisions", headers=headers, json=update).status_code == 201
    assert client.patch(media_path, headers=headers, json=withdrawal).status_code == 200


def test_knowledge_draft_remains_manageable_but_unsearchable_until_published(library_http):
    client, _, _, workspace, _ = library_http
    headers = {CSRF_HEADER: _csrf(client)}
    entries = "/api/v1/knowledge/entries"
    content = {"title": "河渠修复日志", "body": {"text": "河渠修复日志"}}
    response = client.post(entries, headers=headers, json={
        **content, "workspace_id": workspace, "kind": "summary",
        "operation": "save_draft", "request_key": "new-draft",
    })
    assert response.status_code == 201, response.text
    draft = response.json()
    assert draft["publication_status"] == "draft"
    items = client.get("/api/v1/library/items", params={"scope": "institution"}).json()["items"]
    assert any(row["source_id"] == draft["entry_id"] and row["status"] == "draft" for row in items)
    search = "/api/v1/library/search"
    assert client.get(search, params={"q": "河渠"}).json() == []
    response = client.post(f"{entries}/{draft['entry_id']}/revisions", headers=headers, json={
        **content, "expected_version": draft["result_entry_version"],
        "operation": "publish", "request_key": "confirm-publish",
    })
    assert response.status_code == 201, response.text
    assert response.json()["publication_status"] == "published"
    assert client.get(search, params={"q": "河渠"}).json()
