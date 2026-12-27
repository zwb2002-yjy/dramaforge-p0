"""Revise an in-progress or delivered episode with real PostgreSQL and media receipts."""

import asyncio
import base64
import json
import os
import subprocess
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from app.access.models import Project, User, Workspace
from app.access.work_scopes import list_pending_business_flow_scopes
from app.assets.from_artifact_service import AssetFromArtifactRequest, AssetFromArtifactService
from app.assets.models import (
    Asset,
    AssetVersion,
    AssetVersionReference,
    Episode,
    Scene,
    ScriptDocument,
    Shot,
)
from app.assets.private_edit_media import read_private_edit_media
from app.assets.source_use import SourceUseService
from app.config import clear_settings_cache, get_settings
from app.contracts.delivered_film import DeliveredEpisodeEvidence
from app.delivery.models import Export
from app.director.business_flow_models import (
    DirectorBusinessFlowInstance,
    DirectorBusinessFlowStep,
    DirectorBusinessFlowStepAttempt,
)
from app.director.complete_film_plan import STORY_FLOW_KEY, film_episode_key, film_media_key
from app.director.inbox import receive_production_event
from app.director.master_run_models import DirectorMasterRunPlan
from app.director.turn_models import DirectorTurn
from app.director.wakeup import process_director_wakeup
from app.editing.models import EditSession
from app.events.models import EventLog, OutboxEvent
from app.execution import media_io
from app.execution.models import Artifact, GraphNode, NodeRun, ProviderOperation
from app.execution.runtime_invariants import evaluate_required_dependencies
from app.production import timeline_renderer
from app.production.application.facts import ProductionFacts
from app.production.series_delivery import read_original_film_delivery
from app.providers import agnes, connection_service
from app.providers.availability_models import ProviderModelAvailability
from app.providers.destinations import DestinationService, destination_configuration_hash
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.models import ProviderConnection, ProviderModelBinding
from app.providers.workspace_credentials import configured_byok_keyring
from app.runtime.scheduler import NodeRunScheduler, RedisStreamPublisher
from app.shared.errors import ConflictError, ValidationAppError
from app.storage import minio_store
from app.workers import director, jobs
from arq import Retry
from pg_support import _async_url
from pg_support import pytestmark as pytestmark
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.fixtures.director_http_pg import (
    HttpAgent,
    _accept,
    _agent_scope,
    _open_thread,
    _settle,
    _turn_failure,
)
from tests.fixtures.director_http_pg import agent_destinations as agent_destinations
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.fixtures.research_formal_story import (
    _chat_text,
    _chat_tool,
    _licensed_still,
    _read_formal,
    _scoped_thread,
    _seed_research,
    _set_file_use,
)
from tests.unit import model_infra_fixture

ORIGINAL_PROMPT = "蓝色纸灯讲述石桥的旧故事。"
REVISED_VIDEO_PROMPT = "同一盏蓝色纸灯慢慢照亮桥栏上的花纹。"
REVISED_DIALOGUE = "沿这道桥栏，可以看到老匠人的纹样。"
REVISED_CAPTION = "灯影照见桥栏上的旧纹样。"
STATIC_CAPTION = "第二集保留已有许可的静图。"
REFERENCE_ORIGIN = "https://owned-in-progress-fixture.invalid"
RESULT_ORIGIN = "https://8.8.8.8/in-progress-fixture"
IMAGE_URL = f"{RESULT_ORIGIN}/frame.png"
VIDEO_URLS = [f"{RESULT_ORIGIN}/first.mp4", f"{RESULT_ORIGIN}/revised.mp4"]


def _ffmpeg(*args) -> None:
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-threads", "1", *map(str, args)],
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def _png() -> bytes:
    image = BytesIO()
    Image.new("RGB", (144, 256), "#1565bb").save(image, format="PNG")
    return image.getvalue()


async def _bind_models(agent: HttpAgent, existing: HttpAgent, monkeypatch) -> dict[str, UUID]:
    """Install the synthetic catalog and qualify it via actual discovery and destinations."""
    engine = create_async_engine(_async_url(agent.database.name))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as db:
            project = await db.get(Project, agent.project_id)
            owner = await db.get(User, agent.actor_id)
            assert project is not None and owner is not None
            original = (
                await db.scalars(
                    select(ProductionModelProfile).where(
                        ProductionModelProfile.project_id == existing.project_id,
                    )
                )
            ).one()
            crypto = configured_byok_keyring().encrypt("local-synthetic-in-progress-media")
            credential_factory = model_infra_fixture.EncryptedProviderCredential

            def encrypted(**values):
                return credential_factory(
                    **{**values, "ciphertext": crypto.ciphertext, "key_version": crypto.key_version}
                )

            with monkeypatch.context() as fixtures:
                fixtures.setattr(model_infra_fixture, "EncryptedProviderCredential", encrypted)
                await model_infra_fixture.seed_model_infra(db, project=project, user=owner)
            new = (
                await db.scalars(
                    select(ProductionModelProfile).where(
                        ProductionModelProfile.project_id == project.id,
                    )
                )
            ).one()
            new.bindings = {**new.bindings, **original.bindings}
            bindings = {
                binding.media_type: binding
                for binding in await db.scalars(
                    select(ProviderModelBinding).where(
                        ProviderModelBinding.workspace_id == agent.workspace_id
                    ),
                )
                if binding.media_type in ("image", "video")
            }
            assert set(bindings) == {"image", "video"}
            connection_id = bindings["image"].connection_id
            assert bindings["video"].connection_id == connection_id
            await db.commit()
    finally:
        await engine.dispose()

    async def discovery(request):
        assert request.method == "GET" and request.url.host == "api.agnes-ai.cn"
        assert request.url.path.endswith("/models")
        return httpx.Response(
            200, json={"data": [{"id": binding.model_id} for binding in bindings.values()]}
        )

    client = httpx.AsyncClient
    with monkeypatch.context() as probe_transport:

        def use_discovery(*args, **kwargs):
            return client(*args, **{**kwargs, "transport": httpx.MockTransport(discovery)})

        probe_transport.setattr(connection_service.httpx, "AsyncClient", use_discovery)
        async with agent.factory() as db:
            actor, _ = await _agent_scope(agent, db)
            receipt = await connection_service.ProviderConnectionService(db).probe(
                workspace_id=agent.workspace_id,
                connection_id=connection_id,
                actor=actor,
                capability="auth_models",
            )
            assert receipt.status == "passed"
            visible = list(
                await db.scalars(
                    select(ProviderModelAvailability).where(
                        ProviderModelAvailability.connection_id == connection_id,
                        ProviderModelAvailability.effective_status == "visible",
                    )
                )
            )
            assert {item.remote_model_id for item in visible} == {
                binding.model_id for binding in bindings.values()
            }
            assert all(item.positive_evidence_id is not None for item in visible)
            await db.commit()
    async with agent.factory() as db:
        actor, _ = await _agent_scope(agent, db)
        workspace = await db.get(Workspace, agent.workspace_id)
        connection = await db.get(ProviderConnection, connection_id)
        assert workspace is not None and connection is not None
        for kind, binding in bindings.items():
            purposes = (
                ["image_generation"]
                if kind == "image"
                else ["video_generation", "reference_delivery"]
            )
            await DestinationService(db, actor=actor, workspace=workspace).declare(
                binding_ref=str(binding.id),
                expected_revision=0,
                expected_configuration_hash=destination_configuration_hash(binding, connection),
                processing_location="external",
                purposes=purposes,
                additional_result_origins=["https://8.8.8.8"],
            )
        await db.commit()
    return {kind: binding.id for kind, binding in bindings.items()}


