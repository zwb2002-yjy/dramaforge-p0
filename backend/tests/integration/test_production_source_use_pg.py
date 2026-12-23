"""Freeze and persist real per-input source facts without a Provider request."""

import json
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, ProjectCreativeProfile, User, Workspace
from app.assets.from_artifact_service import read_verified_production_sources
from app.assets.models import Asset, ProjectFileRevision, Shot
from app.assets.private_edit_media import private_source_revisions
from app.assets.project_files import ProjectFileService
from app.assets.render_lineage import production_origins_available, reference_source_available
from app.assets.source_permissions import SourcePermissions
from app.assets.source_use import SourceUseService, vision_source_revisions
from app.assets.source_use_models import ArtifactSourceUse
from app.config import get_settings
from app.delivery.models import Export
from app.director import story_media_sources
from app.director.agent_proposals import DeliveryPlanProposalInput
from app.director.agent_sources import freeze_media_context_sources, read_source_basis
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key, film_media_key
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.turn_models import DirectorTurn
from app.execution import media_io
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.execution.production_source_use import (
    freeze_media_production_sources,
    persist_production_artifact,
)
from app.production import timeline_renderer
from app.production.service import GraphService
from app.providers import agnes, connection_service
from app.providers.availability_models import ProviderModelAvailability
from app.providers.catalog_models import ModelCatalogEntry
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.execution_identity import ExecutionIdentityReference, ExecutionIdentitySnapshot
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import (
    ProviderConnection,
    ProviderConnectionRevision,
    ProviderModelBinding,
)
from app.providers.workspace_credentials import configured_byok_keyring
from app.shared.errors import AppError, ValidationAppError
from app.shared.production_source_evidence import (
    MEDIA_CONTEXT_SOURCE_EVIDENCE,
    PRODUCTION_SOURCE_GRANTS,
    STORY_MEDIA_SOURCES,
    MediaContextSourceEvidence,
    media_completion_grants,
    media_context_completion_evidence,
)
from app.storage import minio_store
from app.storage.minio_store import StoredObject
from app.workers import complete_film, director, jobs
from arq import Retry
from pg_support import _async_url
from pg_support import pytestmark as pytestmark
from PIL import Image
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from tests.fixtures.asset_adoption import AdoptionWorld
from tests.fixtures.asset_adoption import world as world
from tests.fixtures.director_http_pg import (
    HttpDatabase,
    _accept,
    _agent_scope,
    _open_thread,
    _public_vision_fixture,
    _settle,
    _turn_failure,
)
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import formal_checkpoint as formal_checkpoint
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.research_formal_story import (
    _chat_text,
    _chat_tool,
    _seed_film,
    _seed_research,
    _set_file_use,
)
from tests.fixtures.research_formal_story import formal_story_world as formal_story_world
from tests.unit import model_infra_fixture
from tests.unit.model_infra_fixture import seed_model_infra


def _hash(value: str) -> str:
    return sha256(value.encode()).hexdigest()


async def _context_media_binding(agent, monkeypatch):
    """Provision the existing synthetic catalog through real discovery and destination services."""
    engine = create_async_engine(_async_url(agent.database.name))
    fixture = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with fixture() as db:
            workspace = agent.workspace_id
            owner = await db.get(User, agent.actor_id)
            assert owner is not None
            seed = Project(
                workspace_id=workspace, name="Catalog fixture", aspect_ratio="16:9", budget_limit=0
            )
            db.add(seed)
            await db.flush()
            encrypted = configured_byok_keyring().encrypt("synthetic-context-media-fixture")
            credential = model_infra_fixture.EncryptedProviderCredential
            with monkeypatch.context() as patch:

                def encrypted_fixture(**values):
                    return credential(
                        **{
                            **values,
                            "ciphertext": encrypted.ciphertext,
                            "key_version": encrypted.key_version,
                        }
                    )

                patch.setattr(model_infra_fixture, "EncryptedProviderCredential", encrypted_fixture)
                await seed_model_infra(db, project=seed, user=owner)
            binding = (await db.scalars(
                select(ProviderModelBinding).where(
                    ProviderModelBinding.workspace_id == workspace,
                    ProviderModelBinding.media_type == "image",
                )
            )).one()
            assert binding is not None
            profile = (await db.scalars(
                select(ProductionModelProfile).where(
                    ProductionModelProfile.project_id == agent.project_id,
                )
            )).one()
            profile.image_model_binding_id = binding.id
            binding_id, connection_id = binding.id, binding.connection_id
            await db.commit()
    finally:
        await engine.dispose()

    async def model_list(request):
        assert request.method == "GET" and request.url.host == "api.agnes-ai.cn"
        assert request.url.path.endswith("/models")
        return httpx.Response(
            200, json={"data": [{"id": "unit-agnes-image"}, {"id": "unit-agnes-video"}]}
        )

    client = httpx.AsyncClient
    with monkeypatch.context() as patch:

        def transport(*args, **kwargs):
            return client(*args, **{**kwargs, "transport": httpx.MockTransport(model_list)})

        patch.setattr(connection_service.httpx, "AsyncClient", transport)
        async with agent.factory() as db:
            owner, _ = await _agent_scope(agent, db)
            result = await connection_service.ProviderConnectionService(db).probe(
                workspace_id=agent.workspace_id,
                connection_id=connection_id,
                actor=owner,
                capability="auth_models",
            )
            assert result.status == "passed"
            visible = (await db.scalars(
                select(ProviderModelAvailability).where(
                    ProviderModelAvailability.connection_id == connection_id,
                    ProviderModelAvailability.remote_model_id == "unit-agnes-image",
                )
            )).one()
            assert (
                visible.effective_status == "visible" and visible.positive_evidence_id is not None
            )
            await db.commit()

    async with agent.factory() as db:
        actor, _ = await _agent_scope(agent, db)
        workspace_row = await db.get(Workspace, agent.workspace_id)
        binding_row = await db.get(ProviderModelBinding, binding_id)
        connection = await db.get(ProviderConnection, connection_id)
        assert workspace_row is not None and binding_row is not None and connection is not None
        admitted = await DestinationService(db, actor=actor, workspace=workspace_row).declare(
            binding_ref=str(binding_id),
            expected_revision=0,
            expected_configuration_hash=destination_configuration_hash(binding_row, connection),
            processing_location="external",
            purposes=["image_generation"],
            additional_result_origins=["https://8.8.8.8"],
        )
        # The lightweight HTTP fixture starts with a bare Project. Preserve the
        # normal creation defaults so the genuine authorization gate can run.
        if await db.scalar(select(ProjectCreativeProfile.id).where(
            ProjectCreativeProfile.project_id == agent.project_id,
        )) is None:
            db.add(
                ProjectCreativeProfile(
                    project_id=agent.project_id,
                    version=1,
                    selected_style_ids=[],
                    asset_slot_requirements={"required": [], "optional": []},
                    strategy_snapshot={},
                )
            )
        await db.commit()
        return binding_id, admitted.id


