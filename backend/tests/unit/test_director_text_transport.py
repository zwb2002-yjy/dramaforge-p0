"""R2a real structured text bridge and DirectorTurn evidence."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.models import Episode, Scene, Shot
from app.config import Settings
from app.director.invocation_models import DirectorInvocation
from app.director.suggestion import ShotDirectorSuggestionRequest, ShotDirectorSuggestionService
from app.director.text_admission import resolve_agent_text_model
from app.director.text_transport import DirectorTextRuntimeAdapter
from app.director.turn_models import DirectorTurn
from app.execution.models import Artifact, NodeRun
from app.providers.contracts.common import ExecutionContext, GenerationStatus
from app.providers.contracts.text import TextGenerateRequest, TextMessage
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.resolver import ModelBindingResolver
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry
from app.providers.text_model import CapabilityTextModel
from app.shared.base import Base
from app.shared.errors import ConflictError, ValidationAppError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.fixtures.director_text import text_adapter

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]
MODEL_ID = "litellm/controlled-storyboard"
pytestmark = pytest.mark.usefixtures("configured_director_runtime")


@pytest.mark.asyncio
async def test_text_model_port_runs_without_business_session_and_preserves_unknown_submission():
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert json.loads(request.content)["model"] == "controlled-storyboard"
        raise httpx.ReadTimeout("Response lost after sending", request=request)

    port = CapabilityTextModel(_registry(handler), model_id=MODEL_ID)
    result = await port.generate(
        request=TextGenerateRequest(
            messages=[TextMessage(role="user", content="Return a structured suggestion")]
        ),
        model_id=MODEL_ID,
        context=ExecutionContext(
            trace_id="turn", operation_id="invocation:primary", idempotency_key="invocation:primary"
        ),
    )
    assert result.status == GenerationStatus.SUBMIT_UNKNOWN
    assert len(calls) == 1


async def test_resolved_text_binding_carries_only_selected_facts_and_cannot_switch_models(
    session: AsyncSession,
) -> None:
    _user, project, _scene, _shot, _second = await _seed(session)
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "Bound output"}}],
        })

    registry = _registry(handler)
    selected = registry.get(MODEL_ID)
    connection, credential = str(uuid4()), str(uuid4())
    selected.manifest.metadata.update(
        connection_revision_id=connection, credential_revision_id=credential,
        private_fixture="not-a-binding-fact",
    )
    sibling = litellm_logical_manifest("other-model")
    registry.register(sibling, LiteLLMModelAdapter(
        sibling, settings=Settings(
            litellm_gateway_url="https://gateway.invalid", litellm_api_key="fixture",
        ), transport=httpx.MockTransport(handler),
    ))
    facts, port = await ModelBindingResolver(session, registry=registry).resolve_text(
        workspace_id=project.workspace_id, project_id=project.id,
        slot=ModelSlot.PLANNING_STORYBOARD,
    )
    assert facts.model_id == MODEL_ID
    assert facts.profile_id is not None and facts.profile_version == 7
    assert facts.metadata["connection_revision_id"] == connection
    assert facts.metadata["credential_revision_id"] == credential
    assert "private_fixture" not in facts.metadata
    request = TextGenerateRequest(messages=[TextMessage(role="user", content="Bound input")])
    context = ExecutionContext(trace_id="t", operation_id="op", idempotency_key="op")

    with pytest.raises(ValidationAppError) as refused:
        await port.generate(request=request, model_id=sibling.id, context=context)
    assert refused.value.details == {
        "code": "DIRECTOR_AGENT_MODEL_STALE", "generation_submitted": False,
    }
    assert calls == []
    result = await port.generate(request=request, model_id=facts.model_id, context=context)
    assert result.status == GenerationStatus.SUCCEEDED
    assert calls == ["controlled-storyboard"]


async def test_agent_binding_uses_the_same_projection_and_requires_the_tools_contract(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _user, project, *_ = await _seed(session)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("Resolving an Agent model never dispatches")

    registry = _registry(handler)
    selected = registry.get(MODEL_ID)
    ids = {"connection_revision_id": str(uuid4()), "credential_revision_id": str(uuid4())}
    selected.manifest.metadata.update(
        ids, text_capabilities={"tool_calling": True, "tool_results": True},
    )
    profile = await session.scalar(select(ProductionModelProfile).where(
        ProductionModelProfile.project_id == project.id,
    ))
    assert profile is not None
    profile.bindings = {
        **profile.bindings,
        str(ModelSlot.PLANNING_SCRIPT): profile.bindings[str(ModelSlot.PLANNING_STORYBOARD)],
    }
    await session.flush()

    async def use_fixture(actual_session: AsyncSession, *, workspace_id, base_registry):
        assert actual_session is session and workspace_id == project.workspace_id
        return registry

    monkeypatch.setattr(
        "app.providers.litellm_gateway.workspace_registry.workspace_model_registry", use_fixture,
    )
    admitted = await resolve_agent_text_model(session, project=project)
    assert admitted.model_id == MODEL_ID
    assert admitted.resolution["profile_id"] == str(profile.id)
    assert admitted.resolution["profile_version"] == 7
    assert {key: admitted.resolution[key] for key in ids} == ids
    assert admitted.resolution["text_capabilities"] == {"tool_calling": True, "tool_results": True}

    selected.manifest.metadata["text_capabilities"]["tool_results"] = False
    with pytest.raises(ValidationAppError) as refused:
        await resolve_agent_text_model(session, project=project)
    assert refused.value.details["code"] == "DIRECTOR_AGENT_TOOLS_UNAVAILABLE"
    assert admitted.resolution["text_capabilities"]["tool_results"] is True
    assert calls == []


@pytest.mark.parametrize("changed", ["connection_revision_id", "credential_revision_id"])
async def test_structured_send_rereads_binding_under_source_fence(
    session: AsyncSession, changed: str,
) -> None:
    user, project, scene, shot, _second = await _seed(session)
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("Changed source binding must not send any requests")

    original, rotated = _registry(handler), _registry(handler)
    identity = {"connection_revision_id": str(uuid4()), "credential_revision_id": str(uuid4())}
    original.get(MODEL_ID).manifest.metadata.update(identity)
    rotated.get(MODEL_ID).manifest.metadata.update({**identity, changed: str(uuid4())})
    choices = iter([original, rotated])

    def resolver_factory(actual_session: AsyncSession) -> ModelBindingResolver:
        assert actual_session is session
        return ModelBindingResolver(actual_session, registry=next(choices))

    service = ShotDirectorSuggestionService(
        session, text_transport=DirectorTextRuntimeAdapter(
            session, model_resolver_factory=resolver_factory,
        ),
    )
    with pytest.raises(ValidationAppError) as refused:
        await service.suggest(
            project_id=project.id,
            actor=user, request=_request(scene, shot, key="shot-turn:changed-binding"),
        )
    assert refused.value.details["code"] == "SOURCE_USE_TEXT_BINDING_CHANGED"
    assert calls == []
    assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0


async def _seed(
    session: AsyncSession, *, allow_external_cloud: bool = True,
) -> tuple[User, Project, Scene, Shot, Shot]:
    user = User(
        email=f"director-text-{uuid4().hex}@example.com",
        display_name="Director Text Owner",
        password_hash="x",
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name="Text Director Project",
        aspect_ratio="16:9",
        target_platform="general",
        style_bible={"tone": "restrained"},
        budget_limit=Decimal("0"),
        budget_currency="USD",
        allow_external_cloud=allow_external_cloud,
        provider_dispatch_frozen=False,
        version=3,
    )
    session.add(project)
    await session.flush()
    from app.access.models import ProjectCreativeProfile

    session.add(
        ProjectCreativeProfile(project_id=project.id, start_type="FREE")
    )
    await session.flush()
    episode = Episode(project_id=project.id, episode_number=1, title="E1", synopsis="")
    session.add(episode)
    await session.flush()
    scene = Scene(
        episode_id=episode.id,
        scene_number=1,
        location_name="Rain station",
        time_of_day="night",
        synopsis="A farewell under rain",
        design_state={"palette": "cold blue"},
        version=2,
    )
    session.add(scene)
    await session.flush()
    shots: list[Shot] = []
    for number, visual, move in (
        (1, "Lin waits under the station clock", "static"),
        (2, "The train leaves as Lin lowers her hand", "tracking_out"),
    ):
        shot = Shot(
            project_id=project.id,
            scene_id=scene.id,
            shot_number=number,
            shot_type="medium" if number == 1 else "wide",
            camera_move=move,
            visual_description=visual,
            dialogue="Do not wait." if number == 1 else "",
            duration_seconds=Decimal("4"),
            status="draft",
            sort_order=number,
            director_state={"action": {"description": visual}},
            image_prompt=f"image {number}",
            video_prompt=f"video {number}",
            version=4 + number,
        )
        session.add(shot)
        shots.append(shot)
    await session.flush()
    profile = ProductionModelProfile(
        workspace_id=workspace.id,
        project_id=project.id,
        name="Text profile",
        version=7,
        is_default=False,
        bindings={
            str(ModelSlot.PLANNING_STORYBOARD): {
                "model_id": MODEL_ID,
                "native_options": {},
                "enabled": True,
            }
        },
        created_by=user.id,
        updated_by=user.id,
    )
    session.add(profile)
    await session.commit()
    return user, project, scene, shots[0], shots[1]


def _registry(handler: Handler, *, configured: bool = True) -> ModelRegistry:
    settings = Settings(
        app_env="development",
        litellm_gateway_url="https://gateway.example" if configured else "",
        litellm_api_key="gateway-key" if configured else "",
    )
    manifest = litellm_logical_manifest("controlled-storyboard")
    adapter = LiteLLMModelAdapter(
        manifest,
        settings=settings,
        transport=httpx.MockTransport(handler),
    )
    registry = ModelRegistry()
    registry.register(manifest, adapter)
    return registry


@pytest.mark.parametrize("outcome", [
    "limit", "success", "repair", "DIRECTOR_TOKEN_COUNTER_UNVERIFIED",
    "DIRECTOR_MODEL_CONTEXT_UNKNOWN", "DIRECTOR_TOKEN_CONTENT_UNSUPPORTED",
    "DIRECTOR_CONTEXT_CONTRACT_STALE", "DIRECTOR_TOKEN_COUNT_UNAVAILABLE",
])
async def test_structured_window_preflight_counts_each_actual_request_before_submission(
    session, monkeypatch, outcome,
):
    from app.director import text_transport as transport_module
    from app.providers.contracts.text import text_request_hash
    from tests.unit.test_litellm_text_bridge import strict_text_budget

    user, project, scene, shot, _other = await _seed(session)
    restore = transport_module.select_access_scope
    scopes = []

    async def restore_scope(scoped_session, **scope):
        scopes.append(scope)
        assert scope == {
            "user_id": user.id, "workspace_id": project.workspace_id, "project_id": project.id,
        }
        return await restore(scoped_session, **scope)

    monkeypatch.setattr(transport_module, "select_access_scope", restore_scope)
    budget = strict_text_budget()
    failure_code = (
        "DIRECTOR_TOKEN_CONTEXT_LIMIT" if outcome == "limit"
        else outcome if outcome.startswith("DIRECTOR_") else None
    )
    counted = []
    generated = []

    async def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("context-check"):
            assert not session.in_transaction()
            counted.append(body)
            assert body["response_format"]["type"] == "json_schema"
            assert await session.scalar(select(func.count()).select_from(DirectorInvocation).where(
                DirectorInvocation.status == "submission_started",
            )) == 0
            if failure_code:
                return httpx.Response(422, json={"detail": {
                    "code": failure_code, "generation_submitted": False,
                }})
            return httpx.Response(200, json={
                "counting_mode": "exact", "contract_hash": budget.fingerprint(),
                "request_hash": text_request_hash(body["model"], body), "input_tokens": 200,
                "reserved_output_tokens": 4096, "context_window_tokens": 16384,
                "counter_version": budget.counter_version, "proof": f"proof-{len(counted)}",
            })
        assert not session.in_transaction()
        generated.append(body)
        assert body["metadata"]["dramaforge_context_budget"] == f"proof-{len(counted)}"
        assert text_request_hash(body["model"], body) == text_request_hash(
            counted[-1]["model"], counted[-1],
        )
        text = (
            "not json" if outcome == "repair" and len(generated) == 1
            else json.dumps(_valid_candidate(request))
        )
        return httpx.Response(200, json={
            "choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 200},
        })

    registry = _registry(handler)
    registry.get(MODEL_ID).manifest.metadata["text_context_budget"] = budget.model_dump(mode="json")
    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=registry),
    )
    request = _request(scene, shot, key="strict-structured")
    if failure_code:
        with pytest.raises(ValidationAppError) as failure:
            await service.suggest(project_id=project.id, actor=user, request=request)
        assert failure.value.details["code"] == failure_code
        assert failure.value.details["generation_submitted"] is False
        assert len(counted) == 1 and not generated
        assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0
        [turn] = list(await session.scalars(select(DirectorTurn)))
        assert turn.transport_status != "unknown_submission"
    else:
        await service.suggest(project_id=project.id, actor=user, request=request)
        assert len(counted) == len(generated) == (2 if outcome == "repair" else 1)
        if outcome == "repair":
            assert counted[0]["messages"] != counted[1]["messages"]
        saved = list(await session.scalars(select(DirectorInvocation)))
        assert all(row.request_snapshot["context_budget"]["input_tokens"] == 200 for row in saved)
        assert all("proof" not in row.request_snapshot["context_budget"] for row in saved)
        await service.suggest(project_id=project.id, actor=user, request=request)
        assert len(counted) == len(generated) == (2 if outcome == "repair" else 1)
    assert scopes


def _request(scene: Scene, shot: Shot, *, key: str, instruction: str = "更克制"):
    return ShotDirectorSuggestionRequest(
        scene_id=scene.id,
        shot_id=shot.id,
        expected_shot_version=shot.version,
        user_instruction=instruction,
        request_key=key,
    )


def _valid_candidate(request: httpx.Request) -> dict[str, object]:
    body = json.loads(request.content)
    prompt = json.loads(body["messages"][-1]["content"])
    context = prompt.get("context") or prompt.get("original_context")
    shot = context["context"]["shot"]
    visual = shot["visual_description"]
    # Version is frozen outside the display context as an input version.
    version = context["input_versions"]["shot"]
    return {
        "base_shot_version": version,
        "suggested_image_prompt": f"model image: {visual}",
        "suggested_video_prompt": f"model video: {visual}",
        "suggested_director_state": shot["director_state"],
        "change_summary": f"针对当前镜头调整：{visual}",
    }


@pytest.mark.asyncio
async def test_missing_checkpoint_rejects_before_text_call_or_turn_write(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config import clear_settings_cache

    user, project, scene, shot, _ = await _seed(session)
    monkeypatch.setenv("DATABASE_URL", "")
    clear_settings_cache()
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}]}
        )

    transport = text_adapter(session, registry=_registry(handler))
    with pytest.raises(ConflictError) as exc:
        await ShotDirectorSuggestionService(session, text_transport=transport).suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key="missing-checkpoint"),
        )
    assert exc.value.details["code"] == "DIRECTOR_CHECKPOINT_NOT_CONFIGURED"
    assert calls == []
    assert await session.scalar(select(func.count()).select_from(DirectorTurn)) == 0
    assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0


@pytest.mark.asyncio
async def test_same_model_uses_distinct_shot_context_and_persists_exact_evidence(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.director import story_text_sources

    user, project, scene, first_shot, second_shot = await _seed(session)
    calls: list[httpx.Request] = []
    checked_members = []
    original_reader = story_text_sources.read_formal_story_refs

    async def observe_reads(*args, **kwargs):
        checked_members.append({(member.kind, member.id) for member in kwargs["members"]})
        return await original_reader(*args, **kwargs)

    monkeypatch.setattr(story_text_sources, "read_formal_story_refs", observe_reads)

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        candidate = _valid_candidate(request)
        return httpx.Response(
            200,
            headers={
                "x-litellm-response-cost": "0.00420000",
                "x-litellm-call-id": f"call-{len(calls)}",
                "x-litellm-model-name": "upstream/director-v1",
            },
            json={
                "choices": [{"message": {"content": json.dumps(candidate)}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                "model": "controlled-storyboard",
            },
        )

    text_transport = text_adapter(session, registry=_registry(handler))
    service = ShotDirectorSuggestionService(session, text_transport=text_transport)
    first = await service.suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, first_shot, key="shot-turn:first"),
    )
    second = await service.suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, second_shot, key="shot-turn:second"),
    )

    assert len(calls) == 2
    assert checked_members == [
        {("scene", scene.id), ("shot", first_shot.id)},
        {("scene", scene.id), ("shot", second_shot.id)},
    ]
    assert first_shot.visual_description in first.suggested_video_prompt
    assert second_shot.visual_description in second.suggested_video_prompt
    assert first.director_evidence is not None
    assert second.director_evidence is not None
    assert first.director_evidence.model_id == MODEL_ID
    assert first.director_evidence.actual_model == "upstream/director-v1"
    assert first.director_evidence.model_binding_ref.endswith(f"@7:{ModelSlot.PLANNING_STORYBOARD}")
    assert first.director_evidence.context_hash != second.director_evidence.context_hash
    assert first.director_evidence.output_hash != second.director_evidence.output_hash
    assert first.director_evidence.reported_cost == "0.00420000"
    assert first.director_evidence.cost_status == "reported"

    turns = list(
        (await session.execute(select(DirectorTurn).order_by(DirectorTurn.request_key))).scalars()
    )
    assert len(turns) == 2
    assert {turn.status for turn in turns} == {"awaiting_user"}
    assert {turn.transport_record_id for turn in turns} == {"call-1", "call-2"}
    assert all(turn.token_usage == {"prompt_tokens": 20, "completion_tokens": 10} for turn in turns)
    assert all(turn.provider_cost == Decimal("0.00420000") for turn in turns)
    invocations = list((await session.execute(select(DirectorInvocation))).scalars())
    assert len(invocations) == 2
    assert {invocation.status for invocation in invocations} == {"completed"}
    assert all(
        invocation.request_snapshot["source_basis"]["origins"] == [] for invocation in invocations
    )
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0
    assert await session.scalar(select(func.count()).select_from(Artifact)) == 0
    stored_shots = list((await session.execute(select(Shot).order_by(Shot.shot_number))).scalars())
    assert [shot.version for shot in stored_shots] == [5, 6]
    assert [shot.formal_video_artifact_id for shot in stored_shots] == [None, None]


@pytest.mark.asyncio
async def test_proxy_response_alias_is_not_reported_as_actual_model_when_header_is_missing(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _ = await _seed(session)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={
            "model": "controlled-storyboard",
            "choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}],
            "usage": {"total_tokens": 10},
        })

    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(scene, shot, key="missing-upstream-header")
    first = await service.suggest(project_id=project.id, actor=user, request=request)
    replay = await service.suggest(project_id=project.id, actor=user, request=request)
    assert len(calls) == 1
    assert first.director_evidence is not None and replay.director_evidence is not None
    assert first.director_evidence.actual_model is None
    assert replay.director_evidence.actual_model is None
    assert first.director_evidence.model_id == MODEL_ID
    invocation = await session.scalar(select(DirectorInvocation))
    assert invocation is not None and invocation.response_summary["litellm_model_name"] is None


@pytest.mark.asyncio
async def test_request_key_replays_stored_result_without_second_model_call(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}],
                "usage": {},
                "model": "controlled-storyboard",
            },
        )

    service = ShotDirectorSuggestionService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(scene, shot, key="shot-turn:idempotent")
    first = await service.suggest(project_id=project.id, actor=user, request=request)
    second = await service.suggest(project_id=project.id, actor=user, request=request)
    assert calls == 1
    assert first.director_evidence is not None
    assert second.director_evidence is not None
    assert first.director_evidence.turn_id == second.director_evidence.turn_id
    assert second.director_evidence.cost_status == "unknown"
    assert second.director_evidence.reported_cost is None


@pytest.mark.asyncio
async def test_completed_invocation_recovers_interrupted_turn_without_second_model_call(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            headers={
                "x-litellm-response-cost": "0.00420000",
                "x-litellm-call-id": "durable-call",
                "x-litellm-model-name": "upstream/director-v1",
            },
            json={
                "choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}],
                "usage": {"total_tokens": 30},
                "model": "controlled-storyboard",
            },
        )

    service = ShotDirectorSuggestionService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(scene, shot, key="shot-turn:journal-recovery")
    first = await service.suggest(project_id=project.id, actor=user, request=request)
    assert first.director_evidence is not None
    turn_id = first.director_evidence.turn_id

    await session.execute(
        update(DirectorTurn)
        .where(DirectorTurn.id == turn_id)
        .values(
            status="thinking",
            transport_status="prepared",
            transport_record_id=None,
            response_summary={},
            token_usage={},
            provider_cost=None,
            cost_status="unknown",
            output_hash=None,
            output_snapshot={},
            wait_reason="text_model",
            revision=DirectorTurn.revision + 1,
        )
    )
    await session.commit()

    recovered = await service.suggest(project_id=project.id, actor=user, request=request)
    assert calls == 1
    assert recovered.suggested_video_prompt == first.suggested_video_prompt
    assert recovered.director_evidence is not None
    assert recovered.director_evidence.turn_id == turn_id
    assert recovered.director_evidence.reported_cost == "0.00420000"
    restored = await session.get(DirectorTurn, turn_id)
    assert restored is not None
    assert restored.status == "awaiting_user"
    assert restored.transport_record_id == "durable-call"


@pytest.mark.asyncio
async def test_schema_repair_is_same_model_and_bounded_to_one_attempt(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)
    calls: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        content = "not-json" if len(calls) == 1 else json.dumps(_valid_candidate(request))
        return httpx.Response(
            200,
            headers={"x-litellm-response-cost": "0.001"},
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"total_tokens": 3},
                "model": "controlled-storyboard",
            },
        )

    result = await ShotDirectorSuggestionService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    ).suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, shot, key="shot-turn:repair"),
    )
    assert len(calls) == 2
    assert {call["model"] for call in calls} == {"controlled-storyboard"}
    assert result.director_evidence is not None
    assert result.director_evidence.schema_repair_count == 1
    assert result.director_evidence.token_usage == {"total_tokens": 6}
    assert result.director_evidence.reported_cost == "0.002"
    invocations = list(
        (
            await session.execute(
                select(DirectorInvocation)
                .where(DirectorInvocation.turn_id == result.director_evidence.turn_id)
                .order_by(DirectorInvocation.created_at)
            )
        ).scalars()
    )
    assert [invocation.invocation_key for invocation in invocations] == [
        "text:primary:1",
        "text:schema_repair:1",
    ]
    assert [invocation.status for invocation in invocations] == ["failed", "completed"]


@pytest.mark.asyncio
async def test_second_invalid_or_forbidden_output_fails_without_rule_fallback(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        malicious = {
            "base_shot_version": shot.version,
            "suggested_image_prompt": "bad",
            "suggested_video_prompt": "bad",
            "suggested_director_state": {"action": {"providerRequest": {"url": "bad"}}},
            "change_summary": "bad",
        }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(malicious)}}]},
        )

    with pytest.raises(ValidationAppError) as raised:
        await ShotDirectorSuggestionService(
            session,
            text_transport=text_adapter(session, registry=_registry(handler)),
        ).suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key="shot-turn:malicious"),
        )
    assert raised.value.details["code"] == "INVALID_DIRECTOR_TEXT_OUTPUT"
    assert raised.value.details["manual_ok"] is True
    assert calls == 2
    turn = await session.scalar(
        select(DirectorTurn).where(DirectorTurn.request_key == "shot-turn:malicious")
    )
    assert turn is not None
    assert turn.status == "failed"
    assert turn.schema_repair_count == 1
    assert "Deterministic" not in str(turn.response_summary)


@pytest.mark.asyncio
async def test_unconfigured_model_fails_explicitly_and_records_failed_turn(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)

    async def must_not_call(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("unconfigured adapter must not make HTTP")

    with pytest.raises(ValidationAppError) as raised:
        await ShotDirectorSuggestionService(
            session,
            text_transport=text_adapter(
                session, registry=_registry(must_not_call, configured=False)
            ),
        ).suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key="shot-turn:unconfigured"),
        )
    assert raised.value.details["code"] == "DIRECTOR_TEXT_MODEL_UNAVAILABLE"
    assert raised.value.details["manual_ok"] is True
    turn = await session.scalar(
        select(DirectorTurn).where(DirectorTurn.request_key == "shot-turn:unconfigured")
    )
    assert turn is not None
    assert turn.status == "failed"
    assert turn.wait_reason == "model_failed"
    assert turn.cost_status == "unknown"
    assert await session.scalar(select(func.count()).select_from(NodeRun)) == 0


@pytest.mark.asyncio
async def test_reusing_request_key_for_changed_context_fails_closed(
    session: AsyncSession,
) -> None:
    user, project, scene, shot, _other = await _seed(session)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}]},
        )

    service = ShotDirectorSuggestionService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    key = "shot-turn:reused"
    await service.suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, shot, key=key, instruction="不要推进镜头"),
    )
    with pytest.raises(ConflictError) as raised:
        await service.suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key=key, instruction="改为快速推进"),
        )
    assert raised.value.details["code"] == "DIRECTOR_REQUEST_KEY_REUSED"


@pytest.mark.asyncio
async def test_shot_changed_in_another_transaction_marks_late_result_stale(tmp_path) -> None:
    database_path = tmp_path / "director-stale.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        user, project, scene, shot, _other = await _seed(session)
        calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            candidate = _valid_candidate(request)
            async with factory() as other_session:
                await other_session.execute(
                    update(Shot).where(Shot.id == shot.id).values(version=shot.version + 1)
                )
                await other_session.commit()
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(candidate)}}]},
            )

        with pytest.raises(ConflictError) as raised:
            await ShotDirectorSuggestionService(
                session,
                text_transport=text_adapter(session, registry=_registry(handler)),
            ).suggest(
                project_id=project.id,
                actor=user,
                request=_request(scene, shot, key="shot-turn:late-result"),
            )
        assert raised.value.details["code"] == "SHOT_SUGGESTION_RESULT_STALE"
        assert calls == 1
        turn = await session.scalar(
            select(DirectorTurn).where(DirectorTurn.request_key == "shot-turn:late-result")
        )
        assert turn is not None
        assert turn.status == "stale"
        assert turn.wait_reason == "context_changed"
        assert turn.transport_status == "succeeded"
        stored = await session.get(Shot, shot.id)
        assert stored is not None
        assert stored.version == 6
    await engine.dispose()


@pytest.mark.asyncio
async def test_rejected_context_new_request_key_never_calls_text_provider(session: AsyncSession):
    from app.director.turn_service import DirectorTurnService

    user, project, scene, shot, _second = await _seed(session)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}],
            },
        )

    bridge = text_adapter(session, registry=_registry(handler))
    service = ShotDirectorSuggestionService(session, text_transport=bridge)
    result = await service.suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, shot, key="rejection:one"),
    )
    turn = await session.get(DirectorTurn, result.director_evidence.turn_id)
    await DirectorTurnService(session).record_user_decision(
        project_id=project.id,
        turn_id=turn.id,
        expected_revision=turn.revision,
        decision="reject",
        accepted_operation_indices=[],
    )
    await session.commit()
    with pytest.raises(ConflictError) as rejected:
        await service.suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key="rejection:new-key"),
        )
    assert rejected.value.details["code"] == "DIRECTOR_CONTEXT_REJECTED"
    assert len(calls) == 1
    assert await session.scalar(select(func.count()).select_from(DirectorTurn)) == 1
    await service.suggest(
        project_id=project.id,
        actor=user,
        request=_request(scene, shot, key="rejection:changed", instruction="Changed goal"),
    )
    assert len(calls) == 2


async def test_prepared_text_without_invocation_requires_explicit_rebuild(session):
    from sqlalchemy import delete

    user, project, scene, shot, _ = await _seed(session)
    sent = []

    async def handler(request):
        sent.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}]}
        )

    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler))
    )
    request = _request(scene, shot, key="prepared-historical-text")
    first = await service.suggest(project_id=project.id, actor=user, request=request)
    turn_id = first.director_evidence.turn_id
    await session.execute(delete(DirectorInvocation).where(DirectorInvocation.turn_id == turn_id))
    await session.execute(
        update(DirectorTurn)
        .where(DirectorTurn.id == turn_id)
        .values(
            status="thinking", transport_status="prepared", output_hash=None, output_snapshot={}
        )
    )
    await session.commit()
    with pytest.raises(ConflictError) as error:
        await service.suggest(project_id=project.id, actor=user, request=request)
    assert error.value.details["code"] == "DIRECTOR_TEXT_REQUIRES_REVIEW"
    assert len(sent) == 1


@pytest.mark.parametrize("outcome", ["pre_send", "possible_send", "success_after_retry"])
async def test_transport_attempt_evidence_is_durable_and_separate_from_schema_repair(
    session, outcome
):
    user, project, scene, shot, _ = await _seed(session)
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        if outcome == "pre_send" or (outcome == "success_after_retry" and calls == 1):
            raise httpx.ConnectError("synthetic pre-send", request=request)
        if outcome == "possible_send":
            raise httpx.ReadTimeout("synthetic response loss", request=request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(_valid_candidate(request))}}]}
        )

    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler))
    )
    request = _request(scene, shot, key="transport-evidence:" + outcome)
    if outcome == "success_after_retry":
        await service.suggest(project_id=project.id, actor=user, request=request)
    else:
        with pytest.raises(ValidationAppError):
            await service.suggest(project_id=project.id, actor=user, request=request)
    invocation = (await session.scalars(select(DirectorInvocation))).one()
    expected = 1 if outcome == "possible_send" else 2
    assert calls == expected
    assert invocation.response_summary["df_proxy_transport_attempts"] == expected
    assert (
        invocation.response_summary["df_proxy_failure_phase"]
        == {
            "pre_send": "df_proxy_pre_send",
            "possible_send": "df_proxy_possible_send",
            "success_after_retry": None,
        }[outcome]
    )
    assert invocation.invocation_key == "text:primary:1"
    if outcome == "success_after_retry":
        await service.suggest(project_id=project.id, actor=user, request=request)
    else:
        await _assert_stored_failure(service, project, user, request)
    assert calls == expected


async def _assert_stored_failure(service, project, user, request):
    with pytest.raises(ConflictError) as error:
        await service.suggest(project_id=project.id, actor=user, request=request)
    assert error.value.details["code"] == "DIRECTOR_TURN_NOT_REUSABLE"


async def test_unknown_schema_repair_keeps_exact_invocation_and_never_replays(session):
    user, project, scene, shot, _ = await _seed(session)
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "invalid-output-" * 2000}}],
                },
            )
        repair = json.loads(calls[-1]["messages"][-1]["content"])
        assert len(repair["invalid_output"]) <= 20000
        assert len(repair["validation_error"]) <= 4000
        raise httpx.ReadTimeout("synthetic repair response loss", request=request)

    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler))
    )
    request = _request(scene, shot, key="schema-repair:unknown")
    with pytest.raises(ValidationAppError) as unknown:
        await service.suggest(project_id=project.id, actor=user, request=request)
    assert unknown.value.details["code"] == "DIRECTOR_TEXT_CALL_UNKNOWN"
    invocations = list(
        (
            await session.scalars(
                select(DirectorInvocation).order_by(DirectorInvocation.invocation_key)
            )
        ).all()
    )
    assert [invocation.invocation_key for invocation in invocations] == [
        "text:primary:1",
        "text:schema_repair:1",
    ]
    assert invocations[1].status == "unknown_submission"
    turn = await session.get(DirectorTurn, invocations[0].turn_id)
    assert turn.schema_repair_count == 1
    await _assert_stored_failure(service, project, user, request)
    assert len(calls) == 2


async def test_cancelled_structured_network_call_keeps_durable_unknown_identity(session):
    user, project, scene, shot, _ = await _seed(session)
    calls = []

    async def handler(request):
        assert not session.in_transaction()
        calls.append(request)
        raise asyncio.CancelledError

    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(scene, shot, key="structured-cancelled-network")
    with pytest.raises(asyncio.CancelledError):
        await service.suggest(project_id=project.id, actor=user, request=request)
    invocation = (await session.scalars(select(DirectorInvocation))).one()
    identity = invocation.id
    assert invocation.status == "unknown_submission" and len(calls) == 1
    with pytest.raises(ValidationAppError) as unknown:
        await service.suggest(project_id=project.id, actor=user, request=request)
    assert unknown.value.details["code"] == "DIRECTOR_TEXT_CALL_UNKNOWN"
    saved = (await session.scalars(select(DirectorInvocation))).one()
    assert saved.id == identity and saved.status == "unknown_submission"
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,code", [
    ("allowlisted", "EGRESS_DESTINATION_REQUIRED"),
    ("local_only", "EGRESS_LOCAL_ONLY"),
    ("current", "EGRESS_EXTERNAL_CLOUD_DISABLED"),
])
async def test_egress_policy_refusal_sends_zero_requests(session: AsyncSession, mode, code) -> None:
    user, project, scene, shot, _second = await _seed(session, allow_external_cloud=False)
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        calls.append(request)
        raise AssertionError("a refused policy must not reach the provider")

    destination = ProviderDestinationRevision(
        workspace_id=project.workspace_id,
        binding_ref=str(uuid4()),
        revision=1,
        origin_expected_revision=0,
        upstream_origin="http://litellm-proxy:4000",
        processing_location="local",
        purposes=["director_text"],
        declaration_hash="a" * 64,
        configuration_hash="b" * 64,
        route_manifest={"schema_version": 1},
        location_evidence={},
        created_by=user.id,
    )
    session.add(destination)
    await session.flush()
    await ProjectDataPolicy(session, actor=user, project=project).put(
        expected_revision=0,
        mode=mode,
        allowed_destination_revision_ids=[str(destination.id)] if mode == "allowlisted" else [],
        allowed_purposes=["director_text"] if mode == "allowlisted" else [],
    )
    service = ShotDirectorSuggestionService(
        session, text_transport=text_adapter(session, registry=_registry(handler)),
    )
    with pytest.raises(ValidationAppError) as refused:
        await service.suggest(
            project_id=project.id,
            actor=user,
            request=_request(scene, shot, key="shot-turn:egress"),
        )
    assert refused.value.details["code"] == code
    assert calls == []
    assert await session.scalar(select(func.count()).select_from(DirectorInvocation)) == 0