@dataclass
class MediaTransport:
    agent: HttpAgent
    frame: bytes
    videos: list[bytes]
    original_outcome: str
    media_calls: list[dict] = field(default_factory=list)
    polls: list[str] = field(default_factory=list)
    complete_old: bool = False

    async def request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.agnes-ai.cn"
        if request.method == "POST" and request.url.path == agnes.AGNES_IMAGE_PATH:
            wire = json.loads(request.content)
            assert wire["prompt"] == ORIGINAL_PROMPT and wire["extra_body"] == {
                "response_format": "url"
            }
            self.media_calls.append({"kind": "image", "prompt": wire["prompt"]})
            return httpx.Response(200, json={"data": [{"url": IMAGE_URL}]})
        if request.method == "POST" and request.url.path == agnes.AGNES_VIDEO_CREATE_PATH:
            wire = json.loads(request.content)
            assert set(wire) == {
                "model",
                "prompt",
                "num_frames",
                "frame_rate",
                "width",
                "height",
                "image",
            }
            assert (wire["num_frames"], wire["frame_rate"], wire["width"], wire["height"]) == (
                121,
                24,
                720,
                1280,
            )
            reference = wire["image"]
            if reference.startswith("https://"):
                parsed = urlsplit(reference)
                assert f"{parsed.scheme}://{parsed.netloc}" == REFERENCE_ORIGIN and parsed.query
                response = await self.agent.client.get(f"{parsed.path}?{parsed.query}")
                assert response.status_code == 200
                actual_frame = response.content
            else:
                actual_frame = base64.b64decode(reference, validate=True)
            assert sha256(actual_frame).digest() == sha256(self.frame).digest()
            ordinal = sum(item["kind"] == "video" for item in self.media_calls)
            assert ordinal < 2
            assert wire["prompt"] == [ORIGINAL_PROMPT, REVISED_VIDEO_PROMPT][ordinal]
            handle = f"{self.agent.project_id.hex}-video-{ordinal}"
            self.media_calls.append(
                {
                    "kind": "video",
                    "prompt": wire["prompt"],
                    "frame_sha256": sha256(actual_frame).hexdigest(),
                    "handle": handle,
                }
            )
            if ordinal == 0 and self.original_outcome == "unknown":
                raise httpx.ReadTimeout(
                    "Synthetic transport lost the Create response", request=request
                )
            return httpx.Response(200, json={"video_id": handle})
        assert request.method == "GET" and request.url.path == agnes.AGNES_VIDEO_BY_ID_PATH
        handle = request.url.params["video_id"]
        handles = [item["handle"] for item in self.media_calls if item["kind"] == "video"]
        ordinal = handles.index(handle)
        self.polls.append(handle)
        if ordinal == 0 and self.original_outcome == "late" and not self.complete_old:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(200, json={"status": "completed", "video_url": VIDEO_URLS[ordinal]})

    async def download(self, request: httpx.Request) -> httpx.Response:
        uri = str(request.url)
        assert request.method == "GET" and uri in {IMAGE_URL, *VIDEO_URLS}
        content, mime = (
            (self.frame, "image/png")
            if uri == IMAGE_URL
            else (self.videos[VIDEO_URLS.index(uri)], "video/mp4")
        )
        return httpx.Response(200, headers={"Content-Type": mime}, content=content)


@dataclass
class RevisionWorld:
    agent: HttpAgent
    source_id: UUID
    thread: str
    original_plan: dict
    original_goal: UUID
    original_story: str
    media: MediaTransport
    publisher: RedisStreamPublisher

    @property
    def project_path(self) -> str:
        return f"/api/v1/projects/{self.agent.project_id}"

    @property
    def run_path(self) -> str:
        return f"{self.project_path}/director/master-runs/{self.original_goal}"


async def _goal(world: RevisionWorld) -> dict:
    response = await world.agent.client.get(world.run_path)
    assert response.status_code == 200, response.text
    return response.json()


