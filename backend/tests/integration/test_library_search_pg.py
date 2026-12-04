"""Search the new library through a disposable migrated PostgreSQL database."""

import json
from collections.abc import Sequence
from uuid import uuid4

import httpx
from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.knowledge import KnowledgeService
from app.assets.library_models import LibrarySearchChunk, LibrarySearchEmbedding
from app.assets.library_service import LibraryService
from app.assets.project_files import ProjectFileService
from app.assets.research import ResearchService
from app.assets.retrieval_embedding import GatewayEmbedding
from app.assets.source_permissions import SourcePermissions
from app.assets.source_retrieval import SourceRetrieval
from app.config import Settings
from app.director.agent_sources import AgentSourceBasis
from app.director.library_citations import LibraryReference
from app.director.library_tools import KnowledgeSearchInput, read_library
from app.shared.production_source_evidence import LibraryContextAccess, MediaContextSourceGrant
from app.storage.minio_store import InMemoryObjectStore
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import _alembic, _async_url, _create_database, _drop_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


class LocalEmbedding:
    model_key = "synthetic-local/library-v1"
    local_only = True

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        self.calls += 1
        return [[1.0, 0.0] if ("桥" in item or "水利" in item) else [0.0, 1.0] for item in texts]


async def test_cjk_trigrams_title_weight_and_optional_vectors():
    dbname = f"library_pg_{uuid4().hex[:12]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            owner = User(email=f"pg-library-{uuid4()}@example.test", display_name="馆员",
                         password_hash="x")
            session.add(owner)
            await session.flush()
            workspace = Workspace(name="地方馆藏", owner_user_id=owner.id)
            session.add(workspace)
            await session.flush()
            library = LibraryService(session, actor=owner, workspace_id=workspace.id)
            title_hit = await library.save_knowledge(
                title="河岸古石桥修葺", text="本地考察纪要。",
                tags=["桥梁"], request_key="title-hit",
            )
            await library.save_knowledge(
                title="馆藏札记", text="河岸古石桥修葺前后两次更换石板。",
                tags=["桥梁"], request_key="body-hit",
            )
            await library.save_knowledge(
                title="临时馆藏目录", text="现代建筑馆藏。", request_key="unrelated",
            )
            retrieval = SourceRetrieval(session, actor_id=owner.id, workspace_id=workspace.id)
            exact = await retrieval.search("河岸古石桥修葺", category="桥梁")
            assert len(exact) == 2 and exact[0].source_id == title_hit.source_id
            fuzzy = await retrieval.search("河岸古石桥修缮", category="桥梁")
            assert fuzzy and fuzzy[0].source_id == title_hit.source_id
            index_sql = await session.scalar(text("""
                SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_library_search_trgm'
            """))
            assert index_sql and "gin_trgm_ops" in index_sql
            await session.commit()

            local = LocalEmbedding()
            optional = SourceRetrieval(
                session, actor_id=owner.id, workspace_id=workspace.id, embedding=local,
            )
            # Missing extension keeps a valid lexical query fully usable.
            assert (await optional.search("古石桥", audience="director")) and local.calls == 0
            available = await session.scalar(text("""
                SELECT EXISTS (SELECT FROM pg_available_extensions WHERE name = 'vector')
            """))
            if available:
                await session.execute(text("CREATE EXTENSION vector WITH SCHEMA public"))
                await session.commit()
                hits = await optional.search("水利文献", audience="director")
                assert hits and local.calls == 1
                assert all("桥" in item.title or "桥" in item.text for item in hits)
                assert await session.scalar(
                    select(func.count()).select_from(LibrarySearchEmbedding),
                )
    finally:
        await engine.dispose()
        await _drop_database(dbname)


class ExactEmbedding:
    """Give an otherwise unmatchable passage and query the same synthetic vector."""

    model_key = "synthetic-local/multi-session-v1"
    local_only = True

    def __init__(self, passage: str) -> None:
        self._passage = passage

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return [
            [1.0, 0.0] if value in {"unrelated catalogue query", self._passage} else [0.0, 1.0]
            for value in texts
        ]


