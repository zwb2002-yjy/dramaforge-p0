from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.knowledge import KnowledgeService
from app.assets.library_service import LibraryService
from app.assets.project_files import ProjectFileService
from app.assets.public_assets import PublicAssetService, PublicDisplay
from app.assets.research import ResearchService
from app.assets.source_permissions import SourcePermissions
from app.assets.source_retrieval import SourceRetrieval
from app.assets.source_use import SourceUseService
from app.shared.errors import NotFoundError
from app.storage.minio_store import InMemoryObjectStore
from tests.fixtures.public_asset_seed import _seed_asset


@pytest.fixture
async def library_world(session):
    owner = User(email=f"library-{uuid4()}@example.test", display_name="馆员", password_hash="x")
    session.add(owner)
    await session.flush()
    workspace = Workspace(name="地方馆藏", owner_user_id=owner.id)
    session.add(workspace)
    await session.flush()
    project = Project(workspace_id=workspace.id, name="地方志", aspect_ratio="16:9", budget_limit=0)
    session.add(project)
    await session.flush()
    store = InMemoryObjectStore()
    service = LibraryService(session, actor=owner, workspace_id=workspace.id, store=store)
    retrieval = SourceRetrieval(
        session, actor_id=owner.id, workspace_id=workspace.id, project_id=project.id,
    )
    files = ProjectFileService(session, store=store, actor=owner, project_id=project.id)
    return service, retrieval, files, store


async def test_library_saves_searchable_versions_and_open_historical_citations(library_world):
    library, retrieval, files, _ = library_world
    saved = await library.save_knowledge(
        title="水乡古桥", text="东岸有一座明代古石桥。" * 78,
        tags=["桥梁"], request_key="first",
    )
    assert saved.status == "published" and saved.can_edit
    hits = await retrieval.search("古桥", category="桥梁", audience="director")
    assert hits and hits[0].source_id == saved.source_id
    old = hits[0]
    assert 400 <= len(old.text) <= 600
    newer = await library.save_knowledge(
        entry_id=saved.source_id, expected_version=saved.version,
        title="水乡古桥", text="新校文字", request_key="second",
    )
    assert newer.tags == ["桥梁"]
    permissions = SourcePermissions(files.session, files.actor)
    observed = await permissions.get_state("knowledge", saved.source_id)
    await permissions.put_state(
        "knowledge", saved.source_id, allow_ai=False,
        expected_permission_revision=observed.permission_revision,
    )
    assert await retrieval.search("水乡", audience="director") == []
    assert (await retrieval.read_chunk(old.chunk_id)).text == old.text
    with pytest.raises(NotFoundError):
        await retrieval.read_chunk(old.chunk_id, audience="director")


async def test_project_extracts_markdown_and_preserves_section_and_paragraph(library_world):
    _, retrieval, files, _ = library_world
    data = "# 河工\n" + ("古桥修缮沿革。\n" * 130)
    uploaded = await files.upload(
        filename="河工.md", data=data.encode(), mime_type="text/markdown", request_key="markdown",
    )
    assert uploaded.status == "pending"
    waiting, _ = await retrieval.project_reference_list()
    assert waiting[0].revision_id == uploaded.id
    assert await retrieval.project_reference_list(audience="director") == ([], 0)
    await files.extract(uploaded.id)
    ready, count = await retrieval.project_reference_list(audience="director")
    assert count == 1 and ready[0].revision_id == uploaded.id
    hits = await retrieval.search("古桥修缮", scope="project", audience="director")
    assert hits and hits[0].revision_id == uploaded.id
    assert 400 <= len(hits[0].text) <= 600
    assert hits[0].locator["section"] == "河工"
    assert hits[0].locator["file_revision_id"] == str(uploaded.id)
    assert hits[0].locator["spans"]