async def _command(world: RevisionWorld, operation: str) -> dict:
    active = await _goal(world)
    response = await world.agent.client.post(
        f"{world.run_path}/{operation}",
        headers=world.agent.headers,
        json={"expected_revision": active["revision"]},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _plan(world: RevisionWorld, plan_id: str) -> dict:
    response = await world.agent.client.get(f"{world.run_path}/plans/{plan_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def _apply(
    world: RevisionWorld, plan: dict, *, continue_after_apply: bool = False
) -> httpx.Response:
    return await world.agent.client.post(
        f"{world.project_path}/director/proposals/{plan['proposal_id']}/apply",
        headers=world.agent.headers,
        json={
            "decisions": [{"item_id": plan["decision_ref"], "decision": "accepted"}],
            **({"continue_after_apply": True} if continue_after_apply else {}),
        },
    )


async def _flows(world: RevisionWorld, plan_id: str) -> dict[str, UUID]:
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        rows = await db.scalars(
            select(DirectorBusinessFlowInstance).where(
                DirectorBusinessFlowInstance.plan_id == UUID(plan_id),
            )
        )
        return {row.flow_key: row.id for row in rows}


async def _steps(world: RevisionWorld, plan_id: str) -> list[dict]:
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        rows = await db.execute(
            select(
                DirectorBusinessFlowInstance.flow_key,
                DirectorBusinessFlowInstance.status.label("flow_status"),
                DirectorBusinessFlowInstance.wait_reason.label("flow_wait_reason"),
                DirectorBusinessFlowStep.step_key,
                DirectorBusinessFlowStep.status,
                DirectorBusinessFlowStep.wait_reason,
                DirectorBusinessFlowStepAttempt.status.label("attempt_status"),
                DirectorBusinessFlowStepAttempt.node_run_id,
                DirectorBusinessFlowStepAttempt.error_code,
                DirectorBusinessFlowStepAttempt.receipt_ref,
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
            .where(DirectorBusinessFlowInstance.plan_id == UUID(plan_id))
        )
        return [dict(row) for row in rows.mappings()]


def _receipt(steps: list[dict], flow: str, step: str) -> dict | None:
    accepted = [
        row["receipt_ref"]
        for row in steps
        if row["flow_key"] == flow
        and row["step_key"] == step
        and row["attempt_status"] == "succeeded"
    ]
    assert len(accepted) <= 1
    return accepted[0] if accepted else None


def _status_evidence(steps: list[dict]) -> list[dict]:
    return [
        {
            **{
                key: row[key]
                for key in (
                    "flow_key",
                    "flow_status",
                    "flow_wait_reason",
                    "step_key",
                    "status",
                    "wait_reason",
                    "attempt_status",
                    "error_code",
                )
            },
            "receipt_code": (row["receipt_ref"] or {}).get("code"),
        }
        for row in steps
    ]


async def _drain(world: RevisionWorld, plan_id: str, chosen: set[str], stop) -> list[dict]:
    flows = await _flows(world, plan_id)
    assert chosen <= flows.keys()
    for _ in range(125):
        steps = await _steps(world, plan_id)
        if await stop(steps):
            return steps
        for name, identity in flows.items():
            if name in chosen:
                await director.execute_business_flow({}, str(identity))
        async with world.agent.factory() as db:
            scheduler = NodeRunScheduler(db, world.publisher)
            await scheduler.dispatch_pending(
                worker_id="in-progress-pg", project_id=world.agent.project_id
            )
        async with world.agent.factory() as db:
            await _agent_scope(world.agent, db)
            runnable = list(
                await db.scalars(
                    select(NodeRun.id)
                    .where(
                        NodeRun.project_id == world.agent.project_id,
                        NodeRun.status == "queued",
                        (
                            NodeRun.next_attempt_at.is_(None)
                            | (NodeRun.next_attempt_at <= datetime.now(UTC))
                        ),
                    )
                    .order_by(NodeRun.created_at, NodeRun.id)
                )
            )
        for identity in runnable:
            try:
                result = await jobs.execute_node_run({}, str(identity))
            except Retry:
                continue
            if result["status"] == "failed":
                async with world.agent.factory() as db:
                    await _agent_scope(world.agent, db)
                    node = await db.get(NodeRun, identity)
                    assert node is not None and world.media.original_outcome == "unknown", result
                    video_id = node.id
                    if node.error_code == "UPSTREAM_TERMINAL_FAILURE":
                        dependency = await evaluate_required_dependencies(db, run=node)
                        assert dependency.error_code == node.error_code
                        [video_id] = [
                            item.run_id
                            for item in dependency.dependencies
                            if item.node_key == "video" and item.status == "failed"
                        ]
                        video = await db.get(NodeRun, video_id)
                        assert (
                            video is not None and video.error_code == "PROVIDER_SUBMISSION_UNKNOWN"
                        )
                    else:
                        assert node.error_code == "PROVIDER_SUBMISSION_UNKNOWN", result
                    op = await db.scalar(
                        select(ProviderOperation).where(
                            ProviderOperation.node_run_id == video_id,
                            ProviderOperation.operation_kind == "video.generate",
                            ProviderOperation.status == "unknown_submission",
                        )
                    )
                    assert op is not None and op.provider_operation_id is None, result
        await asyncio.sleep(0.2)
    pytest.fail(
        str(
            {
                "steps": _status_evidence(await _steps(world, plan_id)),
                "creates": world.media.media_calls,
            }
        )
    )


async def _state(world: RevisionWorld) -> dict:
    """Read actual DB versions and immutable business identities in the app scope."""
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        project_id = world.agent.project_id
        episodes = list(await db.scalars(select(Episode).where(Episode.project_id == project_id)))
        scenes = list(
            await db.scalars(
                select(Scene).where(Scene.episode_id.in_([item.id for item in episodes]))
            )
        )
        shots = list(await db.scalars(select(Shot).where(Shot.project_id == project_id)))
        edits = list(
            await db.scalars(select(EditSession).where(EditSession.project_id == project_id))
        )
        exports = list(await db.scalars(select(Export).where(Export.project_id == project_id)))
        documents = list(
            await db.scalars(
                select(ScriptDocument)
                .where(
                    ScriptDocument.project_id == project_id,
                )
                .order_by(ScriptDocument.created_at, ScriptDocument.id)
            )
        )
        media = list(
            await db.scalars(
                select(ProviderOperation)
                .join(NodeRun)
                .where(
                    NodeRun.project_id == project_id,
                    ProviderOperation.actual_provider == "agnes",
                )
                .order_by(ProviderOperation.created_at, ProviderOperation.id)
            )
        )
        renders = list(
            await db.scalars(
                select(ProviderOperation)
                .join(NodeRun)
                .where(
                    NodeRun.project_id == project_id,
                    ProviderOperation.actual_provider == "local_ffmpeg",
                )
                .order_by(ProviderOperation.created_at, ProviderOperation.id)
            )
        )
        return {
            "episodes": {
                row.episode_number: {
                    "episode": (row.id, row.version, row.title, row.synopsis),
                    "scenes": sorted(
                        (scene.id, scene.version, scene.scene_number, scene.synopsis)
                        for scene in scenes
                        if scene.episode_id == row.id
                    ),
                    "shots": sorted(
                        (
                            shot.id,
                            shot.version,
                            shot.shot_number,
                            shot.visual_description,
                            shot.dialogue,
                            shot.image_prompt,
                            shot.video_prompt,
                            shot.formal_keyframe_artifact_id,
                            shot.formal_video_artifact_id,
                        )
                        for shot in shots
                        if any(
                            shot.scene_id == scene.id and scene.episode_id == row.id
                            for scene in scenes
                        )
                    ),
                    "edits": sorted(
                        (item.id, item.version, item.timeline)
                        for item in edits
                        if item.episode_id == row.id
                    ),
                    "exports": sorted(
                        (
                            item.id,
                            item.status,
                            item.render_node_run_id,
                            item.result_artifact_id,
                            item.timeline_version,
                            item.timeline_hash,
                            item.manifest.get("subtitle_artifact_id"),
                        )
                        for item in exports
                        if item.episode_id == row.id
                    ),
                }
                for row in episodes
            },
            "documents": [(item.id, item.version, item.content_hash) for item in documents],
            "media": [
                (
                    op.id,
                    op.node_run_id,
                    op.operation_kind,
                    op.status,
                    op.provider_operation_id,
                    op.request_fingerprint,
                )
                for op in media
            ],
            "renders": [(op.id, op.node_run_id) for op in renders],
        }


@pytest.fixture
async def revision_world(
    http_agent, agent_destinations, request, monkeypatch, tmp_path
):
    redis_url = os.environ.get("TEST_DIRECTOR_REDIS_URL")
    # The official quality runner passes DB 0 as its test service address.
    # This fixture always uses DB 14, separate from its other test suites.
    if redis_url not in {"redis://redis-quality:6379/0", "redis://redis-quality:6379/14"}:
        pytest.fail("in-progress revision requires the isolated quality Redis", pytrace=False)
    monkeypatch.setenv("REDIS_URL", "redis://redis-quality:6379/14")
    clear_settings_cache()
    scenario = getattr(request, "param", "completed")
    reuse_existing = scenario == "reuse_existing"
    generated_number = 2 if reuse_existing else 1
    static_number = 3 - generated_number
    original = http_agent
    created = await original.client.post(
        "/api/v1/projects",
        headers=original.headers,
        json={
            "workspace_id": str(original.workspace_id),
            "name": f"In-progress serial {uuid4().hex[:8]}",
            "aspect_ratio": "9:16",
            "work_type": "serial_comic",
            "planned_episode_count": 2,
            "creative_goal": "讲述石桥和老匠人的作品",
            "audience": "测试观看者",
        },
    )
    assert created.status_code == 201, created.text
    agent = replace(original, project_id=UUID(created.json()["id"]))
    assert created.json()["creative_profile"]["version"] == 1
    monkeypatch.setenv("REFERENCE_PUBLIC_BASE_URL", REFERENCE_ORIGIN)
    clear_settings_cache()
    store = minio_store.MinioObjectStore(get_settings())
    monkeypatch.setattr(minio_store, "_MEMORY_SINGLETON", store)
    monkeypatch.setattr(director, "get_session_factory", lambda: agent.factory)
    monkeypatch.setattr(jobs, "get_session_factory", lambda: agent.factory)
    renderer_settings = timeline_renderer.get_settings().model_copy(
        update={"app_env": "development"}
    )
    monkeypatch.setattr(timeline_renderer, "get_settings", lambda: renderer_settings)

    bindings = await _bind_models(agent, original, monkeypatch)
    async with agent.factory() as db:
        actor, project = await _agent_scope(agent, db)
        project.allow_external_cloud = True
        licensed = await _licensed_still(db, actor, project, store)
        if reuse_existing:
            reference = await db.get(
                AssetVersionReference, UUID(licensed["asset_version_reference_id"]),
            )
            assert reference is not None
            await SourceUseService(db, actor=actor, project=project).declare(
                artifact_id=reference.artifact_id, request_key="reuse-existing-synthetic-still",
                allowed_uses=["creation", "export", "external_processing"],
                statement="隔离合成素材允许给替身文本服务读取素材身份",
            )
        await db.commit()
    source, _, ref = await _seed_research(
        agent, store, key="bridge-revision-source", result_text="石桥护栏保存着匠人的旧纹样。"
    )
    await _set_file_use(
        agent,
        source.id,
        key="bridge-revision-license",
        allowed_uses=["research", "creation", "external_processing", "export"],
    )
    videos = []
    for ordinal, color in enumerate(("0x1565BB", "0x1E88DE")):
        output = tmp_path / f"provider-{ordinal}.mp4"
        _ffmpeg(
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=144x256:r=24:d=5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            output,
        )
        videos.append(output.read_bytes())
    media = MediaTransport(agent, _png(), videos, "completed" if reuse_existing else scenario)
    previous_runtime = agnes.AgnesRuntime.__init__
    previous_download = media_io._download_provider_media

    def use_runtime(self, **kwargs):
        previous_runtime(self, **{**kwargs, "transport": httpx.MockTransport(media.request)})

    async def use_download(**kwargs):
        return await previous_download(
            **{**kwargs, "transport": httpx.MockTransport(media.download)}
        )

    monkeypatch.setattr(agnes.AgnesRuntime, "__init__", use_runtime)
    monkeypatch.setattr(media_io, "_download_provider_media", use_download)

    thread = await _open_thread(agent, project_scope=True)
    story_a = (
        f"# Episode {generated_number} — 石桥\n从旧石桥的入口讲起。\n"
        "## Scene 1 — 石桥入口 / day\n"
        f"### Shot 1 — wide\nVisual: {ORIGINAL_PROMPT}\nDialogue: 这是一座古老的石桥。\nDuration: 5"
    )
    story_b = (
        f"# Episode {static_number} — 纸灯\n介绍另一盏许可的纸灯。\n"
        "## Scene 1 — 灯台 / day\n"
        "### Shot 1 — wide\nVisual: 灯台保持安静。\nDuration: 3"
    )
    slot = {"scene_number": 1, "shot_number": 1}
    rule = "approved_plan_technical_selection_v1"
    film = {
        "title": "双集石桥",
        "episodes": [
            {
                "episode_number": generated_number,
                "title": "石桥",
                "story_markdown": story_a,
                "clips": [
                    {
                        "source": {"kind": "generated_media", "generation_key": "video"},
                        "duration_seconds": 4,
                        "subtitle": "从石桥的入口讲起。",
                    }
                ],
                "generations": [
                    {
                        "key": "frame",
                        "draft_shot": slot,
                        "selection_rule": rule,
                        "execution": {
                            "stage": "image_keyframe",
                            "mode_id": "text_to_image",
                            "prompt": ORIGINAL_PROMPT,
                            "requested_binding_id": str(bindings["image"]),
                            "output": {"aspect_ratio": "9:16"},
                        },
                    },
                    {
                        "key": "video",
                        "draft_shot": slot,
                        "selection_rule": rule,
                        "first_frame": {"generation_key": "frame"},
                        "execution": {
                            "stage": "video",
                            "mode_id": "first_frame",
                            "prompt": ORIGINAL_PROMPT,
                            "requested_binding_id": str(bindings["video"]),
                            "output": {"aspect_ratio": "9:16", "duration_seconds": 5},
                        },
                    },
                ],
            },
            {
                "episode_number": static_number,
                "title": "纸灯",
                "story_markdown": story_b,
                "clips": [{"source": licensed, "duration_seconds": 3, "subtitle": STATIC_CAPTION}],
            },
        ],
    }

    film["episodes"].sort(key=lambda episode: episode["episode_number"])

    async def ask_original(request):
        assert "石桥护栏保存着匠人的旧纹样。" in str(json.loads(request.content)["messages"])
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            {"complete_film": film, "max_provider_calls": 2},
        )

    agent.chat.handle = ask_original
    start = await _accept(
        agent,
        thread,
        {
            "content": "按此研究制作这两集",
            "intent": "create_goal",
            "research_ref": ref,
            "request_key": "initial-serial",
        },
    )
    proposed = (await _settle(agent, thread, start))["turn"]
    assert proposed["status"] == "completed" and proposed["plan_id"], await _turn_failure(
        agent, proposed
    )
    publisher = RedisStreamPublisher(get_settings().redis_url)
    try:
        world = RevisionWorld(
            agent, source.id, thread, {}, UUID(proposed["master_run_id"]), story_b, media, publisher
        )
        world.original_plan = await _plan(world, proposed["plan_id"])
        assert world.original_plan["decision_status"] == "pending"
        applied = await _apply(world, world.original_plan)
        assert applied.status_code == 200 and applied.json()["accepted"] == [
            world.original_plan["decision_ref"]
        ], applied.text

        async def initial_ready(steps):
            if not _receipt(steps, film_episode_key(static_number), "deliver"):
                return False
            adopted = _receipt(steps, film_media_key(generated_number, "frame"), "adopt_media")
            if not adopted:
                return False
            if media.original_outcome == "completed":
                return _receipt(
                    steps, film_media_key(generated_number, "video"), "adopt_media",
                ) is not None
            state = await _state(world)
            video = next((op for op in state["media"] if op[2] == "video.generate"), None)
            return video is not None and video[3] in (
                {"unknown_submission"}
                if media.original_outcome == "unknown"
                else {"submitted", "running"}
            )

        await _drain(
            world,
            world.original_plan["id"],
            {
                STORY_FLOW_KEY,
                film_media_key(generated_number, "frame"),
                film_media_key(generated_number, "video"),
                film_episode_key(static_number),
            },
            initial_ready,
        )
        assert (await _goal(world))["status"] != "succeeded"
        assert [item["kind"] for item in media.media_calls] == ["image", "video"]
        yield world
    finally:
        await publisher.close()


def _tool_reply(request, name, args, call_id):
    body = json.loads(request.content)
    assert name in {item["function"]["name"] for item in body.get("tools", [])}
    return httpx.Response(
        200,
        json={
            "model": body["model"],
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ],
                    },
                }
            ],
        },
    )