@pytest.mark.parametrize("revoked_before_dispatch", [False, True], ids=["current", "revoked"])
async def test_manual_workbench_persists_story_sources_for_later_reuse(
    formal_story_world, monkeypatch, revoked_before_dispatch,
):
    world = formal_story_world
    agent = world.agent
    binding_id, _ = await _context_media_binding(agent, monkeypatch)
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        shot = await db.get(Shot, UUID(world.shots[0]))
        assert shot is not None
        body = {
            "stage": "image_keyframe", "mode_id": "text_to_image",
            "prompt": shot.image_prompt or shot.visual_description,
            "requested_binding_id": str(binding_id), "expected_shot_version": shot.version,
        }

    path = f"/api/v1/projects/{agent.project_id}/shots/{world.shots[0]}"
    preview = await agent.client.post(f"{path}/execution-plan", headers=agent.headers, json=body)
    assert preview.status_code == 200, preview.text
    prepared = preview.json()
    assert prepared["plan"]["semantic_intent"][STORY_MEDIA_SOURCES]
    compiler = prepared["compiler_contract_preview"]
    assert compiler["readiness"] == "contract_validated" and compiler["wire_fingerprint"]
    created = await agent.client.post(f"{path}/executions", headers=agent.headers, json={
        **body, "plan_fingerprint": prepared["plan_fingerprint"],
        "compiler_wire_fingerprint": compiler["wire_fingerprint"],
    })
    assert created.status_code == 200, created.text
    run_id = UUID(created.json()["node_run_id"])
    graph_version_id = UUID(created.json()["graph_version_id"])

    payload = BytesIO()
    Image.new("RGB", (192, 108), "#406020").save(payload, format="PNG")
    result_url = "https://8.8.8.8/workbench-fixture/result.png"
    posts = []

    async def create_image(request):
        assert request.method == "POST" and request.url.path == agnes.AGNES_IMAGE_PATH
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"url": result_url}]})

    async def download_image(request):
        assert request.method == "GET" and str(request.url) == result_url
        return httpx.Response(
            200, headers={"Content-Type": "image/png"}, content=payload.getvalue(),
        )

    original_runtime = agnes.AgnesRuntime.__init__
    original_download = media_io._download_provider_media

    def inject_runtime(self, **kwargs):
        original_runtime(self, **{**kwargs, "transport": httpx.MockTransport(create_image)})

    async def inject_download(**kwargs):
        return await original_download(
            **{**kwargs, "transport": httpx.MockTransport(download_image)}
        )

    monkeypatch.setattr(agnes.AgnesRuntime, "__init__", inject_runtime)
    monkeypatch.setattr(media_io, "_download_provider_media", inject_download)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    authority = story_media_sources.recheck_workbench_story_media_sources
    checked = []

    async def observed(db, *, project, actor_id, shot_id, semantic):
        transaction = db.get_transaction()
        assert transaction is not None
        checked.append((project.id, actor_id, shot_id, semantic[STORY_MEDIA_SOURCES]))
        try:
            return await authority(
                db, project=project, actor_id=actor_id, shot_id=shot_id, semantic=semantic,
            )
        finally:
            assert db.get_transaction() is transaction

    monkeypatch.setattr(story_media_sources, "recheck_workbench_story_media_sources", observed)

    async def withdraw():
        async with agent.factory() as db:
            actor, _ = await _agent_scope(agent, db)
            source = await db.get(ProjectFileRevision, world.source_file)
            assert source is not None
            await SourcePermissions(db, actor).put("project_file", source.file_id, allow_ai=False)
            await db.commit()

    async with agent.factory() as db:
        await _agent_scope(agent, db)
        prompt = await db.scalar(select(NodeRun.id).where(
            NodeRun.graph_version_id == graph_version_id,
            NodeRun.input_snapshot["node_key"].as_string() == "prompt",
            NodeRun.status == "queued",
        ))
    if prompt is not None:
        await jobs.execute_node_run({}, str(prompt))
    if revoked_before_dispatch:
        await withdraw()
    result = await jobs.execute_node_run({}, str(run_id))
    assert checked == [(
        agent.project_id, agent.actor_id, UUID(world.shots[0]),
        prepared["plan"]["semantic_intent"][STORY_MEDIA_SOURCES],
    )]
    if revoked_before_dispatch:
        assert result["status"] == "failed" and not posts, result
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            run = await db.get(NodeRun, run_id)
            assert run is not None and run.error_code == "SOURCE_USE_BLOCKED"
            assert run.result_artifact_id is None
            assert not await db.scalar(
                select(ProviderOperation.id).where(ProviderOperation.node_run_id == run_id)
            )
        return
    assert result["status"] == "completed" and len(posts) == 1, result
    assert "FORMAL-PG-ORIGINAL-RESEARCH" not in str(posts[0])

    origins = text("SELECT app.production_origins_current(:artifact, ARRAY['export'])")
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        run = await db.get(NodeRun, run_id)
        assert run is not None and run.result_artifact_id is not None
        artifact_id = run.result_artifact_id
        operation = await db.scalar(select(ProviderOperation).where(
            ProviderOperation.node_run_id == run_id,
        ))
        assert operation is not None and operation.status == "succeeded"
        evidence = media_context_completion_evidence(
            run.input_snapshot, operation.request_summary, node_run_id=run_id,
        )
        assert evidence is not None and evidence.sources
        assert evidence.workbench_plan_fingerprint == prepared["plan_fingerprint"]
        assert run.input_snapshot[MEDIA_CONTEXT_SOURCE_EVIDENCE] == (
            operation.request_summary[MEDIA_CONTEXT_SOURCE_EVIDENCE]
        )
        assert await db.scalar(origins, {"artifact": artifact_id}) is True
        assert await reference_source_available(db, agent.project_id, artifact_id, public=False)

    await withdraw()

    async with agent.factory() as db:
        await _agent_scope(agent, db)
        assert await db.scalar(origins, {"artifact": artifact_id}) is False
        assert not await production_origins_available(
            db, agent.project_id, artifact_id, purpose="export",
        )
        assert not await reference_source_available(db, agent.project_id, artifact_id, public=False)
        assert await db.scalar(text(
            "SELECT app.production_origins_current(:artifact, NULL)"
        ), {"artifact": artifact_id}) is True
    assert len(posts) == 1


