"""Director library continuations under the real executor, source checks and receipt journal."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.access.models import Project, User
from app.assets.library_models import LibrarySearchChunk
from app.assets.library_service import LibraryService
from app.assets.project_files import ProjectFileService
from app.assets.source_permissions import SourcePermissions
from app.assets.source_retrieval import SourceRetrieval
from app.assets.source_use import SourceUseService
from app.contracts.agent import AgentMessage, AgentToolCall
from app.director.agent_audit import result_fingerprint
from app.director.agent_harness import AgentHalt
from app.director.agent_leases import AgentLease
from app.director.agent_paging import digest, encoded
from app.director.agent_sessions import AgentSessions
from app.director.agent_sources import AgentSourceBasis, read_source_basis
from app.director.library_tools import LIBRARY_TOOLS, KnowledgeSearchInput, read_library
from app.director.proposal_bridge import FilmPlanBridge, ProposalBridge
from app.director.turn_models import DirectorTurn
from app.director.turn_sources import TurnSources
from app.storage.minio_store import InMemoryObjectStore
from sqlalchemy import select
from test_director_agent_tools import _thread
from test_director_agent_tools import world as world
from test_director_read_pages import _budget

CHUNKS = "knowledge_read_chunk"
SEARCH = "knowledge_search"
LIST = "project_reference_list"


async def _bridge(w):
    ctx = w.context
    sessions = AgentSessions(
        w.factory, actor_id=ctx.actor_id, workspace_id=ctx.workspace_id, project_id=ctx.project_id,
    )
    registry = w.executor.registry
    specs = {spec.name: spec for spec in registry.specs(ctx) if spec.name in LIBRARY_TOOLS}
    async with w.factory() as session:
        await _thread(w, session)
        session.add(DirectorTurn(
            id=ctx.turn_id, project_id=ctx.project_id, workspace_id=ctx.workspace_id,
            actor_id=ctx.actor_id, thread_id=ctx.thread_id, scope_type="project",
            scope_entity_id=ctx.project_id, turn_kind="agent", status="thinking",
            request_key="library-pages", context_hash="1" * 64,
            intent_snapshot={"tools": [spec.model_dump(mode="json") for spec in specs.values()]},
            response_summary={"source_basis": AgentSourceBasis().model_dump(mode="json")},
        ))
        await session.commit()

    async def guard(session, turn_id, lease):
        return await sessions.turn(session, turn_id)

    bridge = ProposalBridge(
        sessions, TurnSources(sessions), SimpleNamespace(guard=guard),
        FilmPlanBridge(sessions, None, None), registry, None,
    )

    async def call(name, arguments, step, *, context=None, error=None):
        request = AgentToolCall(
            name=name, arguments=arguments, call_id=f"library-{step}-" + '桥"\\' * 15,
        )
        receipt = await bridge.tool_step(context or ctx, AgentLease(), request, step)
        assert receipt["result_hash"] == result_fingerprint(receipt)
        assert not receipt["truncated"]
        if error:
            assert not receipt["ok"] and receipt["data"] is None
            assert receipt["error"]["code"] == error
            return
        assert receipt["ok"], receipt["error"]
        assert len(encoded(receipt)) <= specs[name].max_result_bytes
        wire = AgentMessage(
            role="tool", tool_call_id=request.call_id,
            content=json.dumps(receipt, ensure_ascii=False),
        )
        page = json.loads(wire.content)["data"]
        assert bool(page["next_cursor"]) == page["has_more"]
        async with w.factory() as session:
            turn = await sessions.turn(session, ctx.turn_id)
            record = turn.response_summary["tool_source_bases"][request.call_id]
            assert record["result_hash"] == receipt["result_hash"]
            refs = read_source_basis(record["source_basis"]).library_refs
            assert all(ref.origin_turn_id == ctx.turn_id for ref in refs)
            entries = [page["fragment"]] if page.get("fragment") else page["items"]
            sent = [entry.get("citation", entry) for entry in entries]
            assert len(refs) == len(sent)
            assert {(str(r.doc_id), str(r.revision_id), str(r.chunk_id), r.content_hash)
                    for r in refs} == {
                (r["doc_id"], r["revision_id"], str(r.get("chunk_id")), r.get("content_hash"))
                for r in sent
            }
        return page

    return call


async def _knowledge(w, *, oversized=False):
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        service = LibraryService(
            session, actor=owner, workspace_id=w.context.workspace_id, store=InMemoryObjectStore(),
        )
        item = await service.save_knowledge(
            title="桥记", text="河畔古桥" * 600, request_key="first",
        )
        chunks = list(await session.scalars(select(LibrarySearchChunk).where(
            LibrarySearchChunk.revision_id == item.revision_id,
        ).order_by(LibrarySearchChunk.ordinal)))
        assert len(chunks) == 4
        if oversized:
            # Simulate an indivisible imported passage larger than the standard tool budget.
            long_text = '灯影"\n\\🪷' * 4000
            chunks[1].text_content = long_text
            chunks[1].content_hash = hashlib.sha256(long_text.encode()).hexdigest()
        await session.commit()
    return item, chunks


async def _permission(w, kind, source_id, enabled):
    async with w.factory() as session:
        owner = await session.get(User, w.context.actor_id)
        await SourcePermissions(session, owner).put(kind, source_id, allow_ai=enabled)
        await session.commit()


async def test_long_passage_round_trips_with_exact_citation_and_receipts(world):
    item, chunks = await _knowledge(world, oversized=True)
    call = await _bridge(world)
    args = {"doc_id": str(item.source_id), "chunk_range": {"start": 0, "end": 3}}
    first = await call(CHUNKS, args, 1)
    assert first == await call(CHUNKS, args, 1)
    assert (first["start"], first["end"], first["total"]) == (0, 1, 4)
    assert first["items"][0]["text"] == chunks[0].text_content and not first["fragment"]
    page, parts, offset = first, [], 0
    for step in range(2, 10):
        page = await call(CHUNKS, {**args, "cursor": page["next_cursor"]}, step)
        assert page["revision"] == first["revision"]
        if not page["has_more"]:
            break
        fragment = page["fragment"]
        assert page["items"] == [] and (page["start"], page["end"]) == (1, 2)
        assert fragment["citation"]["chunk_id"] == str(chunks[1].id)
        assert fragment["citation"]["content_hash"] == chunks[1].content_hash
        assert fragment["fragment_hash"] == digest(fragment["text"])
        assert fragment["start"] == offset < fragment["end"]
        offset = fragment["end"]
        parts.append(fragment["text"])
    assert len(parts) > 1 and "".join(parts) == chunks[1].text_content
    assert offset == len(chunks[1].text_content)
    assert page["next_cursor"] is None and page["fragment"] is None
    assert [entry["citation"]["chunk_id"] for entry in page["items"]] == [
        str(chunk.id) for chunk in chunks[2:]
    ]
    await _permission(world, "knowledge", item.source_id, False)
    await call(CHUNKS, {**args, "cursor": first["next_cursor"]}, 10, error="ContextStale")
    with pytest.raises(AgentHalt, match="context_stale"):
        await call(CHUNKS, args, 1)
    empty = await call(CHUNKS, args, 11)
    assert empty["items"] == [] and not empty["has_more"] and empty["total"] == 0


async def test_chunk_cursor_binds_query_scope_position_and_permission(world, monkeypatch):
    _budget(monkeypatch, CHUNKS, 3400)
    item, chunks = await _knowledge(world)
    call = await _bridge(world)
    args = {"doc_id": str(item.source_id), "chunk_range": {"start": 1, "end": 3}}
    first = await call(CHUNKS, args, 1)
    assert [i["citation"]["chunk_id"] for i in first["items"]] == [str(chunks[1].id)]
    cursor = first["next_cursor"]
    resume = {**args, "cursor": cursor}
    await call(CHUNKS, {**resume, "cursor": cursor[:-1] + "1"}, 2, error="ContextStale")
    await call(CHUNKS, {**resume, "doc_id": str(uuid4())}, 3, error="ContextStale")
    await call(CHUNKS, {**resume, "chunk_range": {"start": 0, "end": 3}}, 4, error="ContextStale")
    scene = world.context.model_copy(update={
        "scope_type": "scene", "scope_entity_id": world.scene_id,
    })
    await call(CHUNKS, resume, 5, context=scene, error="ContextStale")
    other = world.context.model_copy(update={"thread_id": uuid4()})
    await call(CHUNKS, resume, 6, context=other, error="ContextStale")
    await call(CHUNKS, {**resume, "cursor": "bad"}, 7, error="ToolInputInvalid")
    await _permission(world, "knowledge", item.source_id, False)
    await _permission(world, "knowledge", item.source_id, True)
    await call(CHUNKS, resume, 8, error="ContextStale")
    new = await call(CHUNKS, args, 9)
    async with world.factory() as session:
        owner = await session.get(User, world.context.actor_id)
        service = LibraryService(
            session, actor=owner, workspace_id=world.context.workspace_id,
            store=InMemoryObjectStore(),
        )
        await service.save_knowledge(
            entry_id=item.source_id, expected_version=item.version, title="桥记",
            text="河畔古桥" * 600, request_key="second",
        )
        await session.commit()
    await call(CHUNKS, {**args, "cursor": new["next_cursor"]}, 10, error="ContextStale")


async def test_directory_filters_and_binds_unseen_documents(world, monkeypatch):
    _budget(monkeypatch, LIST, 1800)
    ctx = world.context
    async with world.factory() as session:
        owner = await session.get(User, ctx.actor_id)
        files = ProjectFileService(
            session, actor=owner, project_id=ctx.project_id, store=InMemoryObjectStore(),
        )
        for index in range(8):
            uploaded = await files.upload(
                filename=f"{index}-" + "馆藏" * 50 + ".md", data=f"档案正文{index}".encode(),
                mime_type="text/markdown", request_key=f"file-{index}", allow_ai=index != 2,
            )
            await files.extract(uploaded.id)
        project = await session.get(Project, ctx.project_id)
        await SourceUseService(session, actor=owner, project=project).declare(
            file_revision_id=uploaded.id, expected_version=2, allowed_uses=["creation"],
            statement="不得研究", request_key="deny-research",
        )
        expected, total = await SourceRetrieval(
            session, actor_id=ctx.actor_id, workspace_id=ctx.workspace_id,
            project_id=ctx.project_id,
        ).project_reference_list(audience="director")
        assert total == 6
        await session.commit()
    call = await _bridge(world)
    args = {"limit": 4, "offset": 1}
    first = await call(LIST, args, 1)
    assert 1 <= len(first["items"]) < 4
    page, rows = first, []
    for step in range(2, 9):
        assert page["revision"] == first["revision"] and page["total"] == total
        assert page["start"] == 1 + len(rows) < page["end"]
        rows.extend(page["items"])
        assert page["end"] == 1 + len(rows)
        if not page["has_more"]:
            break
        page = await call(LIST, {**args, "cursor": page["next_cursor"]}, step)
    assert page["next_cursor"] is None and "档案正文" not in str(rows)
    assert [(i["doc_id"], i["title"]) for i in rows] == [
        (str(i.source_id), i.title) for i in expected[1:]
    ]
    resume = {**args, "cursor": first["next_cursor"]}
    await call(LIST, {**resume, "offset": 0}, 9, error="ContextStale")
    await call(LIST, {**resume, "limit": 3}, 10, error="ContextStale")
    await _permission(world, "project_file", expected[-1].source_id, False)
    await call(LIST, resume, 11, error="ContextStale")
    await _permission(world, "project_file", expected[-1].source_id, True)
    await call(LIST, resume, 12, error="ContextStale")
    fresh = await call(LIST, {"limit": 1}, 13)
    assert len(fresh["items"]) == 1 and fresh["has_more"]
    async with world.factory() as session:
        owner = await session.get(User, ctx.actor_id)
        project = await session.get(Project, ctx.project_id)
        await SourceUseService(session, actor=owner, project=project).declare(
            file_revision_id=expected[-1].revision_id, expected_version=2,
            allowed_uses=["research"], statement="仅限研究", request_key="narrow",
        )
        await session.commit()
    await call(LIST, {"limit": 1, "cursor": fresh["next_cursor"]}, 14, error="ContextStale")


async def test_search_reopens_frozen_ranking_without_resubmitting_query(world, monkeypatch):
    _budget(monkeypatch, SEARCH, 3400)
    item, chunks = await _knowledge(world)
    call = await _bridge(world)
    args = {"query": "古桥", "scope": "institution", "top_k": 4}
    first = await call(SEARCH, args, 1)
    assert first["total"] == 4 and len(first["items"]) == 1

    def unexpected(*args, **kwargs):
        pytest.fail("A continuation must never repeat ranking or embedding")

    monkeypatch.setattr("app.director.library_tools.configured_embedding", unexpected)
    monkeypatch.setattr(SourceRetrieval, "search", unexpected)
    page, ids = first, []
    for step in range(2, 6):
        ids.extend(entry["citation"]["chunk_id"] for entry in page["items"])
        if not page["has_more"]:
            break
        page = await call(SEARCH, {**args, "cursor": page["next_cursor"]}, step)
        assert page["revision"] == first["revision"]
    assert page["next_cursor"] is None
    assert ids == sorted(str(chunk.id) for chunk in chunks)
    resume = {**args, "cursor": first["next_cursor"]}
    await call(SEARCH, {**resume, "query": "桥"}, 6, error="ContextStale")
    await call(SEARCH, {**resume, "scope": "project"}, 7, error="ContextStale")
    await _permission(world, "knowledge", item.source_id, False)
    await call(SEARCH, resume, 8, error="ContextStale")


async def test_material_derived_query_stays_local(world, monkeypatch):
    ctx = world.context
    monkeypatch.setattr(
        "app.director.library_tools.configured_embedding",
        lambda _: SimpleNamespace(local_only=False),
    )

    async def lexical(self, query, **kwargs):
        assert self._embedding is None
        return []

    monkeypatch.setattr(SourceRetrieval, "search", lexical)
    basis = AgentSourceBasis().model_copy(update={"material_reads": (object(),)})
    async with world.factory() as session:
        page, refs = await read_library(
            session, actor_id=ctx.actor_id, workspace_id=ctx.workspace_id,
            project_id=ctx.project_id,
            request=KnowledgeSearchInput(query="灯会"), query_sources=basis,
        )
    assert page.items == [] and not page.has_more and not refs


async def test_indivisible_citation_over_budget_never_sends_partial_evidence(world, monkeypatch):
    _budget(monkeypatch, CHUNKS, 1500)
    item, chunks = await _knowledge(world)
    async with world.factory() as session:
        row = await session.get(LibrarySearchChunk, chunks[0].id)
        row.locator = {"section": "不可截取的定位" * 200}
        await session.commit()
    call = await _bridge(world)
    args = {"doc_id": str(item.source_id), "chunk_range": {"start": 0, "end": 0}}
    await call(CHUNKS, args, 1, error="ToolResultTooLarge")