async def _propose_revision(world: RevisionWorld, *, key="revise-episode-one") -> dict:
    goal = await _goal(world)
    if goal["status"] != "paused":
        await _command(world, "pause")
        goal = await _goal(world)
    assert goal["status"] == "paused" and goal["current_plan_id"] == world.original_plan["id"]
    base = {
        "kind": "accepted",
        "plan_id": world.original_plan["id"],
        "plan_revision": world.original_plan["revision"],
        "plan_hash": world.original_plan["plan_hash"],
        "run_revision": goal["revision"],
    }
    original = (await _state(world))["episodes"][1]
    [shot] = original["shots"]
    reads = [
        ("shot_get", {"shot_id": str(shot[0])}, "shot-before"),
        (
            "project_film_plan_section_get",
            {
                "base": base,
                "section": "generations",
                "episode_number": 1,
                "generation_key": "video",
            },
            "generation-before",
        ),
        (
            "project_film_plan_section_get",
            {"base": base, "section": "clips", "episode_number": 1, "clip_ordinal": 0},
            "clip-before",
        ),
    ]
    received = []

    async def ask_revision(request):
        body = json.loads(request.content)
        assert str(world.source_id) not in request.content.decode()
        last = body["messages"][-1]
        if last["role"] == "tool":
            receipt = json.loads(last["content"])
            if not receipt["ok"] or len(received) == len(reads):
                return _chat_text(request, "请核对这次修改的正式状态。")
            received.append(receipt["data"])
        if len(received) < len(reads):
            return _tool_reply(request, *reads[len(received)])
        shot_read, generation, clip = received
        assert shot_read["id"] == str(shot[0])
        assert shot_read["formal_story_member"]["episode_id"] == str(original["episode"][0])
        [generation_item] = generation["items"]
        [clip_item] = clip["items"]
        new_generation = json.loads(generation_item["fragment"])
        assert (
            new_generation["key"] == "video"
            and new_generation["first_frame"]["generation_key"] == "frame"
        )
        new_generation["execution"]["prompt"] = REVISED_VIDEO_PROMPT
        next_clip = json.loads(clip_item["fragment"])
        next_clip["subtitle"] = REVISED_CAPTION
        changes = [
            {
                "kind": "update_formal_story",
                "episode_number": 1,
                "update": {
                    "before": shot_read["formal_story_member"],
                    "after": {
                        "kind": "shot",
                        "visual_description": shot_read["visual_description"],
                        "dialogue": REVISED_DIALOGUE,
                        "image_prompt": shot_read["image_prompt"],
                        "video_prompt": REVISED_VIDEO_PROMPT,
                    },
                },
            },
            {
                "kind": "replace_generation",
                "episode_number": 1,
                "generation_key": "video",
                "expected_hash": generation_item["item_hash"],
                "generation": new_generation,
            },
            {
                "kind": "replace_clip",
                "episode_number": 1,
                "clip_ordinal": 0,
                "expected_hash": clip_item["item_hash"],
                "clip": next_clip,
            },
        ]
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            {
                "revision": {"base": base, "changes": changes, "max_total_provider_calls": 3},
                "max_provider_calls": 1,
            },
        )

    world.agent.chat.handle = ask_revision
    accepted = await _accept(
        world.agent,
        world.thread,
        {
            "intent": "revise_goal",
            "master_run_id": str(world.original_goal),
            "expected_run_revision": goal["revision"],
            "request_key": key,
            "content": (
                "仅修改第一集正式正文中第一镜的对白、视频提示词和对应字幕。"
                "保留原首帧和第二集交付，最多新增一次视频生成。"
            ),
        },
    )
    result = (await _settle(world.agent, world.thread, accepted))["turn"]
    assert len(received) == len(reads), await _turn_failure(world.agent, result)
    return result


async def _export_files(
    world: RevisionWorld, receipt: dict, tmp_path: Path, label: str, subtitle: str
) -> dict:
    response = await world.agent.client.get(
        f"{world.project_path}/final-film/runs/{receipt['node_run_id']}"
    )
    assert response.status_code == 200, response.text
    job = response.json()
    result = job["result"]
    assert job["status"] == "completed" and job["episode_id"] == receipt["episode_id"]
    assert (
        result["export_id"] == receipt["export_id"]
        and result["artifact_id"] == receipt["artifact_id"]
        and result["node_run_id"] == receipt["node_run_id"]
        and result["timeline_hash"] == receipt["timeline_hash"]
    )
    assert result["subtitle_artifact_id"] == receipt["subtitle_artifact_id"]
    assert result["content_hash"] == receipt["mp4_content_hash"]
    assert result["subtitle_content_hash"] == receipt["srt_content_hash"]
    assert result["render_summary"].get("test_render") is not True
    assert result["render_summary"]["subtitle_burn_applied"] is True
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        export = await db.get(Export, UUID(result["export_id"]))
        assert export is not None and str(export.episode_id) == receipt["episode_id"]
        assert str(export.render_node_run_id) == receipt["node_run_id"]
        assert str(export.result_artifact_id) == receipt["artifact_id"]
        assert export.manifest["subtitle_artifact_id"] == receipt["subtitle_artifact_id"]
    files = {"export_id": result["export_id"], "render_node_run_id": result["node_run_id"]}
    for extension, identity, digest, count, mime in (
        ("mp4", "artifact_id", "content_hash", "byte_size", "video/mp4"),
        (
            "srt",
            "subtitle_artifact_id",
            "subtitle_content_hash",
            "subtitle_byte_size",
            "application/x-subrip",
        ),
    ):
        async with world.agent.factory() as db:
            await _agent_scope(world.agent, db)
            artifact = await db.get(Artifact, UUID(result[identity]))
            assert artifact is not None and artifact.project_id == world.agent.project_id
            assert artifact.produced_by_run_id == export.render_node_run_id
            assert (artifact.content_hash, artifact.byte_size, artifact.mime_type) == (
                result[digest],
                result[count],
                mime,
            )
        output = await world.agent.client.get(
            f"{world.project_path}/artifacts/{result[identity]}/content"
        )
        assert output.status_code == 200 and output.headers["content-type"].split(";", 1)[0] == mime
        assert sha256(output.content).hexdigest() == result[digest]
        assert len(output.content) == result[count] > 0
        path = tmp_path / f"{label}.{extension}"
        path.write_bytes(output.content)
        if extension == "mp4":
            _ffmpeg("-i", path, "-f", "null", "-")
        else:
            assert subtitle in output.text
        files[extension] = {
            "artifact_id": result[identity],
            "sha256": result[digest],
            "bytes": result[count],
            "mime": mime,
        }
    return files