@dataclass
class ContextOrigin:
    attachment: dict
    scope: UUID
    source_id: UUID | None
    revisions: dict[UUID, UUID]
    kind: str | None
    withdraw: Callable[[], Awaitable[None]]
    tool_read: tuple[str, dict] | None = None
    relabel: Callable[[], Awaitable[UUID]] | None = None

    @property
    def private_ids(self):
        if self.kind is None or self.kind == "library":
            return []
        return [
            str(item)
            for item in (self.scope, self.source_id, *self.revisions, *self.revisions.values())
            if item is not None
        ]


async def _context_origin(agent, store, outcome, tmp_path):
    uses = ["research", "external_processing", "creation", "export"]
    if outcome == "library_relabel":
        result = await agent.client.post(
            "/api/v1/library/originals", headers=agent.headers,
            params={"filename": "民俗档案.txt", "request_key": "original-library-source"},
            content="民俗古桥的牌楼位于东侧。".encode(),
        )
        assert result.status_code == 201, result.text
        source = result.json()
        source_id = UUID(source["source_id"])

        async def relabel_original():
            result = await agent.client.post(
                f"/api/v1/knowledge/entries/{source_id}/revisions", headers=agent.headers,
                json={
                    "expected_version": source["version"], "request_key": "relabel-original",
                    "title": "民俗古桥的档案新名", "tags": ["牌楼"],
                    "body": {"text": "机构资料原件"},
                },
            )
            assert result.status_code == 201, result.text
            return UUID(result.json()["revision_id"])

        async def withdraw_original():
            async with agent.factory() as db:
                actor, _ = await _agent_scope(agent, db)
                await SourcePermissions(db, actor).put("knowledge", source_id, allow_ai=False)
                await db.commit()

        return ContextOrigin(
            {}, agent.project_id, None, {}, "library", withdraw_original,
            ("knowledge_search", {"query": "民俗古桥", "scope": "institution", "top_k": 1}),
            relabel_original,
        )
    if outcome in {"library", "library_withdrawn", "asset_metadata"}:
        async with agent.factory() as db:
            actor, project = await _agent_scope(agent, db)
            if outcome == "asset_metadata":
                asset = Asset(
                    project_id=project.id, name="牌楼陈列", kind="prop", status="active",
                    description="已核对的牌楼陈列位置。",
                )
                db.add(asset)
                await db.flush()
                source_id = asset.id
                tool_read = ("asset_get", {"asset_id": str(source_id)})
            else:
                files = ProjectFileService(db, actor=actor, project_id=project.id, store=store)
                original = await files.upload(
                    filename="民俗古桥档案.txt", data="民俗古桥的牌楼位于东侧。".encode(),
                    mime_type="text/plain", request_key="default-library-source",
                )
                await files.extract(original.id)
                source_id = original.file_id
                tool_read = ("knowledge_search", {
                    "query": "民俗古桥", "scope": "project", "top_k": 1,
                })
            await db.commit()

        async def withdraw_library():
            async with agent.factory() as db:
                actor, _ = await _agent_scope(agent, db)
                if outcome == "asset_metadata":
                    item = await db.get(Asset, source_id)
                    item.allow_ai = False
                else:
                    await SourcePermissions(db, actor).put(
                        "project_file", source_id, allow_ai=False,
                    )
                await db.commit()

        return ContextOrigin({}, agent.project_id, None, {}, "library", withdraw_library, tool_read)
    if outcome in {"public", "public_withdrawn"}:
        image = BytesIO()
        Image.new("RGB", (192, 108), "#b06010").save(image, format="PNG")
        url, headers, version, part, _, _ = await _public_vision_fixture(
            agent,
            store,
            image.getvalue(),
            "public_inherited",
            tmp_path,
        )
        scope, identifier = (UUID(value) for value in url.split("/")[-3::2])
        assert version == 0
        with Session(agent.database.engine) as db:
            inherited = db.scalars(select(ArtifactSourceUse).where(
                ArtifactSourceUse.artifact_id == identifier,
                ArtifactSourceUse.source_project_id == scope,
            )).one()
            revisions = {inherited.source_subject_id: inherited.source_revision_id}

        async def withdraw_public():
            before = await agent.client.get(url + "/source-use", headers=headers)
            assert before.status_code == 200, before.text
            assert before.json()["version"] == 0 and before.json()["current_revision_id"] is None
            response = await agent.client.put(
                url + "/source-use",
                headers=headers,
                json={
                    "expected_version": 0,
                    "state": "declared",
                    "allowed_uses": ["library_reference"],
                    "statement": "公开成员继续可查看，禁止派生",
                    "request_key": "context-withdraw",
                },
            )
            assert response.status_code == 200, response.text
            receipt = response.json()
            current = await agent.client.get(url + "/source-use", headers=headers)
            assert current.status_code == 200, current.text
            declared = current.json()
            assert declared["current_revision_id"] == receipt["revision_id"]
            assert declared["subject_id"] == receipt["subject_id"]
            assert declared["version"] == receipt["result_version"] > 0
            assert declared["state"] == receipt["state"] == "declared"
            assert declared["allowed_uses"] == ["library_reference"]

        return ContextOrigin(
            {"media_parts": [part]},
            scope,
            identifier,
            revisions,
            "public_asset",
            withdraw_public,
        )

    if outcome in {"knowledge", "knowledge_only"}:
        scope, identifier, revisions, links = agent.other_workspace_id, None, {}, []
        if outcome == "knowledge":
            with Session(agent.database.engine) as db:
                project = Project(
                    workspace_id=scope, name="私有原件现场", aspect_ratio="16:9", budget_limit=0
                )
                db.add(project)
                db.flush()
                scope = project.id
                db.commit()
            source = replace(agent, workspace_id=agent.other_workspace_id, project_id=scope)
            file, research, _ = await _seed_research(source, store)
            grant = await _set_file_use(source, file.id, allowed_uses=uses)
            identifier = file.id
            revisions = {grant.subject_id: grant.id}
            links = [{"project_id": str(scope), "research_revision_id": str(research.revision_id)}]
        entries = "/api/v1/knowledge/entries"
        response = await agent.client.post(
            entries,
            headers=agent.headers,
            json={
                "workspace_id": str(agent.workspace_id),
                "request_key": "context-knowledge",
                "kind": "summary",
                "operation": "publish",
                "title": "已核石桥知识",
                "body": {"text": "公开的桥梁史料摘要"},
                "allowed_uses": uses,
                "source_links": links,
            },
        )
        assert response.status_code == 201, response.text
        publication = response.json()
        pins = {}
        for use in ("external_processing", "creation", "export"):
            current = await agent.client.post(
                f"/api/v1/projects/{agent.project_id}/knowledge-references",
                headers=agent.headers,
                json={
                    "knowledge_entry_id": publication["entry_id"],
                    "knowledge_revision_id": publication["revision_id"],
                    "allowed_use": use,
                },
            )
            assert current.status_code == 201, current.text
            pins[use] = current.json()["id"]

        async def withdraw_knowledge():
            response = await agent.client.post(
                f"{entries}/{publication['entry_id']}/withdraw",
                headers=agent.headers,
                json={
                    "expected_version": publication["result_entry_version"],
                    "request_key": "context-withdraw",
                },
            )
            assert response.status_code == 201, response.text

        return ContextOrigin(
            {
                "knowledge_ref": {
                    "reference_id": pins["external_processing"],
                    "revision_id": publication["revision_id"],
                    "content_hash": publication["content_hash"],
                }
            },
            scope,
            identifier,
            revisions,
            "published_knowledge",
            withdraw_knowledge,
        )

    file, _, ref = await _seed_research(agent, store)
    original = await _set_file_use(agent, file.id, allowed_uses=uses)

    async def withdraw_research():
        await _set_file_use(agent, file.id, state="revoked")

    return ContextOrigin(
        {"research_ref": ref},
        agent.project_id,
        file.id,
        {original.subject_id: original.id},
        None,
        withdraw_research,
    )


