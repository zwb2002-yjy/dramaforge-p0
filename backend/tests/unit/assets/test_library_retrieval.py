from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.library_service import LibraryService
from app.assets.project_files import ProjectFileService
from app.assets.source_retrieval import SourceRetrieval
from app.shared.errors import NotFoundError
from app.storage.minio_store import InMemoryObjectStore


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
    library, retrieval, _, _ = library_world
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
        title="水乡古桥", text="新校文字", permission="internal_only", request_key="second",
    )
    assert newer.tags == ["桥梁"]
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