async def test_in_progress_revision_updates_one_episode_and_preserves_another(
    revision_world, tmp_path
):
    world = revision_world
    original_steps = await _steps(world, world.original_plan["id"])
    old_story = _receipt(original_steps, STORY_FLOW_KEY, "apply_story")
    old_delivered = _receipt(original_steps, film_episode_key(2), "deliver")
    old_media = _receipt(original_steps, film_media_key(1, "video"), "adopt_media")
    old_frame = _receipt(original_steps, film_media_key(1, "frame"), "adopt_media")
    assert all((old_story, old_delivered, old_media, old_frame))
    old_files = await _export_files(
        world, old_delivered, tmp_path, "episode-2-original", STATIC_CAPTION
    )
    before = await _state(world)
    assert not before["episodes"][1]["exports"] and len(before["episodes"][2]["exports"]) == 1

    proposed = await _propose_revision(world)
    assert proposed["status"] == "completed" and proposed["plan_id"], await _turn_failure(
        world.agent, proposed
    )
    plan = await _plan(world, proposed["plan_id"])
    assert plan["decision_status"] == "pending"
    assert plan["proposal_id"] in proposed["proposal_ids"]
    assert plan["film_revision"]["preserved_episode_numbers"] == [2]
    revised = next(
        item for item in plan["complete_film"]["episodes"] if item["episode_number"] == 1
    )
    [previewed_update] = revised["story_updates"]
    assert previewed_update["before"]["kind"] == "shot"
    assert plan["film_revision"]["provider_calls"]["after_new"] == 1
    assert plan["complete_film"]["max_provider_calls"] == 3
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        frozen = await db.get(DirectorMasterRunPlan, UUID(plan["id"]))
        preserved = frozen.plan_data["carried_receipts"][film_episode_key(2)]["deliver"]
        assert all(
            preserved[field] == old_delivered[field]
            for field in ("export_id", "artifact_id", "subtitle_artifact_id")
        )
    assert await _state(world) == before
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]

    applied = await _apply(world, plan, continue_after_apply=True)
    assert applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]], (
        applied.text
    )
    assert (await _goal(world))["desired_state"] == "run"
    assert (await _goal(world))["current_plan_id"] == plan["id"]
    assert await _state(world) == before

    flows = await _flows(world, plan["id"])
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    updated = _receipt(await _steps(world, plan["id"]), STORY_FLOW_KEY, "apply_story")
    assert updated is not None, _status_evidence(await _steps(world, plan["id"]))
    assert updated["episodes"]["2"] == old_story["episodes"]["2"]
    assert (
        updated["document"]["script_document_id"]
        != old_story["episodes"]["1"]["script_document_id"]
    )
    updated_records = updated["story_update_receipts"]
    [saved_shot] = updated_records
    assert saved_shot["after"]["kind"] == "shot"
    after_story = await _state(world)
    [a] = after_story["episodes"][1]["shots"]
    assert (a[4], a[6]) == (REVISED_DIALOGUE, REVISED_VIDEO_PROMPT)
    assert after_story["episodes"][1]["episode"] == before["episodes"][1]["episode"]
    assert saved_shot["after"]["shot_id"] == str(a[0]) and saved_shot["after"]["version"] == a[1]
    assert after_story["episodes"][2] == before["episodes"][2]
    assert after_story["documents"][:-1] == before["documents"]
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        current = await db.get(ScriptDocument, after_story["documents"][-1][0])
        assert current.raw_text.endswith(world.original_story)
        assert REVISED_DIALOGUE in current.raw_text

    shot_thread = await _scoped_thread(world.agent, "shot", str(a[0]))
    proven = await _read_formal(
        world.agent,
        shot_thread,
        "read-revised-formal-shot",
        "shot_get",
        {"shot_id": str(a[0])},
        text=REVISED_VIDEO_PROMPT,
    )
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        observed = await db.get(DirectorTurn, UUID(proven["turn_id"]))
        proofs = observed.response_summary["tool_source_bases"]["shot_get"]["formal_story_reads"]
        assert {item["plan_id"] for item in proofs} == {world.original_plan["id"], plan["id"]}
        assert all(item["observed"]["version"] == a[1] for item in proofs)

    # Redelivery under the same approved Flow observes the original committed update.
    await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
    assert _receipt(await _steps(world, plan["id"]), STORY_FLOW_KEY, "apply_story") == updated
    assert await _state(world) == after_story

    async def complete(steps):
        return all(
            _receipt(steps, film_episode_key(number), "deliver") is not None for number in (1, 2)
        )

    finished = await _drain(world, plan["id"], set(flows), complete)
    [retained_generation] = [
        row
        for row in finished
        if row["flow_key"] == film_media_key(1, "frame")
        and row["step_key"] == "generate_media"
        and row["attempt_status"] == "succeeded"
    ]
    assert retained_generation["node_run_id"] == UUID(old_frame["node_run_id"])
    assert retained_generation["receipt_ref"]["retained"] is True
    new_frame = _receipt(finished, film_media_key(1, "frame"), "adopt_media")
    new_video = _receipt(finished, film_media_key(1, "video"), "adopt_media")
    assert (
        new_frame["artifact_id"] == old_frame["artifact_id"]
        and new_frame["node_run_id"] == old_frame["node_run_id"]
    )
    assert (
        new_video["artifact_id"] != old_media["artifact_id"]
        and new_video["node_run_id"] != old_media["node_run_id"]
    )
    current_b = _receipt(finished, film_episode_key(2), "deliver")
    assert all(
        current_b[field] == old_delivered[field]
        for field in ("export_id", "artifact_id", "subtitle_artifact_id")
    )
    new_files = await _export_files(
        world,
        _receipt(finished, film_episode_key(1), "deliver"),
        tmp_path,
        "episode-1-revised",
        REVISED_CAPTION,
    )
    assert (
        await _export_files(world, current_b, tmp_path, "episode-2-retained", STATIC_CAPTION)
        == old_files
    )
    final = await _state(world)
    assert final["episodes"][2] == before["episodes"][2]
    assert (
        final["media"][:-1] == before["media"]
        and len(final["renders"]) == len(before["renders"]) + 1
    )
    assert final["media"][-1][2:5] == (
        "video.generate",
        "succeeded",
        world.media.media_calls[-1]["handle"],
    )
    assert world.media.media_calls[-1]["frame_sha256"] == world.media.media_calls[1]["frame_sha256"]
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video", "video"]
    if evidence := os.environ.get("N13_EVIDENCE_DIR"):
        audit = {
            "project_id": str(world.agent.project_id),
            "old_plan_id": world.original_plan["id"],
            "replacement_plan_id": plan["id"],
            "approved_updates": updated_records,
            "retained_episode": old_files,
            "revised_episode": new_files,
            "provider_calls": world.media.media_calls,
        }
        (Path(evidence) / "in-progress-revision.json").write_text(
            json.dumps(audit, ensure_ascii=False, default=str, indent=2) + "\n",
            encoding="utf-8",
        )