async def _film_failure(agent, planned):
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        facts = await db.execute(
            select(
                DirectorBusinessFlowInstance.flow_key,
                DirectorBusinessFlowInstance.status.label("instance_status"),
                DirectorBusinessFlowInstance.wait_reason.label("instance_wait"),
                DirectorBusinessFlowStep.step_key,
                DirectorBusinessFlowStep.status.label("step_status"),
                DirectorBusinessFlowStep.wait_reason.label("step_wait"),
                DirectorBusinessFlowStepAttempt.status.label("attempt_status"),
                DirectorBusinessFlowStepAttempt.error_code,
                DirectorBusinessFlowStepAttempt.receipt_ref["code"]
                .as_string()
                .label("receipt_code"),
            )
            .select_from(DirectorBusinessFlowInstance)
            .join(
                DirectorBusinessFlowStep,
                DirectorBusinessFlowStep.instance_id == DirectorBusinessFlowInstance.id,
            )
            .outerjoin(
                DirectorBusinessFlowStepAttempt,
                DirectorBusinessFlowStepAttempt.step_id == DirectorBusinessFlowStep.id,
            )
            .where(DirectorBusinessFlowInstance.plan_id == UUID(planned["plan_id"]))
            .order_by(
                DirectorBusinessFlowInstance.flow_key,
                DirectorBusinessFlowStep.step_key,
                DirectorBusinessFlowStepAttempt.attempt_no,
            )
        )
        flows = [dict(row) for row in facts.mappings()]
    diagnostic = {"flow": flows, "agent": json.loads(await _turn_failure(agent, planned))}
    return json.dumps(diagnostic, ensure_ascii=False, default=str, indent=2)


async def _finish_context_film(agent, monkeypatch, flows, context, store, tmp_path, planned):
    settings = timeline_renderer.get_settings().model_copy(update={"app_env": "development"})
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: settings)
    selected_flows = [
        str(flows[film_media_key(1, "bridge-frame")]),
        str(flows[film_episode_key(1)]),
    ]
    for _ in range(20):
        for flow in selected_flows:
            await director.execute_business_flow({}, flow)
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            export = (await db.scalars(
                select(Export).where(
                    Export.project_id == agent.project_id,
                    Export.status == "completed",
                )
            )).one_or_none()
            latest = list(
                await db.scalars(
                    select(NodeRun.id)
                    .where(
                        NodeRun.project_id == agent.project_id,
                        NodeRun.status == "queued",
                        (
                            NodeRun.next_attempt_at.is_(None)
                            | (NodeRun.next_attempt_at <= datetime.now(UTC))
                        ),
                    )
                    .order_by(NodeRun.created_at, NodeRun.id)
                )
            )
            if export is not None:
                break
        for node in latest:
            try:
                result = await jobs.execute_node_run({}, str(node))
            except Retry:
                continue
            assert result["status"] != "failed", result
    else:
        pytest.fail(f"Missing cross-project film Export. {await _film_failure(agent, planned)}")

    snapshot_key = "render_context_source_evidence"
    assert export.render_node_run_id and export.result_artifact_id
    subtitle_id = UUID(export.manifest["subtitle_artifact_id"])
    artifacts = [export.result_artifact_id, subtitle_id]
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        render = await db.get(NodeRun, export.render_node_run_id)
        operation = (await db.scalars(
            select(ProviderOperation).where(
                ProviderOperation.node_run_id == export.render_node_run_id,
            )
        )).one()
        assert render is not None and render.status == "completed"
        assert operation.status == "succeeded" and operation.actual_provider == "local_ffmpeg"
        assert render.input_snapshot[snapshot_key] == operation.request_summary[snapshot_key]
        assert render.input_snapshot[snapshot_key] == export.manifest[snapshot_key]
        for artifact_id, mime in zip(artifacts, ("video/mp4", "application/x-subrip"), strict=True):
            artifact = await db.get(Artifact, artifact_id)
            assert artifact is not None and artifact.produced_by_run_id == render.id
            assert artifact.mime_type == mime
            content = await store.get_bytes(object_key=artifact.object_key)
            assert (sha256(content).hexdigest(), len(content)) == (
                artifact.content_hash,
                artifact.byte_size,
            )
            edges = list(
                await db.scalars(
                    select(ArtifactSourceUse).where(
                        ArtifactSourceUse.artifact_id == artifact_id,
                        ArtifactSourceUse.input_role == "context:0",
                    )
                )
            )
            assert {
                edge.source_subject_id: edge.source_revision_id for edge in edges
            } == context.revisions
            assert len(edges) == len(context.revisions)
            assert all(edge.source_access_kind == context.kind for edge in edges)
            if mime == "video/mp4":
                path = tmp_path / "context-film.mp4"
                path.write_bytes(content)
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-threads", "1", "-i", str(path), "-f", "null", "-"],
                    check=True,
                    timeout=45,
                    capture_output=True,
                )
            else:
                assert content.decode("utf-8").splitlines() == [
                    "1",
                    "00:00:00,000 --> 00:00:02,000",
                    "桥亭试片。",
                ]
    final = await agent.client.get(
        f"/api/v1/projects/{agent.project_id}/final-film/runs/{render.id}"
    )
    assert final.status_code == 200, final.text
    result = final.json()["result"]
    assert result["export_id"] == str(export.id) and result["artifact_id"] == str(artifacts[0])
    assert result["subtitle_artifact_id"] == str(artifacts[1])
    assert all(identifier not in final.text for identifier in context.private_ids)
    return artifacts