async def test_late_semantic_passage_is_indexed_across_read_only_sessions():
    dbname = f"library_semantic_{uuid4().hex[:12]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            await session.execute(text("CREATE EXTENSION vector WITH SCHEMA public"))
            owner = User(
                email=f"semantic-{uuid4()}@example.test", display_name="馆员", password_hash="x",
            )
            session.add(owner)
            await session.flush()
            workspace = Workspace(name="地方馆藏", owner_user_id=owner.id)
            session.add(workspace)
            await session.flush()
            owner_id, workspace_id = owner.id, workspace.id
            library = LibraryService(session, actor=owner, workspace_id=workspace_id)
            for volume in range(4):
                sections = [
                    f"第{volume}卷第{section}条：{'馆藏碑记' * 104}。" for section in range(35)
                ]
                await library.save_knowledge(
                    title=f"馆藏碑记卷{volume}", text="\n".join(sections),
                    request_key=f"volume-{volume}",
                )
            corpus = (await session.scalars(
                select(LibrarySearchChunk).order_by(LibrarySearchChunk.id),
            )).all()
            assert len(corpus) > 128
            target = corpus[-1]
            assert sum(chunk.text_content == target.text_content for chunk in corpus) == 1
            target_id, passage = target.id, target.text_content

        async with factory() as session:
            lexical = SourceRetrieval(session, actor_id=owner_id, workspace_id=workspace_id)
            assert await lexical.search("unrelated catalogue query", audience="director") == []

        embedding = ExactEmbedding(passage)
        hits = []
        # Each caller rolls back its own read transaction. The next request must
        # see committed progress, and rank the late UUID outside the old prefix.
        for _ in range((len(corpus) + 14) // 15 + 1):
            async with factory() as session:
                retrieval = SourceRetrieval(
                    session, actor_id=owner_id, workspace_id=workspace_id, embedding=embedding,
                )
                hits = await retrieval.search("unrelated catalogue query", audience="director")
            if hits:
                break
        assert [hit.chunk_id for hit in hits] == [target_id]
        async with factory() as session:
            stored = await session.scalar(select(func.count()).select_from(LibrarySearchEmbedding))
            assert stored is not None and stored > 128
            assert await session.get(LibrarySearchEmbedding, (target_id, embedding.model_key))
    finally:
        await engine.dispose()
        await _drop_database(dbname)


async def test_shared_knowledge_is_rechecked_in_other_owners_production_context():
    dbname = f"library_sharing_{uuid4().hex[:12]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            owner, reader = [
                User(email=f"library-share-{uuid4()}@example.test", display_name=name,
                     password_hash="x")
                for name in ("馆员", "编剧")
            ]
            session.add_all([owner, reader])
            await session.flush()
            source, target = [
                Workspace(name=name, owner_user_id=actor.id)
                for name, actor in [("馆藏", owner), ("制作", reader)]
            ]
            session.add_all([source, target])
            await session.flush()
            consumer = Project(
                workspace_id=target.id, name="制作项目", aspect_ratio="16:9", budget_limit=0,
            )
            session.add(consumer)
            await session.flush()
            library = LibraryService(session, actor=owner, workspace_id=source.id)
            document = await library.save_knowledge(
                title="机构石桥史料", text="两次维修的是同一座石桥。", request_key="share",
            )
            lookup = SourceRetrieval(
                session, actor_id=reader.id, workspace_id=target.id, project_id=consumer.id,
            )
            [hit] = await lookup.search("石桥", scope="institution", audience="director")
            assert hit.source_id == document.source_id
            frozen = MediaContextSourceGrant(
                origin_turn_id=uuid4(), origin_snapshot_hash="a" * 64,
                content_hash=hit.content_hash, input_role="context:0", source_revisions={},
                access=LibraryContextAccess(
                    source_kind="knowledge", scope="institution", doc_id=hit.source_id,
                    revision_id=hit.revision_id, chunk_id=hit.chunk_id,
                    content_hash=hit.content_hash,
                ),
            )

            async def allowed(*, live: bool):
                return await session.scalar(text("""
                    SELECT app.context_library_matches(
                        :consumer, CAST(:selection AS jsonb), :live, ARRAY['creation','export']
                    )
                """), {
                    "consumer": consumer.id,
                    "selection": json.dumps(frozen.model_dump(mode="json")),
                    "live": live,
                })

            assert await allowed(live=True)
            relabeled = await library.save_knowledge(
                entry_id=document.source_id, expected_version=document.version,
                title="同一史料的新编目", tags=["馆藏古桥"], text="两次维修的是同一座石桥。",
                request_key="metadata-only",
            )
            assert relabeled.revision_id != frozen.access.revision_id
            [current] = await lookup.search("石桥", scope="institution", audience="director")
            assert (current.revision_id, current.content_hash) == (
                relabeled.revision_id, frozen.content_hash,
            )
            assert await allowed(live=True)
            changed = await library.save_knowledge(
                entry_id=document.source_id, expected_version=relabeled.version,
                title=relabeled.title, text="正文已经校正为三次维修。", request_key="changed-body",
            )
            assert changed.revision_id != relabeled.revision_id
            assert not await allowed(live=True)
            assert await allowed(live=False)
            await SourcePermissions(session, owner).put(
                "knowledge", document.source_id, allow_ai=False,
            )
            assert await lookup.search("石桥", scope="institution", audience="director") == []
            assert not await allowed(live=True)
            assert await allowed(live=False)
    finally:
        await engine.dispose()
        await _drop_database(dbname)