@pytest.mark.parametrize("revision_world", ["reuse_existing"], indirect=True)
async def test_director_reuses_fixed_visual_in_second_episode_without_new_generation(
    revision_world, http_agent, tmp_path,
):
    world = revision_world
    old = world.original_plan
    prior_steps = await _steps(world, old["id"])
    first_delivery = _receipt(prior_steps, film_episode_key(1), "deliver")
    frame = _receipt(prior_steps, film_media_key(2, "frame"), "adopt_media")
    video = _receipt(prior_steps, film_media_key(2, "video"), "adopt_media")
    assert first_delivery and frame and video
    first_files = await _export_files(
        world, first_delivery, tmp_path, "first-before", STATIC_CAPTION,
    )
    before = await _state(world)
    assert len(before["media"]) == 2 and not before["episodes"][2]["exports"]

    async with http_agent.factory() as db:
        actor, other = await _agent_scope(http_agent, db)
        assert other.id != world.agent.project_id
        foreign = await _licensed_still(
            db, actor, other, minio_store.MinioObjectStore(get_settings()),
        )
        await db.commit()
    original_first, original_second = old["complete_film"]["episodes"]
    existing = {
        key: value for key, value in original_first["clips"][0]["source"].items()
        if value is not None
    }
    assert existing["kind"] == "asset_version" and existing != foreign
    await _command(world, "pause")

    async def propose(key, source_override=None):
        goal = await _goal(world)
        assert goal["status"] == "paused" and goal["current_plan_id"] == old["id"]
        base = {
            "kind": "accepted", "plan_id": old["id"], "plan_revision": old["revision"],
            "plan_hash": old["plan_hash"], "run_revision": goal["revision"],
        }
        reads = [
            ("project_film_plan_section_get", {
                "base": base, "section": "clips", "episode_number": 2, "clip_ordinal": 0,
            }, "original-second-clip"),
            ("film_materials_list", {}, "existing-materials"),
        ]
        evidence, rejected = [], []

        async def reply(request):
            last = json.loads(request.content)["messages"][-1]
            if last["role"] == "tool":
                receipt = json.loads(last["content"])
                if not receipt["ok"]:
                    assert len(evidence) == 2, receipt
                    rejected.append(receipt["error"]["code"])
                    return _chat_text(request, "当前项目不能使用这项素材，原计划仍保留。")
                evidence.append(receipt["data"])
            if len(evidence) < len(reads):
                return _tool_reply(request, *reads[len(evidence)])
            [item] = evidence[0]["items"]
            assert evidence[0]["next_cursor"] is None
            [member] = [m for m in evidence[1]["items"] if m["source"] == existing]
            assert not any(m["source"] == foreign for m in evidence[1]["items"])
            clip = json.loads(item["fragment"])
            assert clip["source"] == {"kind": "generated_media", "generation_key": "video"}
            clip["source"] = member["source"] if source_override is None else source_override
            return _tool_reply(request, "project_delivery_plan_propose", {
                "max_provider_calls": 0, "revision": {"base": base, "changes": [{
                    "kind": "replace_clip", "episode_number": 2, "clip_ordinal": 0,
                    "expected_hash": item["item_hash"], "clip": clip,
                }]},
            }, "reuse-second-visual")

        world.agent.chat.handle = reply
        accepted = await _accept(world.agent, world.thread, {
            "intent": "revise_goal", "master_run_id": str(world.original_goal),
            "expected_run_revision": goal["revision"], "request_key": key,
            "content": "只把第二集画面换成已经采用的静图，保留原字幕和第一集，不新增生成。",
        })
        turn = (await _settle(world.agent, world.thread, accepted))["turn"]
        assert len(evidence) == 2, await _turn_failure(world.agent, turn)
        return turn, rejected

    rejected, errors = await propose("reuse-foreign-negative", source_override=foreign)
    assert rejected["plan_id"] is None and not rejected["proposal_ids"], rejected
    assert errors == ["PROPOSAL_PRECONDITION_FAILED"]
    assert any(
        cause["code"] == "EDIT_SOURCE_NOT_ADOPTED"
        for failure in world.agent.captured_failures for cause in failure["causes"]
    )
    assert await _state(world) == before

    proposed, errors = await propose("reuse-licensed-existing")
    assert not errors and proposed["status"] == "completed" and proposed["plan_id"], (
        await _turn_failure(world.agent, proposed)
    )
    plan = await _plan(world, proposed["plan_id"])
    assert plan["decision_status"] == "pending" and await _flows(world, plan["id"]) == {}
    assert (await _goal(world))["current_plan_id"] == old["id"]
    revision = plan["film_revision"]
    assert revision["preserved_episode_numbers"] == [1]
    assert revision["provider_calls"] == {
        "before_total": 2, "after_total": 2, "before_new": 2, "after_new": 0,
    }
    [change] = revision["changes"]
    assert change["clip_impact"]["removed_generation_keys"] == ["frame", "video"]
    first, second = plan["complete_film"]["episodes"]
    assert second["generations"] == []
    assert first["clips"] == original_first["clips"]
    [clip] = second["clips"]
    original_clip = original_second["clips"][0]
    assert {key: value for key, value in clip["source"].items() if value is not None} == existing
    assert {key: value for key, value in clip.items() if key != "source"} == {
        key: value for key, value in original_clip.items() if key != "source"
    }
    assert await _state(world) == before

    applied = await _apply(world, plan, continue_after_apply=True)
    assert applied.status_code == 200 and applied.json()["accepted"] == [plan["decision_ref"]], (
        applied.text
    )
    assert (await _goal(world))["current_plan_id"] == plan["id"]
    flows = await _flows(world, plan["id"])
    assert not {film_media_key(2, "frame"), film_media_key(2, "video")} & flows.keys()
    async def complete(steps):
        return all(_receipt(steps, film_episode_key(n), "deliver") for n in (1, 2))

    finished = await _drain(world, plan["id"], set(flows), complete)
    retained = _receipt(finished, film_episode_key(1), "deliver")
    assert retained is not None
    assert (
        await _export_files(world, retained, tmp_path, "first-after", STATIC_CAPTION) == first_files
    )
    delivery = _receipt(finished, film_episode_key(2), "deliver")
    assert delivery is not None
    await _export_files(world, delivery, tmp_path, "second-with-saved-visual", clip["subtitle"])
    final = await _state(world)
    assert final["episodes"][1] == before["episodes"][1]
    assert final["episodes"][2]["shots"] == before["episodes"][2]["shots"]
    assert final["media"] == before["media"]
    [(_, _, timeline)] = final["episodes"][2]["edits"]
    [saved_clip] = timeline["clips"]
    assert {key: value for key, value in saved_clip["source"].items()
            if value is not None} == existing
    assert saved_clip["subtitle"] == clip["subtitle"]
    original = await _steps(world, old["id"])
    assert _receipt(original, film_media_key(2, "frame"), "adopt_media") == frame
    assert _receipt(original, film_media_key(2, "video"), "adopt_media") == video
    assert [call["kind"] for call in world.media.media_calls] == ["image", "video"]
    assert not world.agent.chat.fixture_errors