async def test_institution_original_has_no_project_and_keeps_old_storage(library_world):
    library, retrieval, _, store = library_world
    original = "# 石刻\n地方志的古桥石刻\n".encode()

    async def data():
        yield original

    saved = await library.upload_knowledge(filename="古桥.md", data=data(), request_key="upload")
    assert saved.scope == "institution" and saved.has_original
    uploaded = await library.knowledge_original(saved.revision_id)
    assert uploaded.object_key.startswith("knowledge/")
    assert await store.get_bytes(object_key=uploaded.object_key) == original
    [old] = await retrieval.search("石刻", scope="institution", audience="director")
    updated = await library.save_knowledge(
        entry_id=saved.source_id, expected_version=saved.version, title="碑文", text="机构资料原件",
        request_key="upload-edit",
    )
    assert (await library.knowledge_original(updated.revision_id)).object_key == uploaded.object_key
    assert (await retrieval.read_chunk(old.chunk_id)).locator == old.locator


async def test_institution_material_is_shared_but_project_originals_and_drafts_are_not(
    library_world,
):
    library, first_retrieval, files, store = library_world
    session, first_owner = files.session, files.actor
    first_project = await session.get(Project, files.project_id)
    assert first_project is not None
    published = await library.save_knowledge(
        title="机构共读条目", text="石桥典藏", request_key="institution-shared",
    )

    async def original_data():
        yield "机构上传古桥原件".encode()

    original = await library.upload_knowledge(
        filename="古桥.txt", data=original_data(), request_key="institution-original",
    )
    knowledge = KnowledgeService(session, actor=first_owner)
    draft = await knowledge.create_entry(
        workspace_id=first_project.workspace_id, kind="summary", title="待定草稿",
        body={"text": "草稿秘密候选"}, allowed_uses=None, public_source_notes=None,
        source_links=[], operation="save_draft", request_key="institution-draft",
    )
    uploaded = await files.upload(
        filename="项目专属.txt", data="项目专属原件".encode(), mime_type="text/plain",
        request_key="project-private",
    )
    await files.extract(uploaded.id)
    [private_file] = await first_retrieval.search("项目专属", scope="project")
    await ResearchService(session, actor=first_owner, project_id=first_project.id).create_result(
        kind="summary", body={"text": "项目研究内参"}, verification="unverified", citations=[],
        request_key="project-research-private",
    )
    [private_research] = await first_retrieval.search("研究内参", scope="project")

    media_version, artifact = await _seed_asset(session, project=first_project, owner=first_owner)
    await SourceUseService(session, actor=first_owner, project=first_project).declare(
        artifact_id=artifact.id, allowed_uses=["library_reference"],
        statement="合成公开馆藏影像", request_key="institution-media-license",
    )
    media = await PublicAssetService(session, actor=first_owner).publish(
        media_version.id, display=PublicDisplay("机构影像", "公开题名", []),
    )

    other = User(email=f"reader-{uuid4()}@example.test", display_name="读者", password_hash="x")
    session.add(other)
    await session.flush()
    workspace = Workspace(name="另一工作区", owner_user_id=other.id)
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id, name="另一项目", aspect_ratio="16:9", budget_limit=0,
    )
    session.add(project)
    await session.flush()
    reader = SourceRetrieval(
        session, actor_id=other.id, workspace_id=workspace.id, project_id=project.id,
    )
    items, total = await reader.list_items(scope="institution")
    assert total == 3 and {item.source_id for item in items} == {
        published.source_id, original.source_id, media.id,
    }
    assert all(not item.can_edit for item in items)
    public_metadata = next(item for item in items if item.source_id == media.id)
    assert public_metadata.preview_item_id is None and not public_metadata.has_original
    [hit] = await reader.search("石桥典藏", scope="institution", audience="director")
    assert hit.source_id == published.source_id
    assert (await reader.read_chunk(hit.chunk_id)).text == "石桥典藏"
    assert await reader.list_chunks(draft.entry_id, draft.revision_id) == ([], 0)
    assert await reader.search("草稿秘密") == []
    assert await reader.search("项目专属") == [] and await reader.search("研究内参") == []
    for private_hit in (private_file, private_research):
        with pytest.raises(NotFoundError):
            await reader.read_chunk(private_hit.chunk_id)

    other_library = LibraryService(session, actor=other, workspace_id=workspace.id, store=store)
    raw = await other_library.knowledge_original(original.revision_id)
    assert await store.get_bytes(object_key=raw.object_key) == "机构上传古桥原件".encode()
    with pytest.raises(NotFoundError):
        await other_library.knowledge_original(uploaded.id)
    with pytest.raises(NotFoundError):
        await PublicAssetService(session, actor=other).read_content(media.id, media.items[0].id)