@pytest.mark.parametrize("http_agent", ["chat_tools_vision_v1"], indirect=True)
@pytest.mark.parametrize(
    "outcome",
    [
        "completed",
        "withdrawn",
        "unknown",
        "knowledge",
        "public",
        "public_withdrawn",
        "knowledge_only",
        "library",
        "library_relabel",
        "library_withdrawn",
        "asset_metadata",
    ],
)
async def test_prompt_media_uses_real_current_rights_and_original_operation(
    http_agent,
    agent_destinations,
    monkeypatch,
    outcome,
    tmp_path,
):
    agent = http_agent
    binding_id, destination_id = await _context_media_binding(agent, monkeypatch)
    store = minio_store.reset_object_store_for_tests()
    context = await _context_origin(agent, store, outcome, tmp_path)
    film = await _seed_film(agent, store, image_binding=binding_id)
    proposal = {"complete_film": film, "max_provider_calls": 1}
    DeliveryPlanProposalInput.model_validate(proposal)
    prompt = film["episodes"][0]["generations"][0]["execution"]["prompt"]
    thread = await _open_thread(agent, project_scope=True)

    async def discuss(request):
        assert all(identifier not in request.content.decode() for identifier in context.private_ids)
        if context.tool_read is not None:
            messages = json.loads(request.content)["messages"]
            if messages[-1]["role"] != "tool":
                name, arguments = context.tool_read
                return _chat_tool(request, name, arguments)
            assert "牌楼" in messages[-1]["content"]
        return _chat_text(request, "研究派生的一束石桥灯影")

    agent.chat.handle = discuss
    origin = await _accept(
        agent,
        thread,
        {
            "content": "按研究制作短片",
            "request_key": "media-context-origin",
            **context.attachment,
        },
    )
    settled_origin = (await _settle(agent, thread, origin))["turn"]
    assert settled_origin["status"] == "completed", await _turn_failure(agent, settled_origin)
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        turn = await db.get(DirectorTurn, UUID(origin["turn_id"]))
        assert turn is not None
        sources = await freeze_media_context_sources(
            db,
            basis=read_source_basis(turn.response_summary["source_basis"]),
            project=project,
            actor_id=actor.id,
            thread_id=UUID(thread),
        )
        [source] = sources
        real_source = (
            source.artifact_id if context.kind == "public_asset" else source.file_revision_id
        )
        assert real_source == context.source_id and source.source_revisions == context.revisions
        assert (source.access.kind if source.access else None) == context.kind
        shot = await db.get(Shot, agent.shot_id)
        assert shot is not None
        shot_version = shot.version

    # The project fixture has a real saved storyboard. The user saves the
    # derived prompt before the new plan binds that actual shot and version.
    design = await agent.client.patch(
        f"/api/v1/projects/{agent.project_id}/shots/{agent.shot_id}/design",
        headers=agent.headers,
        json={"expected_version": shot_version, "image_prompt": prompt},
    )
    assert design.status_code == 200, design.text
    assert design.json()["image_prompt"] == prompt and design.json()["version"] > shot_version

    async def plan_json(request):
        payload = json.loads(request.content)
        assert "研究派生的一束石桥灯影" in str(payload["messages"]), "Derived reply was absent"
        assert all(
            identifier not in request.content.decode() for identifier in context.private_ids
        ), "Outbound text included private source identity"
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            proposal,
        )

    agent.chat.handle = plan_json
    draft = await _accept(
        agent,
        thread,
        {
            "content": "拟定一镜静态成片",
            "request_key": "media-context-draft",
            "intent": "create_goal",
        },
    )
    planned = (await _settle(agent, thread, draft))["turn"]
    assert planned["status"] == "completed" and planned["plan_id"], await _turn_failure(
        agent, planned
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        plan = await db.get(DirectorMasterRunPlan, UUID(planned["plan_id"]))
        assert plan is not None
        facts = plan.plan_data["generation_facts"][film_media_key(1, "bridge-frame")]
        assert facts["context_sources"] == [source.model_dump(mode="json")]
        assert facts["egress"]["destination_revision_id"] == str(destination_id)
    project_path = f"/api/v1/projects/{agent.project_id}"
    plan_read = await agent.client.get(
        f"{project_path}/director/master-runs/{plan.master_run_id}/plans/{plan.id}",
    )
    assert plan_read.status_code == 200, plan_read.text
    public_plan = plan_read.json()
    assert public_plan["decision_status"] == "pending"
    assert public_plan["decision_ref"] == str(plan.decision_ref)
    assert public_plan["proposal_id"] in planned["proposal_ids"]
    assert all(identifier not in plan_read.text for identifier in context.private_ids)
    applied = await agent.client.post(
        f"{project_path}/director/proposals/{public_plan['proposal_id']}/apply",
        headers=agent.headers,
        json={"decisions": [{"item_id": str(plan.decision_ref), "decision": "accepted"}]},
    )
    assert applied.status_code == 200 and applied.json()["accepted"] == [str(plan.decision_ref)], (
        applied.text
    )

    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    execute = complete_film.execute_complete_film_step

    async def observe_execution(*args, **kwargs):
        try:
            return await execute(*args, **kwargs)
        except AppError as exc:
            agent.captured_failures.append(
                {
                    "step": kwargs.get("step_key"),
                    "type": type(exc).__name__,
                    "code": exc.details.get("code", exc.code),
                    "message": exc.message[:200],
                }
            )
            raise

    monkeypatch.setattr(complete_film, "execute_complete_film_step", observe_execution)
    # Keep storage reads and writes on the actual isolated MinIO endpoint.
    output_store = minio_store.MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", output_store)
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        flows = {
            flow.flow_key: flow.id
            for flow in await db.scalars(
                select(DirectorBusinessFlowInstance).where(
                    DirectorBusinessFlowInstance.plan_id == plan.id,
                )
            )
        }
    media_flow = str(flows[film_media_key(1, "bridge-frame")])
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    await director.execute_business_flow({}, media_flow)

    project_operations = (
        select(ProviderOperation)
        .join(NodeRun, NodeRun.id == ProviderOperation.node_run_id)
        .where(NodeRun.project_id == agent.project_id)
    )
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        nodes = list(
            await db.scalars(
                select(NodeRun)
                .where(NodeRun.project_id == agent.project_id)
                .order_by(
                    NodeRun.created_at,
                    NodeRun.id,
                )
            )
        )
        planned_nodes = [node for node in nodes if node.input_snapshot.get("planned_execution")]
        if len(planned_nodes) != 1:
            pytest.fail(f"Expected one queued media NodeRun. {await _film_failure(agent, planned)}")
        [generation] = planned_nodes
        assert generation.status == "queued"
        assert generation.input_snapshot["workbench_plan"]["planned_references"] == []
        assert not list(await db.scalars(project_operations))

    if outcome in {"withdrawn", "public_withdrawn", "library_withdrawn"}:
        await context.withdraw()

    payload = BytesIO()
    Image.new("RGB", (192, 108), "#204060").save(payload, format="PNG")
    image = payload.getvalue()
    result_url = "https://8.8.8.8/context-fixture/result.png"
    posts = []

    async def media_http(request):
        assert request.method == "POST" and request.url.host == "api.agnes-ai.cn"
        assert request.url.path == agnes.AGNES_IMAGE_PATH
        request_body = json.loads(request.content)
        assert request_body["prompt"] == prompt
        assert request_body["extra_body"] == {"response_format": "url"}
        assert all(identifier not in request.content.decode() for identifier in context.private_ids)
        posts.append(request.url.path)
        if outcome == "unknown":
            raise httpx.ReadTimeout("Synthetic response disappeared after Create", request=request)
        return httpx.Response(200, json={"data": [{"url": result_url}]})

    async def media_download(request):
        assert request.method == "GET" and str(request.url) == result_url
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=image)

    original_runtime, original_download = (
        agnes.AgnesRuntime.__init__,
        media_io._download_provider_media,
    )

    def inject_runtime(self, **kwargs):
        original_runtime(self, **{**kwargs, "transport": httpx.MockTransport(media_http)})

    async def inject_download(**kwargs):
        return await original_download(
            **{**kwargs, "transport": httpx.MockTransport(media_download)}
        )

    monkeypatch.setattr(agnes.AgnesRuntime, "__init__", inject_runtime)
    monkeypatch.setattr(media_io, "_download_provider_media", inject_download)

    for prerequisite in nodes:
        if prerequisite.id != generation.id and prerequisite.status == "queued":
            try:
                await jobs.execute_node_run({}, str(prerequisite.id))
            except Retry:
                continue
    result = await jobs.execute_node_run({}, str(generation.id))
    async with agent.factory() as db:
        await _agent_scope(agent, db)
        run = await db.get(NodeRun, generation.id)
        assert run is not None
        operations = list(
            await db.scalars(
                select(ProviderOperation).where(ProviderOperation.node_run_id == run.id)
            )
        )
        if outcome in {"withdrawn", "public_withdrawn", "library_withdrawn"}:
            assert result["status"] == "failed" and not operations and not posts, result
            assert run.error_code in {
                "SOURCE_USE_BLOCKED", "SOURCE_USE_AI_DISABLED", "CONTEXT_SOURCE_UNPROVEN",
            }
            assert run.result_artifact_id is None, result
            return
        assert len(operations) == 1, (result, run.error_code, len(posts))
        [operation] = operations
        assert len(posts) == 1 and operation.purpose == "primary"
        assert operation.request_summary["execution_identity"]["resolved_references"] == []
        assert (
            run.input_snapshot[MEDIA_CONTEXT_SOURCE_EVIDENCE]
            == operation.request_summary[MEDIA_CONTEXT_SOURCE_EVIDENCE]
        )
        evidence = MediaContextSourceEvidence.model_validate(
            run.input_snapshot[MEDIA_CONTEXT_SOURCE_EVIDENCE]
        )
        assert (evidence.node_run_id, evidence.plan_id, evidence.plan_hash) == (
            run.id,
            plan.id,
            plan.plan_hash,
        )
        assert evidence.sources == sources and evidence.egress["destination_revision_id"] == str(
            destination_id
        )
        if outcome == "unknown":
            assert operation.status == "unknown_submission" and run.result_artifact_id is None
            assert operation.provider_operation_id is None
            original_operation = operation.id
        else:
            assert result["status"] == "completed" and operation.status == "succeeded"
            artifact_id = UUID(result["artifact_id"])
            assert run.result_artifact_id == artifact_id
            artifact = await db.get(Artifact, artifact_id)
            assert artifact is not None and artifact.content_hash == sha256(image).hexdigest()
            assert await output_store.get_bytes(object_key=artifact.object_key) == image
            edges = list(
                await db.scalars(
                    select(ArtifactSourceUse).where(ArtifactSourceUse.artifact_id == artifact_id)
                )
            )
            assert {
                edge.source_subject_id: edge.source_revision_id for edge in edges
            } == context.revisions
            assert len(edges) == len(context.revisions)
            for edge in edges:
                assert edge.consumer_node_run_id == run.id and edge.input_role == "context:0"
                assert (edge.source_project_id, edge.source_access_kind) == (
                    context.scope,
                    context.kind or "private",
                )
            assert await read_verified_production_sources(db, agent.project_id, [artifact_id]) == {
                artifact_id: ()
            }
            assert await reference_source_available(db, agent.project_id, artifact_id, public=False)
            if context.kind is None:
                assert await vision_source_revisions(
                    db,
                    project_id=agent.project_id,
                    artifact_ids=[artifact_id],
                ) == [str(rev) for rev in context.revisions.values()]

    delivered = {
        "knowledge", "knowledge_only", "public", "library", "library_relabel", "asset_metadata",
    }
    if outcome in delivered:
        for path in (
            f"{project_path}/snapshot",
            f"{project_path}/director/turns/{origin['turn_id']}",
        ):
            response = await agent.client.get(path)
            assert response.status_code == 200, response.text
            assert all(identifier not in response.text for identifier in context.private_ids)
        if context.relabel is not None:
            latest_revision = await context.relabel()
            assert sources[0].access.revision_id != latest_revision
            async with agent.factory() as db:
                await _agent_scope(agent, db)
                original = await db.get(NodeRun, generation.id)
                assert original is not None
                frozen = MediaContextSourceEvidence.model_validate(
                    original.input_snapshot[MEDIA_CONTEXT_SOURCE_EVIDENCE],
                )
                assert frozen.sources == sources
        rendered = await _finish_context_film(
            agent, monkeypatch, flows, context, output_store, tmp_path, planned
        )
        assert len(posts) == 1
        if context.relabel is not None:
            async with agent.factory() as db:
                await _agent_scope(agent, db)
                for item in rendered:
                    assert await production_origins_available(
                        db, agent.project_id, item, purpose="export",
                    )
    if outcome in {"knowledge", "knowledge_only"}:
        apparent = source.model_dump(mode="json")
        apparent.update(
            file_revision_id=None,
            artifact_id=None,
            source_revisions={},
            content_hash=apparent["access"]["knowledge_content_hash"],
        )
        apparent["access"].update(source_kind="knowledge_only", source_projects={})
        with Session(agent.database.engine) as fixture_owner:
            accepted_empty = fixture_owner.scalar(
                text("""
                SELECT app.context_knowledge_only_matches(:consumer,CAST(:source AS jsonb),true,
                    ARRAY['creation','external_processing'])
            """),
                {"consumer": agent.project_id, "source": json.dumps(apparent)},
            )
            assert accepted_empty is (outcome == "knowledge_only")
    await context.withdraw()
    if outcome == "unknown":
        await director.execute_business_flow({}, media_flow)
        await jobs.execute_node_run({}, str(generation.id))
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            current_operations = list(await db.scalars(project_operations))
            assert [(op.id, op.status) for op in current_operations] == [
                (original_operation, "unknown_submission")
            ]
        assert len(posts) == 1
    else:
        async with agent.factory() as db:
            await _agent_scope(agent, db)
            assert not await reference_source_available(
                db,
                agent.project_id,
                artifact_id,
                public=False,
            )
            assert await production_origins_available(
                db,
                agent.project_id,
                artifact_id,
                purpose=None,
            )
            with pytest.raises(ValidationAppError) as withdrawn:
                await vision_source_revisions(
                    db, project_id=agent.project_id, artifact_ids=[artifact_id]
                )
            assert withdrawn.value.details["code"] == "SOURCE_USE_BLOCKED"
            historic = await db.get(Artifact, artifact_id)
            assert historic is not None and historic.produced_by_run_id == generation.id
            if outcome in delivered:
                delivered_artifacts = [await db.get(Artifact, item) for item in rendered]
                assert all(item is not None for item in delivered_artifacts)
                new_use = {
                    item.mime_type: await reference_source_available(
                        db, agent.project_id, item.id, public=False,
                    ) for item in delivered_artifacts
                }
                assert new_use == {"video/mp4": False, "application/x-subrip": False}, new_use
                if outcome == "public":
                    def premature_read(**kwargs):
                        pytest.fail("A new use tried to read object bytes before source admission")

                    with monkeypatch.context() as boundary:
                        boundary.setattr(output_store, "get_bytes", premature_read)
                        boundary.setattr(output_store, "iter_bytes", premature_read)
                        for item in delivered_artifacts:
                            with pytest.raises(ValidationAppError) as denied:
                                await private_source_revisions(
                                    db, agent.project_id, item.id, purpose="export",
                                )
                            assert denied.value.details["code"] == "SOURCE_USE_BLOCKED"
                    for item in delivered_artifacts:
                        original = await agent.client.get(
                            f"{project_path}/artifacts/{item.id}/content",
                        )
                        assert original.status_code == 200, original.text
                        assert sha256(original.content).hexdigest() == item.content_hash