async def test_delivered_series_new_goal_changes_only_second_caption(revision_world, tmp_path):
    world = revision_world
    original = world.original_plan

    async def first_delivered(steps):
        return _receipt(steps, film_episode_key(1), "deliver") is not None

    finished = await _drain(world, original["id"], {film_episode_key(1)}, first_delivered)
    goal = await _goal(world)
    assert goal["status"] == "succeeded" and goal["current_plan_id"] == original["id"]
    first = _receipt(finished, film_episode_key(1), "deliver")
    second = _receipt(finished, film_episode_key(2), "deliver")
    old_source = original["complete_film"]["episodes"][1]["clips"][0]["source"]
    assert old_source["kind"] == "asset_version"
    asset_id = UUID(old_source["asset_id"])
    old_version_id = UUID(old_source["asset_version_id"])
    reference_id = UUID(old_source["asset_version_reference_id"])
    store = minio_store.get_object_store()
    async with world.agent.factory() as db:
        actor, project = await _agent_scope(world.agent, db)
        asset = await db.get(Asset, asset_id)
        reference = await db.get(AssetVersionReference, reference_id)
        old_still = await db.get(Artifact, reference.artifact_id)
        original_hash, original_key = old_still.content_hash, old_still.object_key
        assert asset.current_version_id == old_version_id
        image = BytesIO()
        Image.new("RGB", (40, 40), "#557799").save(image, format="PNG")
        stored = await store.put_bytes(
            object_key=f"projects/{project.id}/revision-fixture/new-edition.png",
            data=image.getvalue(), mime_type="image/png",
        )
        assert stored.content_hash != original_hash
        new_still = Artifact(
            project_id=project.id, artifact_type="image", storage_state="available",
            object_key=stored.object_key, content_hash=stored.content_hash,
            byte_size=stored.byte_size, mime_type="image/png", width=40, height=40,
        )
        db.add(new_still)
        await db.flush()
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=new_still.id, allowed_uses=["creation", "export"],
            statement="合成新版明确获准用于剪辑", request_key="delivered-still-new-edition",
        )
        adopted = await AssetFromArtifactService(db).create_with_receipt(
            project_id=project.id, actor=actor, request_key="delivered-still-promote",
            request=AssetFromArtifactRequest(
                kind=asset.kind, name=asset.name, artifact_id=new_still.id,
                target_asset_id=asset.id, expected_asset_version=asset.version,
            ),
        )
        assert adopted.asset_version_id != old_version_id
        assert (await db.get(AssetVersion, old_version_id)).status == "historical"
        with pytest.raises(ValidationAppError) as unbound:
            await read_private_edit_media(
                db, project_id=project.id, asset_id=asset_id, version_id=old_version_id,
                reference_id=reference_id, media_kinds=("image",), purpose="creation",
            )
        assert unbound.value.details["code"] == "EDIT_SOURCE_NOT_ADOPTED"
        await db.commit()
    before = await _state(world)
    assert len(before["renders"]) == 2
    origin = {
        "master_run_id": str(world.original_goal),
        "plan_id": original["id"],
        "plan_revision": original["revision"],
        "plan_hash": original["plan_hash"],
    }
    caption = "纸灯映亮了桥栏上的旧纹样。"
    message = {
        "intent": "create_goal",
        "content": f"仅把第二集片尾字幕改为「{caption}」，沿用画面，保留第一集，不生成素材。",
        "delivered_film_base": origin,
        "request_key": "second-caption-after-delivery",
    }

    async def goal_ids():
        response = await world.agent.client.get(f"{world.project_path}/director/master-runs")
        assert response.status_code == 200, response.text
        return {run["id"] for run in response.json()["items"]}

    existing = await goal_ids()
    stale = await _accept(
        world.agent,
        world.thread,
        {
            **message,
            "request_key": "wrong-delivery-version",
            "delivered_film_base": {**origin, "plan_revision": original["revision"] + 1},
        },
        expected_status=409,
    )
    assert stale["details"]["code"] == "DELIVERED_FILM_INPUT_STALE"
    assert await goal_ids() == existing
    assert await _state(world) == before
    base = {
        "kind": "delivered",
        "plan_id": original["id"],
        "plan_revision": original["revision"],
        "plan_hash": original["plan_hash"],
        "run_revision": goal["revision"],
    }

    async def revise_caption(request):
        messages = json.loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "user":
            assert last["content"] == message["content"]
            assert any(
                base in json.loads(row["content"])["recorded_facts"].get("film_revision_bases", [])
                for row in messages
                if row["role"] == "system" and '"recorded_facts"' in row["content"]
            )
            return _tool_reply(
                request,
                "project_film_plan_section_get",
                {"base": base, "section": "clips", "episode_number": 2, "clip_ordinal": 0},
                "read-delivered-caption",
            )
        assert last["tool_call_id"] == "read-delivered-caption"
        receipt = json.loads(last["content"])
        assert receipt["ok"] and receipt["data"]["base"] == base
        [item] = receipt["data"]["items"]
        clip = json.loads(item["fragment"])
        assert clip["subtitle"] == STATIC_CAPTION and clip["source"]["kind"] == "asset_version"
        change = {
            "kind": "replace_clip",
            "episode_number": 2,
            "clip_ordinal": 0,
            "expected_hash": item["item_hash"],
            "clip": {**clip, "subtitle": caption},
        }
        return _chat_tool(
            request,
            "project_delivery_plan_propose",
            {
                "revision": {"base": base, "changes": [change], "max_total_provider_calls": 0},
                "max_provider_calls": 0,
            },
        )

    world.agent.chat.handle = revise_caption
    accepted = await _accept(world.agent, world.thread, message)
    assert accepted["master_run_id"] != origin["master_run_id"]
    assert await goal_ids() == existing | {accepted["master_run_id"]}
    receipt = await world.agent.client.get(accepted["read_url"])
    assert receipt.status_code == 200 and receipt.json()["acceptance"] == accepted, receipt.text
    successor = replace(world, original_goal=UUID(accepted["master_run_id"]))
    proposed = (await _settle(world.agent, world.thread, accepted))["turn"]
    assert proposed["status"] == "completed" and proposed["plan_id"], await _turn_failure(
        world.agent, proposed
    )
    assert proposed["model_calls"] == 2
    pending = await _plan(successor, proposed["plan_id"])
    assert pending["delivered_film_base"] == origin and pending["decision_status"] == "pending"
    assert pending["film_revision"]["preserved_episode_numbers"] == [1]
    assert pending["film_revision"]["provider_calls"]["after_new"] == 0
    assert pending["film_revision"]["episode_impacts"] == [
        {"episode_number": 1, "story": "retain", "visuals": "retain", "audio": "retain",
         "subtitles": "retain", "editing": "retain", "export": "retain",
         "caption_only": False, "new_provider_calls": 0},
        {"episode_number": 2, "story": "retain", "visuals": "retain", "audio": "retain",
         "subtitles": "redo", "editing": "redo", "export": "redo",
         "caption_only": True, "new_provider_calls": 0},
    ]
    assert pending["complete_film"]["max_provider_calls"] == 0
    kept, changed = pending["complete_film"]["episodes"]
    retained = kept["retained_delivery"]
    assert retained["export_id"] == first["export_id"]
    assert retained["mp4_content_hash"] == first["mp4_content_hash"]
    assert retained["srt_content_hash"] == first["srt_content_hash"]
    assert changed["changes"]["editing"] == "replace" and changed["changes"]["story"] == "retain"
    edit_fields = ("episode_id", "edit_session_id", "timeline_version", "timeline_hash")
    assert changed["changes"]["prior_edit"] == {key: second[key] for key in edit_fields}
    assert changed["clips"][0]["subtitle"] == caption
    assert changed["clips"][0]["source"] == old_source
    assert changed["source_facts"] == original["complete_film"]["episodes"][1]["source_facts"]
    assert await _state(world) == before
    assert (await _goal(successor))["current_plan_id"] is None
    applied = await _apply(successor, pending)
    assert applied.status_code == 200 and applied.json()["accepted"] == [pending["decision_ref"]], (
        applied.text
    )
    flows = await _flows(successor, pending["id"])
    assert set(flows) == {STORY_FLOW_KEY, film_episode_key(2)}
    replay = await _apply(successor, pending)
    assert replay.status_code == 200 and replay.json()["accepted"] == [pending["decision_ref"]]
    assert await _flows(successor, pending["id"]) == flows

    async def second_delivered(steps):
        return _receipt(steps, film_episode_key(2), "deliver") is not None

    revised = await _drain(successor, pending["id"], set(flows), second_delivered)
    assert (await _goal(successor))["status"] == "succeeded"
    saved = _receipt(revised, film_episode_key(2), "save_edit")
    current = _receipt(revised, film_episode_key(2), "deliver")
    assert saved is not None and current is not None
    assert saved == {key: current[key] for key in edit_fields}  # New receipt, not retained.
    assert current["episode_id"] == second["episode_id"]
    assert current["edit_session_id"] == second["edit_session_id"]
    assert current["timeline_version"] == second["timeline_version"] + 1
    for key in ("node_run_id", "export_id", "timeline_hash", "mp4_content_hash",
                "srt_content_hash"):
        assert current[key] != second[key]
    await _export_files(world, first, tmp_path, "retained-one", "从石桥的入口讲起。")
    await _export_files(world, second, tmp_path, "original-two", STATIC_CAPTION)
    await _export_files(successor, current, tmp_path, "new-two", caption)
    after = await _state(world)
    assert after["episodes"][1] == before["episodes"][1]
    assert after["episodes"][2]["shots"] == before["episodes"][2]["shots"]
    assert after["documents"] == before["documents"] and after["media"] == before["media"]
    assert len(after["renders"]) == len(before["renders"]) + 1
    assert [call["kind"] for call in world.media.media_calls] == ["image", "video"]
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        assert (await db.get(Asset, asset_id)).current_version_id == adopted.asset_version_id
        assert (await db.get(AssetVersion, old_version_id)).status == "historical"
    assert sha256(await store.get_bytes(object_key=original_key)).hexdigest() == original_hash
    prior = await _goal(world)
    assert prior["status"] == "succeeded" and prior["revision"] == goal["revision"]
    assert prior["current_plan_id"] == original["id"]

    # The earlier export stays readable, but carrying it into a new delivery needs current rights.
    evidence = DeliveredEpisodeEvidence.model_validate(retained)
    await _set_file_use(world.agent, world.source_id, state="revoked", key="revoke-after-film")
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        historic = await read_original_film_delivery(
            db, project_id=world.agent.project_id, evidence=evidence,
        )
        assert historic.evidence.export_id == UUID(first["export_id"])
        with pytest.raises(ConflictError) as blocked:
            await read_original_film_delivery(
                db, project_id=world.agent.project_id, evidence=evidence, require_current_use=True,
            )
        assert blocked.value.details["code"] == "SOURCE_USE_BLOCKED"


@pytest.mark.parametrize("blocking", ["concurrent_save", "pause", "cancel"])
async def test_in_progress_revision_rejects_stale_inputs_and_prior_stops(revision_world, blocking):
    world = revision_world
    proposed = await _propose_revision(world, key=f"revise-before-{blocking}")
    assert proposed["status"] == "completed" and proposed["plan_id"], await _turn_failure(
        world.agent, proposed
    )
    revision = await _plan(world, proposed["plan_id"])
    before = await _state(world)
    if blocking == "concurrent_save":
        [current_shot] = before["episodes"][1]["shots"]
        concurrent = await world.agent.client.patch(
            f"{world.project_path}/shots/{current_shot[0]}/design",
            headers=world.agent.headers,
            json={
                "expected_version": current_shot[1],
                "image_prompt": "Owner's later unrelated save",
            },
        )
        assert concurrent.status_code == 200 and concurrent.json()["version"] > current_shot[1], (
            concurrent.text
        )
        after_save = await _state(world)
        rejected = await _apply(world, revision, continue_after_apply=True)
        assert rejected.status_code in {200, 409, 422}, rejected.text
        if rejected.status_code == 200:
            assert revision["decision_ref"] not in rejected.json()["accepted"], rejected.text
        assert (await _goal(world))["current_plan_id"] == world.original_plan["id"]
        assert await _state(world) == after_save
    else:
        applied = await _apply(world, revision, continue_after_apply=True)
        assert applied.status_code == 200 and applied.json()["accepted"] == [
            revision["decision_ref"]
        ], applied.text
        running = await _goal(world)
        stopped = await _command(world, blocking)
        assert stopped["control_epoch"] > running["control_epoch"]
        flows = await _flows(world, revision["id"])
        await director.execute_business_flow({}, str(flows[STORY_FLOW_KEY]))
        assert _receipt(await _steps(world, revision["id"]), STORY_FLOW_KEY, "apply_story") is None
        assert await _state(world) == before
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]