async def test_default_director_search_embeds_only_explicitly_permitted_passages(monkeypatch):
    dbname = f"library_mixed_vector_{uuid4().hex[:12]}"
    await _create_database(dbname)
    engine = create_async_engine(_async_url(dbname))
    try:
        _alembic(dbname)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        query = "水利记忆检索"
        institution_text = "碑刻记录旧堤防。"
        project_text = "义渡闸门详录。"
        legacy_text = "旧册仅许可馆内阅读。"
        async with factory.begin() as session:
            await session.execute(text("CREATE EXTENSION vector WITH SCHEMA public"))
            owner = User(
                email=f"mixed-library-{uuid4()}@example.test",
                display_name="馆员", password_hash="x",
            )
            session.add(owner)
            await session.flush()
            workspace = Workspace(name="地方馆藏", owner_user_id=owner.id)
            session.add(workspace)
            await session.flush()
            project = Project(
                workspace_id=workspace.id, name="制作项目", aspect_ratio="16:9",
                budget_limit=0, allow_external_cloud=True,
            )
            destination = ProviderDestinationRevision(
                workspace_id=workspace.id, binding_ref="test-embedding", revision=1,
                upstream_origin="https://approved.invalid", processing_location="external",
                purposes=["research_text"], declaration_hash="a" * 64,
                configuration_hash="b" * 64, route_manifest={}, created_by=owner.id,
            )
            session.add_all([project, destination])
            await session.flush()
            await ProjectDataPolicy(session, actor=owner, project=project).put(
                expected_revision=0, mode="allowlisted",
                allowed_destination_revision_ids=[str(destination.id)],
                allowed_purposes=["research_text"],
            )
            library = LibraryService(session, actor=owner, workspace_id=workspace.id)
            institution = await library.save_knowledge(
                title="馆藏碑刻", text=institution_text, request_key="allowed-institution",
            )
            await library.save_knowledge(
                title="内部档案", text="内部专存原文。", request_key="internal",
                permission="internal_only",
            )
            await KnowledgeService(session, actor=owner).create_entry(
                workspace_id=workspace.id, kind="summary", title="旧馆藏",
                body={"text": legacy_text}, allowed_uses=["research"], public_source_notes=None,
                source_links=[], operation="publish", request_key="legacy",
            )
            await ResearchService(session, actor=owner, project_id=project.id).create_result(
                kind="summary", body={"text": "无来源声明的旧研究。"}, verification="unverified",
                citations=[], request_key="legacy-research",
            )
            files = ProjectFileService(
                session, store=InMemoryObjectStore(), actor=owner, project_id=project.id,
            )
            approved = await files.upload(
                filename="项目资料.txt", data=project_text.encode(), mime_type="text/plain",
                request_key="approved-file",
            )
            withdrawn = await files.upload(
                filename="撤权资料.txt", data="后来撤权的原文。".encode(), mime_type="text/plain",
                request_key="withdrawn-file",
            )
            await files.extract(approved.id)
            await files.extract(withdrawn.id)
            await SourcePermissions(session, owner).put(
                "project_file", withdrawn.file_id, allow_ai=False,
            )
            actor_id, workspace_id, project_id = owner.id, workspace.id, project.id
            destination_id = destination.id

        revision = str(uuid4())
        sent: list[list[str]] = []

        async def simulate(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "proxy.invalid"
            if request.method == "GET":
                return httpx.Response(200, json={
                    "model": "embedding", "revision": revision, "location": "external",
                    "origin": "https://approved.invalid", "fingerprint": "a" * 64,
                })
            assert request.headers["X-DramaForge-Embedding-Fingerprint"] == "a" * 64
            inputs = json.loads(request.content)["input"]
            sent.append(inputs)
            return httpx.Response(200, json={"data": [
                {"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(inputs)
            ]})

        settings = Settings(
            litellm_gateway_url="http://proxy.invalid", litellm_api_key="synthetic",
            litellm_embedding_model="embedding", litellm_embedding_revision=revision,
            litellm_embedding_dimensions=2, litellm_embedding_location="external",
        )

        def embedding(_settings):
            return GatewayEmbedding(settings, destination_revision_id=destination_id,
                                    transport=httpx.MockTransport(simulate))

        monkeypatch.setattr("app.director.library_tools.configured_embedding", embedding)
        request = KnowledgeSearchInput(query=query)
        async with factory() as reader:
            lexical = SourceRetrieval(
                reader, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
            )
            assert await lexical.search(query, audience="director") == []
            result, refs = await read_library(
                reader, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
                request=request, query_sources=AgentSourceBasis(),
            )
            assert {ref.doc_id for ref in refs} == {institution.source_id, approved.file_id}
            assert {item.text for item in result.items} == {institution_text, project_text}
            assert len(sent) == 1 and set(sent[0]) == {query, institution_text, project_text}

            [legacy] = await lexical.search("仅许可馆内阅读", audience="director")
            blocked, refs = await read_library(
                reader, actor_id=actor_id, workspace_id=workspace_id, project_id=project_id,
                request=request,
                query_sources=AgentSourceBasis(library_refs=(LibraryReference.passage(legacy),)),
            )
            assert blocked.items == [] and refs == [] and len(sent) == 1

            global_page = SourceRetrieval(
                reader, actor_id=actor_id, workspace_id=workspace_id, embedding=embedding(settings),
            )
            assert await global_page.search(query) == [] and len(sent) == 1
    finally:
        await engine.dispose()
        await _drop_database(dbname)