@pytest.mark.parametrize("kind", ["image", "video"])
async def test_result_and_frozen_source_use_edges_are_one_transaction(
    world, http_database: HttpDatabase, kind
):
    w: AdoptionWorld = world
    project, owner = w.project, w.owner
    async with w.admin() as db:
        await seed_model_infra(db, project=project, user=owner)
        profile = await db.scalar(
            select(ProductionModelProfile).where(
                ProductionModelProfile.project_id == project.id,
            )
        )
        assert profile is not None
        binding_id = (
            profile.image_model_binding_id if kind == "image" else profile.video_model_binding_id
        )
        binding = await db.get(ProviderModelBinding, binding_id)
        assert binding is not None
        entry = await db.get(ModelCatalogEntry, binding.catalog_entry_id)
        revision = await db.scalar(
            select(ProviderConnectionRevision).where(
                ProviderConnectionRevision.connection_id == binding.connection_id,
            )
        )
        assert entry is not None and revision is not None
        source = Artifact(
            project_id=project.id,
            artifact_type="image",
            storage_state="available",
            mime_type="image/png",
            object_key=f"fixtures/{uuid4()}.png",
            content_hash=_hash("private source"),
            byte_size=512,
        )
        target = Asset(project_id=project.id, kind=kind, name="合成验收目标", status="draft")
        db.add_all([source, target])
        await db.flush()
        grant = await SourceUseService(db, project=project, actor=owner).declare(
            artifact_id=source.id,
            allowed_uses=["creation", "external_processing"],
            statement="隔离合成用途",
            request_key="original-source",
        )
        node_type = "keyframe" if kind == "image" else "video"
        graphs = GraphService(db)
        graph = await graphs.create_graph(
            project_id=project.id,
            scope_type="asset",
            scope_entity_id=target.id,
            template_key="asset-image-v1",
            created_by=owner.id,
            definition={"nodes": [{"key": node_type, "type": node_type}], "edges": []},
        )
        assert graph.current_version_id is not None
        materialized = await graphs.materialize_definition(version_id=graph.current_version_id)
        node = materialized.nodes[node_type]
        reference = ExecutionIdentityReference(
            role="first_frame" if kind == "video" else "reference_image",
            artifact_id=source.id,
            mime_type=source.mime_type,
            fingerprint=source.content_hash,
        )
        identity = ExecutionIdentitySnapshot(
            requested_model=binding.model_id,
            resolved_model=binding.model_id,
            resolution_source="project",
            provider_model_binding_id=binding.id,
            catalog_entry_id=entry.id,
            model_revision=entry.model_revision,
            manifest_hash=entry.contract_manifest_hash,
            invoke_model_value=binding.invoke_model_value,
            connection_id=binding.connection_id,
            connection_revision_id=revision.id,
            credential_revision_id=revision.credential_revision_id,
            capability=f"{kind}.generate",
            mode_id="i2v" if kind == "video" else "reference_image",
            request_fingerprint=_hash("frozen request"),
            resolved_references=[reference],
        ).model_dump(mode="json")
        pending = NodeRun(
            project_id=project.id,
            graph_node_id=node.id,
            graph_version_id=materialized.version.id,
            status="running",
            started_at=datetime.now(UTC),
            created_by=owner.id,
            input_snapshot={"execution_identity": identity},
            idempotency_key="issued-original",
            input_hash=_hash("accepted user decision"),
        )
        db.add(pending)
        await db.commit()

    engine = create_async_engine(_async_url(http_database.name))
    app = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with app() as db:
            await select_access_scope(
                db, user_id=owner.id, workspace_id=project.workspace_id, project_id=project.id
            )
            chosen = await freeze_media_production_sources(
                db,
                project_id=project.id,
                references=[reference],
                allow_undeclared=False,
            )
            assert chosen == [
                {
                    "artifact_id": str(source.id),
                    "content_hash": source.content_hash,
                    "role": reference.role,
                    "input_role": "reference:0",
                    "source_revisions": {str(grant.subject_id): str(grant.id)},
                }
            ]
            run = await db.get(NodeRun, pending.id)
            assert run is not None
            run.input_snapshot = {**run.input_snapshot, PRODUCTION_SOURCE_GRANTS: chosen}
            op = ProviderOperation(
                node_run_id=run.id,
                attempt_no=run.attempt_no,
                purpose="primary",
                status="submitted",
                operation_kind=f"{node_type}.generate",
                actual_provider=revision.provider_type,
                actual_model=binding.invoke_model_value,
                protocol_profile=revision.protocol_profile,
                request_fingerprint=identity["request_fingerprint"],
                connection_id=binding.connection_id,
                provider_connection_revision_id=revision.id,
                credential_revision_id=revision.credential_revision_id,
                model_binding_id=binding.id,
                catalog_entry_id=entry.id,
                capability_manifest_hash=entry.contract_manifest_hash,
                selection_plan={"execution_identity": identity},
                request_summary={"execution_identity": identity, PRODUCTION_SOURCE_GRANTS: chosen},
                execution_path_version="unified-v1",
                provider_operation_id=f"isolated-issued:{run.id}",
            )
            db.add(op)
            await db.commit()

        async with w.admin() as db:
            withdrawn = await SourceUseService(db, project=project, actor=owner).declare(
                artifact_id=source.id,
                state="revoked",
                expected_version=grant.result_version,
                allowed_uses=[],
                statement="撤回",
                request_key="withdraw-after-acceptance",
            )
            assert withdrawn.id != grant.id
            old = Artifact(
                project_id=project.id,
                artifact_type=kind,
                storage_state="available",
                mime_type="image/png" if kind == "image" else "video/mp4",
                object_key=f"fixtures/{uuid4()}-historic",
                content_hash=_hash("prior imported bytes"),
                byte_size=800,
            )
            db.add(old)
            await db.commit()

        async with app() as db:
            await select_access_scope(
                db,
                user_id=owner.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            run = await db.get(NodeRun, pending.id)
            provider_op = await db.get(ProviderOperation, op.id)
            assert run is not None and provider_op is not None
            with pytest.raises(ValidationAppError) as duplicate:
                await persist_production_artifact(
                    db,
                    run=run,
                    artifact_type=kind,
                    grants=media_completion_grants(run.input_snapshot, provider_op.request_summary),
                    stored=StoredObject(
                        old.object_key, old.content_hash, old.byte_size, old.mime_type
                    ),
                )
            assert duplicate.value.details["code"] == "PRODUCTION_SOURCE_EVIDENCE_INVALID"
            historic = await db.get(Artifact, old.id)
            assert historic is not None and historic.produced_by_run_id is None
            assert (
                await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.artifact_id == old.id,
                    )
                )
                == 0
            )

        stored = StoredObject(
            object_key=f"fixtures/{uuid4()}",
            content_hash=_hash("original generated output"),
            mime_type="image/png" if kind == "image" else "video/mp4",
            byte_size=800,
        )
        for rollback in (True, False):
            async with app() as db:
                await select_access_scope(
                    db,
                    user_id=owner.id,
                    workspace_id=project.workspace_id,
                    project_id=project.id,
                )
                run = await db.get(NodeRun, pending.id)
                provider_op = await db.get(ProviderOperation, op.id)
                assert run is not None and provider_op is not None
                original = media_completion_grants(run.input_snapshot, provider_op.request_summary)
                artifact = await persist_production_artifact(
                    db,
                    run=run,
                    artifact_type=kind,
                    stored=stored,
                    grants=original,
                )
                run.status = "completed"
                run.result_artifact_id = artifact.id
                run.output_summary = {
                    "artifact_id": str(artifact.id),
                    "content_hash": artifact.content_hash,
                }
                provider_op.status = "succeeded"
                provider_op.completed_at = datetime.now(UTC)
                await db.flush()
                previous = (
                    await db.scalars(
                        select(ArtifactSourceUse).where(
                            ArtifactSourceUse.artifact_id == artifact.id,
                        )
                    )
                ).one()
                assert (
                    previous.source_revision_id == grant.id
                    and previous.consumer_node_run_id == run.id
                )
                assert await read_verified_production_sources(db, project.id, [artifact.id]) == {
                    artifact.id: (source.id,),
                }
                if rollback:
                    await db.rollback()
                else:
                    await db.commit()
            async with w.admin() as db:
                assert await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.project_id == project.id,
                    )
                ) == (0 if rollback else 1)
                visible = await db.scalar(
                    select(Artifact.id).where(Artifact.object_key == stored.object_key)
                )
                assert (visible is None) == rollback
        async with app() as db:
            await select_access_scope(
                db,
                user_id=owner.id,
                workspace_id=project.workspace_id,
                project_id=project.id,
            )
            run = await db.get(NodeRun, pending.id)
            provider_op = await db.get(ProviderOperation, op.id)
            assert (
                run is not None and provider_op is not None and run.result_artifact_id is not None
            )
            replayed = await persist_production_artifact(
                db,
                run=run,
                artifact_type=kind,
                stored=stored,
                grants=media_completion_grants(run.input_snapshot, provider_op.request_summary),
            )
            assert replayed.id == run.result_artifact_id
            assert (
                await db.scalar(
                    select(func.count(ArtifactSourceUse.id)).where(
                        ArtifactSourceUse.artifact_id == replayed.id,
                    )
                )
                == 1
            )
            with pytest.raises(ValidationAppError) as refused:
                await vision_source_revisions(db, project_id=project.id, artifact_ids=[replayed.id])
            assert refused.value.details["code"] == "SOURCE_USE_BLOCKED"
    finally:
        await engine.dispose()