@pytest.mark.parametrize("revision_world", ["unknown"], indirect=True)
async def test_in_progress_revision_keeps_unknown_provider_slot_without_another_create(
    revision_world,
):
    world = revision_world
    before = await _state(world)
    original_video = next(item for item in before["media"] if item[2] == "video.generate")
    assert original_video[3] == "unknown_submission" and original_video[4] is None
    flow_key = film_media_key(1, "video")
    flow_id = (await _flows(world, world.original_plan["id"]))[flow_key]
    await director.execute_business_flow({}, str(flow_id))

    async def ask_why_waiting(request):
        body = json.loads(request.content)
        assert "project_delivery_plan_propose" not in {
            item["function"]["name"] for item in body["tools"]
        }
        if body["messages"][-1]["role"] != "tool":
            return _chat_tool(
                request, "goal_execution_get", {"master_run_id": str(world.original_goal)},
            )
        receipt = json.loads(body["messages"][-1]["content"])
        assert receipt["ok"], receipt
        active = next(item for item in receipt["data"]["items"] if "current_blocker" in item)
        assert active["plan_id"] == world.original_plan["id"]
        assert active["episode_number"] == 1 and active["generation_key"] == "video"
        blocker = active["current_blocker"]
        assert blocker["next_step"] == "check_original_submission_do_not_resubmit"
        assert blocker["original_node_run_id"] == str(original_video[1])
        return _chat_text(
            request, "Episode 1 is waiting for verification of the original video task.",
        )

    world.agent.chat.handle = ask_why_waiting
    accepted = await _accept(world.agent, world.thread, {
        "content": "Why is the current video waiting?", "request_key": "read-original-unknown",
        "intent": "continue_goal", "purpose": "discussion",
        "master_run_id": str(world.original_goal),
    })
    inspected = (await _settle(world.agent, world.thread, accepted))["turn"]
    assert inspected["status"] == "completed", await _turn_failure(world.agent, inspected)
    assert inspected["plan_id"] is None and inspected["proposal_ids"] == []
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        node = await db.get(NodeRun, original_video[1])
        assert node.status == "failed" and node.finished_at is not None
        failure = node.finished_at.isoformat()
    refused = await world.agent.client.post(
        f"/api/v1/maintenance/media-node-runs/{original_video[1]}/replay",
        headers=world.agent.headers,
        json={"project_id": str(world.agent.project_id), "expected_failed_at": failure},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["details"]["code"] == "RECOVERY_NOT_RESUMABLE"
    proposed = await _propose_revision(world, key="revise-occupied-slot")
    assert not proposed["plan_id"], await _turn_failure(world.agent, proposed)
    captured = world.agent.captured_failures
    assert any(
        cause["code"] == "COMPLETE_FILM_GENERATION_SLOT_OCCUPIED"
        for item in captured
        for cause in item.get("causes", [])
    ), await _turn_failure(world.agent, proposed)
    assert (await _goal(world))["current_plan_id"] == world.original_plan["id"]
    assert await _state(world) == before
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]


@pytest.mark.parametrize("revision_world", ["late"], indirect=True)
async def test_download_recovery_wakes_original_film_without_another_create(
    revision_world, monkeypatch,
):
    world = revision_world
    plan_id = world.original_plan["id"]
    flow_key = film_media_key(1, "video")
    flow_id = (await _flows(world, plan_id))[flow_key]
    original = next(item for item in (await _state(world))["media"] if item[2] == "video.generate")
    operation_id, node_id, _, _, handle, *_ = original
    assert handle is not None
    world.media.complete_old = True
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        node = await db.get(NodeRun, node_id)
        node.next_attempt_at = datetime.now(UTC)
        await db.commit()
    with monkeypatch.context() as failure:
        async def lost_download(**_kwargs):
            raise httpx.ReadTimeout("synthetic download timeout")

        failure.setattr(media_io, "_download_provider_media", lost_download)
        result = await jobs.execute_node_run({}, str(node_id))
    assert result["status"] == "failed", result
    await director.execute_business_flow({}, str(flow_id))
    waiting = await _plan(world, plan_id)
    step = next(
        item for item in waiting["complete_film"]["episodes"][0]["steps"]
        if item["key"] == "adopt_media" and item["generation_key"] == "video"
    )
    assert step["wait_reason"] == "PROVIDER_MEDIA_DOWNLOAD_FAILED"
    recovery = step["receipt"]["download_recovery"]
    assert recovery["node_run_id"] == str(node_id)
    assert not step["retryable"]
    rejected = await world.agent.client.post(
        f"/api/v1/maintenance/media-node-runs/{node_id}/replay",
        headers=world.agent.headers,
        json={"project_id": str(uuid4()), "expected_failed_at": recovery["failed_at"]},
    )
    assert rejected.status_code == 404
    resumed = await world.agent.client.post(
        f"/api/v1/maintenance/media-node-runs/{node_id}/replay",
        headers=world.agent.headers,
        json={
            "project_id": str(world.agent.project_id),
            "expected_failed_at": recovery["failed_at"],
        },
    )
    assert resumed.status_code == 200 and resumed.json()["applied"], resumed.text
    duplicate = await world.agent.client.post(
        f"/api/v1/maintenance/media-node-runs/{node_id}/replay",
        headers=world.agent.headers,
        json={
            "project_id": str(world.agent.project_id),
            "expected_failed_at": recovery["failed_at"],
        },
    )
    assert duplicate.status_code == 200 and duplicate.json()["applied"] is False, duplicate.text
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        generations = list(await db.scalars(select(
            OutboxEvent.payload["dispatch_generation"].as_string(),
        ).where(
            OutboxEvent.project_id == world.agent.project_id,
            OutboxEvent.topic == "node_run.enqueue",
            OutboxEvent.payload["node_run_id"].as_string() == str(node_id),
        )))
        assert sum(":recovery-" in value for value in generations) == 1
        assert any(":recovery-" not in value for value in generations)
    result = await jobs.execute_node_run({}, str(node_id))
    assert result["status"] == "completed", result
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        event_id = await db.scalar(select(EventLog.event_id).where(
            EventLog.project_id == world.agent.project_id,
            EventLog.event_type == "film_candidate_changed",
            EventLog.payload["notice"]["node_run_id"].as_string() == str(node_id),
        ).order_by(EventLog.id.desc()).limit(1))
        assert event_id is not None
        inbox_id = await receive_production_event(db, project_id=world.agent.project_id,
                                                  event_id=event_id)
        await db.commit()
    assert await process_director_wakeup(
        world.agent.factory, inbox_id=inbox_id, production_read_factory=ProductionFacts,
    )
    async with world.agent.factory() as db:
        ready = await list_pending_business_flow_scopes(db, limit=50)
        assert flow_id in {identity for identity, _ in ready}

    async def delivered(steps):
        return _receipt(steps, film_episode_key(1), "deliver") is not None

    steps = await _drain(world, plan_id, {flow_key, film_episode_key(1)}, delivered)
    adopted = _receipt(steps, flow_key, "adopt_media")
    assert adopted is not None and adopted["node_run_id"] == str(node_id)
    current = next(item for item in (await _state(world))["media"] if item[0] == operation_id)
    assert current[1] == node_id and current[4] == handle
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]


@pytest.mark.parametrize("revision_world", ["late"], indirect=True)
async def test_in_progress_late_video_observes_original_operation_without_formal_adoption(
    revision_world,
):
    world = revision_world
    before = await _state(world)
    original = next(item for item in before["media"] if item[2] == "video.generate")
    assert original[3] in {"submitted", "running"} and original[4]
    assert before["episodes"][1]["shots"][0][8] is None
    stop = await _command(world, "cancel")
    assert stop["desired_state"] == "cancel"
    world.media.complete_old = True
    node = None
    for _ in range(120):
        with suppress(Retry):
            await jobs.execute_node_run({}, str(original[1]))
        async with world.agent.factory() as db:
            await _agent_scope(world.agent, db)
            node = await db.get(NodeRun, original[1])
            if node.status == "completed_after_cancel":
                break
        await asyncio.sleep(0.25)
    assert (
        node is not None
        and node.status == "completed_after_cancel"
        and node.result_artifact_id is not None
    )
    async with world.agent.factory() as db:
        await _agent_scope(world.agent, db)
        artifact = await db.get(Artifact, node.result_artifact_id)
        graph_node = await db.get(GraphNode, node.graph_node_id)
        operation = await db.get(ProviderOperation, original[0])
        assert artifact is not None and artifact.produced_by_run_id == node.id
        assert graph_node is not None and graph_node.latest_successful_run_id is None
        assert operation is not None and operation.status == "succeeded"
        assert operation.cancel_requested_at is not None
        assert operation.response_summary["cancel_result_status"] == "unsupported"
    old_flows = await _flows(world, world.original_plan["id"])
    await director.execute_business_flow({}, str(old_flows[film_media_key(1, "video")]))
    assert (
        _receipt(
            await _steps(world, world.original_plan["id"]),
            film_media_key(1, "video"),
            "adopt_media",
        )
        is None
    )
    final = await _state(world)
    late = next(item for item in final["media"] if item[2] == "video.generate")
    assert late[:3] == original[:3] and late[4:] == original[4:]
    assert final["episodes"][1]["shots"][0][8] is None
    assert final["episodes"][2] == before["episodes"][2]
    assert set(world.media.polls) == {original[4]}
    assert [item["kind"] for item in world.media.media_calls] == ["image", "video"]
