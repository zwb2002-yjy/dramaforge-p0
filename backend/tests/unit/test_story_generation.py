"""R2b brief-to-script generation through typed Story proposals."""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from app.access.creative_direction import StoryDirectionComparison
from app.access.models import Project, ProjectCreativeProfile, User, Workspace
from app.assets.knowledge import KnowledgeService
from app.assets.models import Episode, Scene, ScriptDocument, Shot
from app.assets.source_permissions import SourcePermissions
from app.assets.source_retrieval import SourceRetrieval
from app.config import Settings
from app.director.agent_sources import AgentSourceBasis
from app.director.invocation_models import DirectorInvocation
from app.director.library_citations import LibraryReference
from app.director.proposal_models import DirectorProposal
from app.director.proposal_service import PartialApplyInput, ProposalDecision, ProposalService
from app.director.story_expression import resolve_direction_expressions, text_hash
from app.director.story_expression_read import read_applied_story_expressions
from app.director.story_generation import (
    StoryDraftCandidate,
    StoryGenerationRequest,
    StoryGenerationService,
    render_story_markdown,
)
from app.director.turn_models import DirectorTurn
from app.events.models import EventLog
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.model_profiles.orm import ProductionModelProfile
from app.providers.model_profiles.slots import ModelSlot
from app.providers.registry import ModelRegistry
from app.shared.base import Base
from app.shared.errors import ConflictError, ValidationAppError
from app.shared.story_expression import STORY_EXPRESSIONS_ITEM
from app.shared.story_provenance import (
    STORY_CONTENT_AUTHORED_EVENT,
    STORY_CONTENT_GENERATED_EVENT,
    FormalStoryReadRef,
    StoryGeneratedReceipt,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from tests.fixtures.director_text import text_adapter

MODEL_ID = "litellm/controlled-script"
pytestmark = pytest.mark.usefixtures("configured_director_runtime")


async def _seed(session: AsyncSession) -> tuple[Project, User]:
    user = User(
        email=f"story-generation-{uuid4().hex}@example.com",
        display_name="Story Generation Owner",
        password_hash="x",
    )
    session.add(user)
    await session.flush()
    workspace = Workspace(owner_user_id=user.id, name=f"W-{uuid4().hex[:8]}")
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id,
        name="Generated Story",
        aspect_ratio="9:16",
        target_platform="short_video",
        style_bible={"tone": "restrained thriller"},
        budget_limit=Decimal("0"),
        budget_currency="USD",
        allow_external_cloud=True,
        provider_dispatch_frozen=False,
        version=2,
    )
    session.add(project)
    await session.flush()
    session.add(
        ProductionModelProfile(
            workspace_id=workspace.id,
            project_id=project.id,
            name="Story model",
            version=4,
            is_default=False,
            bindings={
                str(ModelSlot.PLANNING_SCRIPT): {
                    "model_id": MODEL_ID,
                    "native_options": {},
                    "enabled": True,
                }
            },
            created_by=user.id,
            updated_by=user.id,
        )
    )
    await session.commit()
    return project, user


def _registry(handler, *, configured: bool = True) -> ModelRegistry:
    settings = Settings(
        app_env="development",
        litellm_gateway_url="https://gateway.example" if configured else "",
        litellm_api_key="gateway-key" if configured else "",
    )
    manifest = litellm_logical_manifest("controlled-script")
    registry = ModelRegistry()
    registry.register(
        manifest,
        LiteLLMModelAdapter(
            manifest,
            settings=settings,
            transport=httpx.MockTransport(handler),
        ),
    )
    return registry


def _candidate(title: str = "雨夜离站") -> dict[str, object]:
    return {
        "episode_number": 1,
        "title": title,
        "synopsis": "林墨必须在列车开走前决定是否说出真相。",
        "scenes": [
            {
                "scene_number": 1,
                "location_name": "旧车站",
                "time_of_day": "night",
                "synopsis": "雨声压住两人的告别。",
                "shots": [
                    {
                        "shot_number": 1,
                        "shot_type": "medium",
                        "visual": "林墨站在时钟下攥紧车票",
                        "dialogue": "别等我。",
                        "camera_move": "static",
                    },
                    {
                        "shot_number": 2,
                        "shot_type": "close_up",
                        "visual": "她抬眼却没有迈步",
                        "dialogue": "",
                        "camera_move": "slow_push",
                    },
                ],
            },
            {
                "scene_number": 2,
                "location_name": "月台尽头",
                "time_of_day": "night",
                "synopsis": "列车离开，真相留在原地。",
                "shots": [
                    {
                        "shot_number": 1,
                        "shot_type": "wide",
                        "visual": "列车尾灯消失在雨幕中",
                        "dialogue": "",
                        "camera_move": "tracking_out",
                    }
                ],
            },
        ],
    }


def _request(*, key: str, brief: str = "雨夜车站的克制告别短剧") -> StoryGenerationRequest:
    return StoryGenerationRequest(
        request_key=key,
        brief=brief,
        filename="generated-story.md",
    )


async def _counts(session: AsyncSession, project_id) -> dict[str, int]:
    return {
        "documents": int(
            await session.scalar(
                select(func.count(ScriptDocument.id)).where(ScriptDocument.project_id == project_id)
            )
            or 0
        ),
        "episodes": int(
            await session.scalar(
                select(func.count(Episode.id)).where(Episode.project_id == project_id)
            )
            or 0
        ),
        "scenes": int(
            await session.scalar(
                select(func.count(Scene.id))
                .select_from(Scene)
                .join(Episode, Episode.id == Scene.episode_id)
                .where(Episode.project_id == project_id)
            )
            or 0
        ),
        "shots": int(
            await session.scalar(select(func.count(Shot.id)).where(Shot.project_id == project_id))
            or 0
        ),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("uses_rejected_phrase", [False, True])
async def test_brief_generates_parser_compatible_proposal_without_canonical_writes(
    session: AsyncSession, uses_rejected_phrase: bool,
) -> None:
    project, user = await _seed(session)
    direction = "以克制对白和留白表现告别"
    session.add(
        ProjectCreativeProfile(
            project_id=project.id,
            strategy_snapshot={
                "creative_direction": direction,
                "creative_direction_comparison": {
                    "options": [
                        {"direction": direction, "reason": "动作主导", "cultural_basis": "待核实"},
                        {
                            "direction": "另一个未采用的方向",
                            "reason": "悬念主导",
                            "cultural_basis": "访谈待核实",
                        },
                    ],
                    "selected_index": 0,
                    "rejections": [{"index": 1, "forbidden_phrases": ["必去打卡"]}],
                },
                "internal_fixture": "private-strategy-fixture",
            },
        )
    )
    await session.flush()
    calls: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        prompt = json.loads(body["messages"][-1]["content"])
        assert direction in body["messages"][-1]["content"]
        assert "private-strategy-fixture" not in body["messages"][-1]["content"]
        assert "另一个未采用的方向" not in body["messages"][-1]["content"]
        assert "访谈待核实" not in body["messages"][-1]["content"]
        assert prompt["context"]["intent"]["brief"] == "雨夜车站的克制告别短剧"
        assert "必去打卡" in json.dumps(prompt, ensure_ascii=False)
        candidate = _candidate()
        if uses_rejected_phrase:
            candidate["title"] = "必去打卡的站台"
        return httpx.Response(
            200,
            headers={
                "x-litellm-call-id": "story-call-1",
                "x-litellm-model-name": "upstream/story-v1",
                "x-litellm-response-cost": "0.006",
            },
            json={
                "choices": [{"message": {"content": json.dumps(candidate)}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 70},
                "model": "controlled-script",
            },
        )

    before = await _counts(session, project.id)
    service = StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(key="story-turn:first")
    if uses_rejected_phrase:
        with pytest.raises(ValidationAppError) as blocked:
            await service.generate_proposal(project=project, actor=user, request=request)
        assert blocked.value.details["code"] == "STORY_DIRECTION_FORBIDDEN_PHRASE"
        assert await _counts(session, project.id) == before
        assert len(calls) == 1
        assert await session.scalar(
            select(DirectorProposal.id).where(DirectorProposal.project_id == project.id)
        ) is None
        return
    result = await service.generate_proposal(project=project, actor=user, request=request)
    after = await _counts(session, project.id)
    assert before == after == {"documents": 0, "episodes": 0, "scenes": 0, "shots": 0}
    assert len(calls) == 1
    assert result.draft.title == "雨夜离站"
    assert result.draft_text.startswith("# Episode 1 — 雨夜离站")
    assert "## Scene 2 — 月台尽头 / night" in result.draft_text
    assert {item.command for item in result.proposal.items} >= {
        "story.set_script_document",
        "story.upsert_episode",
        "story.upsert_scene",
        "story.upsert_shot",
    }
    assert result.evidence.model_id == MODEL_ID
    assert result.evidence.actual_model == "upstream/story-v1"
    turn = await session.get(DirectorTurn, result.turn.id)
    assert turn is not None
    assert turn.status == "awaiting_user"
    assert turn.proposal_id == result.proposal.proposal.id
    assert turn.thread_id == result.proposal.proposal.thread_id
    assert turn.transport_record_id == "story-call-1"
    assert turn.provider_cost == Decimal("0.006")
    assert turn.response_summary["source_basis"] == AgentSourceBasis().model_dump(mode="json")
    invocation = await session.scalar(select(DirectorInvocation).where(
        DirectorInvocation.turn_id == turn.id,
    ))
    assert invocation is not None
    assert invocation.request_snapshot["source_basis"] == turn.response_summary["source_basis"]
    assert invocation.request_snapshot["formal_source_reads"] == []



async def test_selected_direction_uses_fixed_source_and_real_story_apply_receipt(
    session: AsyncSession,
) -> None:
    project, actor = await _seed(session)
    session.info["selected_workspace_id"] = project.workspace_id
    cited = "虚构验收地的古桥留有石券"
    artistic = "林墨让纸灯漂向月台"
    uncertain = "旧站的改建年份未明"
    private_original = "不在模型提示中复述的原文"
    stored = await KnowledgeService(session, actor=actor).create_entry(
        workspace_id=project.workspace_id, kind="summary", title="合成古桥原始资料",
        body={"text": f"{cited}。{private_original}。"},
        allowed_uses=["research", "creation", "external_processing"],
        public_source_notes=[], source_links=[], operation="publish", request_key="expression-seed",
    )
    reader = SourceRetrieval(
        session, actor_id=actor.id, workspace_id=project.workspace_id, project_id=project.id,
    )
    [hit] = await reader.search(cited, scope="institution", audience="director")
    ref = LibraryReference.passage(hit)
    comparison = await resolve_direction_expressions(
        session, project=project, actor=actor,
        comparison=StoryDirectionComparison.model_validate({
            "options": [
                {
                    "direction": "以行动展现告别", "reason": "让人物做出选择",
                    "cultural_basis": "人审标注",
                    "expression_points": [
                        {"phrase": cited, "kind": "cited", "citation": ref.production_access()},
                        {"phrase": artistic, "kind": "artistic"},
                        {"phrase": uncertain, "kind": "uncertain"},
                    ],
                },
                {
                    "direction": "另写失物寻找", "reason": "沿物件讲述",
                    "cultural_basis": "虚构",
                    "expression_points": [{"phrase": "没有被选中的句子", "kind": "artistic"}],
                },
            ],
            "selected_index": 0,
        }),
    )
    session.add(ProjectCreativeProfile(
        project_id=project.id,
        strategy_snapshot={
            "creative_direction": comparison.options[0].direction,
            "creative_direction_comparison": comparison.model_dump(mode="json"),
        },
    ))
    await session.commit()
    draft = StoryDraftCandidate.model_validate(_candidate()).model_dump(mode="json")
    draft["scenes"][0]["shots"][0]["visual"] = f"{cited}。"
    draft["scenes"][0]["shots"][0]["dialogue"] = f"【待核实】{uncertain}。"
    draft["scenes"][0]["shots"][1]["visual"] = f"【艺术创作】{artistic}。"

    async def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        assert all(phrase in prompt for phrase in (cited, artistic, uncertain))
        assert private_original not in prompt
        assert "没有被选中的句子" not in prompt
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(draft, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 70},
        })

    service = StoryGenerationService(
        session, text_transport=DirectorTextRuntimeAdapter(session, registry=_registry(handler)),
    )
    proposed = await service.generate_proposal(
        project=project, actor=actor, request=_request(key="story-turn:expression"),
    )
    turn_basis = AgentSourceBasis.model_validate(proposed.turn.response_summary["source_basis"])
    assert turn_basis.includes_library_reference(ref)
    ordered = sorted(proposed.proposal.items, key=lambda it: int(it.payload["sort_order"]))
    bound = [item for item in ordered if STORY_EXPRESSIONS_ITEM in item.payload]
    assert len(bound) == 2
    proposal_id = proposed.proposal.proposal.id
    apply = ProposalService(session, actor=actor)
    without_document = await apply.partial_apply(
        project=project, proposal_id=proposal_id,
        apply_input=PartialApplyInput(decisions=[
            ProposalDecision(item_id=bound[0].id, decision="accepted"),
        ]),
    )
    assert without_document.failed[0]["code"] == "STORY_EXPRESSION_DOCUMENT_REQUIRED"
    assert not without_document.accepted
    decisions = PartialApplyInput(decisions=[
        ProposalDecision(item_id=item.id, decision="accepted") for item in ordered
    ])
    applied = await apply.partial_apply(
        project=project, proposal_id=proposal_id, apply_input=decisions,
    )
    assert len(applied.accepted) == len(ordered) and not applied.failed
    again = await apply.partial_apply(
        project=project, proposal_id=proposal_id, apply_input=decisions,
    )
    assert applied == again
    doc = await session.scalar(
        select(ScriptDocument).where(ScriptDocument.project_id == project.id),
    )
    assert doc is not None
    rows = await read_applied_story_expressions(session, project=project, actor=actor, document=doc)
    by_phrase = {row.phrase: row for row in rows}
    assert len(rows) == 3
    assert by_phrase[cited].citation is not None
    assert by_phrase[cited].citation.revision_id == stored.revision_id == hit.revision_id
    assert by_phrase[artistic].kind == "artistic" and by_phrase[artistic].citation is None
    assert by_phrase[uncertain].kind == "uncertain" and by_phrase[uncertain].citation is None
    receipt = await session.scalar(select(EventLog).where(
        EventLog.project_id == project.id, EventLog.event_id == by_phrase[cited].receipt_id,
        EventLog.event_type == STORY_CONTENT_GENERATED_EVENT,
    ))
    assert receipt is not None
    evidence = StoryGeneratedReceipt.model_validate(receipt.payload)
    shot = await session.get(Shot, by_phrase[cited].shot_id)
    assert shot is not None and shot.version == evidence.target.version
    assert evidence.expressions is not None
    assert (evidence.expressions.script_document_id, evidence.expressions.script_version) == (
        doc.id, doc.version,
    )
    assert any(
        item.point.phrase == cited and item.field_hash == text_hash(shot.visual_description)
        for item in evidence.expressions.evidence.points
    )
    source = SourcePermissions(session, actor)
    prior = await source.get_state("knowledge", stored.entry_id)
    await source.put_state(
        "knowledge", stored.entry_id, allow_ai=False,
        expected_permission_revision=prior.permission_revision,
    )
    after = await read_applied_story_expressions(
        session, project=project, actor=actor, document=doc,
    )
    assert len(after) == 3
    assert next(row for row in after if row.phrase == cited).citation is None
    assert await session.get(EventLog, receipt.id) is not None
    shot.version += 1
    await session.flush()
    revised = await read_applied_story_expressions(
        session, project=project, actor=actor, document=doc,
    )
    assert [row.phrase for row in revised] == [artistic]


@pytest.mark.parametrize("deny_on_repair", [False, True])
async def test_story_source_gate_fences_each_submission_marker(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, deny_on_repair: bool,
) -> None:
    project, user = await _seed(session)
    episode = Episode(
        project_id=project.id, episode_number=1, title="Recorded title",
        synopsis="Recorded synopsis",
    )
    session.add(episode)
    await session.commit()
    provider_calls: list[httpx.Request] = []
    observed_reads = []

    async def read_fixture(_session, **kwargs):
        [member] = kwargs["members"]
        assert (member.kind, member.id, member.version) == ("episode", episode.id, episode.version)
        ref = FormalStoryReadRef(
            observed=member, applied=member, derivation_event_ids=(), attempt_id=uuid4(),
            command_key="source-fixture", receipt_hash="a" * 64,
            plan_id=uuid4(), plan_revision=1, plan_hash="b" * 64,
        ) if not observed_reads else observed_reads[0]
        observed_reads.append(ref)
        return (ref,)

    async def basis_fixture(_session, **kwargs):
        return AgentSourceBasis()

    async def authorize_fixture(_session, **kwargs):
        assert kwargs["model_resolution"]["model_id"] == MODEL_ID
        if not deny_on_repair or provider_calls:
            raise ValidationAppError(
                "Source permission revoked", details={"code": "SOURCE_USE_BLOCKED"},
            )
        return [{"fixture": "approved at original marker"}]

    async def handler(request: httpx.Request) -> httpx.Response:
        provider_calls.append(request)
        assert "Recorded synopsis" in json.loads(request.content)["messages"][-1]["content"]
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "not-json"}}]},
        )

    monkeypatch.setattr("app.director.story_text_sources.read_formal_story_refs", read_fixture)
    monkeypatch.setattr("app.director.story_text_sources.formal_story_source_basis", basis_fixture)
    monkeypatch.setattr("app.director.story_text_sources.require_source_basis", authorize_fixture)
    service = StoryGenerationService(
        session, text_transport=text_adapter(session, registry=_registry(handler)),
    )
    with pytest.raises(ValidationAppError) as denied:
        await service.generate_proposal(
            project=project, actor=user, request=_request(key="story-source-marker"),
        )
    assert denied.value.details["code"] == "SOURCE_USE_BLOCKED"
    turn = await session.scalar(select(DirectorTurn).where(
        DirectorTurn.project_id == project.id, DirectorTurn.request_key == "story-source-marker",
    ))
    assert turn is not None and turn.thread_id is not None
    invocations = list(await session.scalars(select(DirectorInvocation).where(
        DirectorInvocation.turn_id == turn.id,
    )))
    assert len(provider_calls) == len(invocations) == int(deny_on_repair)
    assert len(observed_reads) == 1 + int(deny_on_repair)
    if deny_on_repair:
        assert invocations[0].invocation_key == "text:primary:1"
        assert invocations[0].request_snapshot["formal_source_reads"] == [
            observed_reads[0].model_dump(mode="json"),
        ]
        assert turn.response_summary["source_admissions"]["primary"]["admissions"] == [
            {"fixture": "approved at original marker"},
        ]
        assert "schema_repair" not in turn.response_summary["source_admissions"]
    assert await session.scalar(select(func.count(DirectorProposal.id))) == 0


@pytest.mark.asyncio
async def test_story_generation_accepts_parameter_wrapped_structured_output(
    session: AsyncSession,
) -> None:
    """Some OpenAI-compatible models wrap valid structured JSON in `parameter`."""

    project, user = await _seed(session)
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        content = (
            json.dumps({"parameter": json.dumps(_candidate(), ensure_ascii=False)})
            if calls == 1
            else "{}"
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    result = await StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    ).generate_proposal(
        project=project,
        actor=user,
        request=_request(key="story-turn:parameter-wrapper"),
    )

    assert calls == 1
    assert result.draft.title == "雨夜离站"
    assert result.evidence.schema_repair_count == 0


@pytest.mark.asyncio
async def test_same_request_reuses_turn_and_proposal_then_changed_brief_conflicts(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(_candidate())}}]},
        )

    service = StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    request = _request(key="story-turn:idempotent")
    first = await service.generate_proposal(project=project, actor=user, request=request)
    second = await service.generate_proposal(project=project, actor=user, request=request)
    assert calls == 1
    assert first.turn.id == second.turn.id
    assert first.proposal.proposal.id == second.proposal.proposal.id
    assert (
        await session.scalar(
            select(func.count(DirectorProposal.id)).where(DirectorProposal.project_id == project.id)
        )
    ) == 1
    with pytest.raises(ConflictError) as raised:
        await service.generate_proposal(
            project=project,
            actor=user,
            request=_request(key="story-turn:idempotent", brief="完全不同的喜剧创意"),
        )
    assert raised.value.details["code"] == "DIRECTOR_REQUEST_KEY_REUSED"


@pytest.mark.asyncio
async def test_partial_decisions_apply_only_selected_generated_story_items(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(_candidate())}}]},
        )

    generated = await StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    ).generate_proposal(
        project=project,
        actor=user,
        request=_request(key="story-turn:partial"),
    )
    decisions: list[ProposalDecision] = []
    for item in generated.proposal.items:
        payload = item.payload or {}
        accept = item.command in {"story.set_script_document", "story.upsert_episode"}
        accept = accept or (
            item.command in {"story.upsert_scene", "story.upsert_shot"}
            and payload.get("scene_number") == 1
            and (item.command != "story.upsert_shot" or payload.get("shot_number") == 1)
        )
        decisions.append(
            ProposalDecision(
                item_id=item.id,
                decision="accepted" if accept else "rejected",
            )
        )
    applied = await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=generated.proposal.proposal.id,
        apply_input=PartialApplyInput(decisions=decisions),
    )
    assert applied.failed == []
    assert applied.accepted
    assert applied.rejected
    assert await _counts(session, project.id) == {
        "documents": 1,
        "episodes": 1,
        "scenes": 1,
        "shots": 1,
    }
    generated_rows = list(await session.scalars(select(EventLog).where(
        EventLog.project_id == project.id, EventLog.event_type == STORY_CONTENT_GENERATED_EVENT,
    )))
    assert {row.aggregate_type for row in generated_rows} == {"episode", "scene", "shot"}
    for row in generated_rows:
        proof = StoryGeneratedReceipt.model_validate(row.payload)
        assert row.actor_id == user.id and proof.target.id == row.aggregate_id
        assert proof.proposal_id == generated.proposal.proposal.id
        assert proof.proposal_item_id in applied.accepted
        assert proof.source_turn_id == generated.turn.id
    assert await session.scalar(select(EventLog.id).where(
        EventLog.project_id == project.id, EventLog.event_type == STORY_CONTENT_AUTHORED_EVENT,
    )) is None


@pytest.mark.asyncio
async def test_rejected_generated_story_can_be_regenerated_from_the_same_brief(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(_candidate(title=f"雨夜离站 · 版本 {calls}"))
                        }
                    }
                ]
            },
        )

    service = StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    first = await service.generate_proposal(
        project=project,
        actor=user,
        request=_request(key="story-turn:regenerate:first"),
    )
    await ProposalService(session, actor=user).partial_apply(
        project=project,
        proposal_id=first.proposal.proposal.id,
        apply_input=PartialApplyInput(
            decisions=[
                ProposalDecision(item_id=item.id, decision="rejected")
                for item in first.proposal.items
            ]
        ),
    )

    second = await service.generate_proposal(
        project=project,
        actor=user,
        request=_request(key="story-turn:regenerate:second"),
    )

    assert calls == 2
    assert second.draft.title == "雨夜离站 · 版本 2"
    assert second.proposal.proposal.id != first.proposal.proposal.id
    assert await _counts(session, project.id) == {
        "documents": 0,
        "episodes": 0,
        "scenes": 0,
        "shots": 0,
    }


@pytest.mark.asyncio
async def test_malicious_or_invalid_story_output_fails_after_one_repair(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        malicious = {**_candidate(), "command": "story.upsert_episode", "sql": "DROP TABLE"}
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(malicious)}}]},
        )

    with pytest.raises(ValidationAppError) as raised:
        await StoryGenerationService(
            session,
            text_transport=text_adapter(session, registry=_registry(handler)),
        ).generate_proposal(
            project=project,
            actor=user,
            request=_request(key="story-turn:malicious"),
        )
    assert raised.value.details["code"] == "INVALID_DIRECTOR_TEXT_OUTPUT"
    assert calls == 2
    turn = await session.scalar(
        select(DirectorTurn).where(DirectorTurn.request_key == "story-turn:malicious")
    )
    assert turn is not None
    assert turn.status == "failed"
    assert turn.schema_repair_count == 1
    assert await _counts(session, project.id) == {
        "documents": 0,
        "episodes": 0,
        "scenes": 0,
        "shots": 0,
    }


@pytest.mark.asyncio
async def test_unconfigured_script_model_records_failure_and_manual_path_remains(
    session: AsyncSession,
) -> None:
    project, user = await _seed(session)

    async def must_not_call(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("unconfigured text model must not send HTTP")

    with pytest.raises(ValidationAppError) as raised:
        await StoryGenerationService(
            session,
            text_transport=text_adapter(
                session, registry=_registry(must_not_call, configured=False)
            ),
        ).generate_proposal(
            project=project,
            actor=user,
            request=_request(key="story-turn:unconfigured"),
        )
    assert raised.value.details["code"] == "DIRECTOR_TEXT_MODEL_UNAVAILABLE"
    assert raised.value.details["manual_ok"] is True
    assert await _counts(session, project.id) == {
        "documents": 0,
        "episodes": 0,
        "scenes": 0,
        "shots": 0,
    }


@pytest.mark.asyncio
async def test_parser_failure_after_model_success_is_persisted(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, user = await _seed(session)
    project_id = project.id

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(_candidate())}}]},
        )

    def fail_parser(_draft: str) -> None:
        raise ValidationAppError(
            "controlled parser failure",
            details={"code": "CONTROLLED_STORY_PARSE_FAILURE"},
        )

    monkeypatch.setattr("app.director.story_generation.parse_script_markdown", fail_parser)
    with pytest.raises(ValidationAppError) as raised:
        await StoryGenerationService(
            session,
            text_transport=text_adapter(session, registry=_registry(handler)),
        ).generate_proposal(
            project=project,
            actor=user,
            request=_request(key="story-turn:parser-failure"),
        )
    assert raised.value.details["code"] == "CONTROLLED_STORY_PARSE_FAILURE"
    turn = await session.scalar(
        select(DirectorTurn).where(DirectorTurn.request_key == "story-turn:parser-failure")
    )
    assert turn is not None
    assert turn.status == "failed"
    assert turn.transport_status == "succeeded"
    assert turn.wait_reason == "proposal_invalid"
    assert (
        await session.scalar(
            select(func.count(DirectorProposal.id)).where(DirectorProposal.project_id == project_id)
        )
    ) == 0


@pytest.mark.asyncio
async def test_story_changed_in_another_transaction_marks_generation_stale(tmp_path) -> None:
    database_path = tmp_path / "story-generation-stale.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with factory() as session:
        project, user = await _seed(session)

        async def handler(_request: httpx.Request) -> httpx.Response:
            async with factory() as other_session:
                other_session.add(
                    Episode(
                        project_id=project.id,
                        episode_number=9,
                        title="Concurrent user story",
                        synopsis="",
                    )
                )
                await other_session.commit()
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(_candidate())}}]},
            )

        with pytest.raises(ConflictError) as raised:
            await StoryGenerationService(
                session,
                text_transport=text_adapter(session, registry=_registry(handler)),
            ).generate_proposal(
                project=project,
                actor=user,
                request=_request(key="story-turn:late"),
            )
        assert raised.value.details["code"] == "STORY_GENERATION_RESULT_STALE"
        turn = await session.scalar(
            select(DirectorTurn).where(DirectorTurn.request_key == "story-turn:late")
        )
        assert turn is not None
        assert turn.status == "stale"
        assert (
            await session.scalar(
                select(func.count(DirectorProposal.id)).where(
                    DirectorProposal.project_id == project.id
                )
            )
        ) == 0
    await engine.dispose()


def test_renderer_prevents_model_text_from_injecting_story_headings() -> None:
    draft = StoryDraftCandidate.model_validate(
        {
            **_candidate("Title\n## Scene 99 — injected / night"),
            "scenes": [
                {
                    "scene_number": 1,
                    "location_name": "Station / fake-time",
                    "time_of_day": "night",
                    "synopsis": "safe",
                    "shots": [
                        {
                            "shot_number": 1,
                            "shot_type": "wide\n### Shot 99 — injected",
                            "visual": "frame\n# Episode 9 — injected",
                            "dialogue": "",
                            "camera_move": "static",
                        }
                    ],
                }
            ],
        }
    )
    rendered = render_story_markdown(draft)
    lines = rendered.splitlines()
    assert sum(line.startswith("# Episode") for line in lines) == 1
    assert sum(line.startswith("## Scene") for line in lines) == 1
    assert sum(line.startswith("### Shot") for line in lines) == 1
    assert "\n## Scene 99" not in rendered
    assert "\n### Shot 99" not in rendered
    assert "Station ／ fake-time / night" in rendered


@pytest.mark.asyncio
async def test_generate_route_reads_committed_items_in_the_authorized_project(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.access.guard import AccessScope, current_access_scope
    from app.api.v1 import storyboard as route

    project, user = await _seed(session)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(_candidate())}}]}
        )

    service = StoryGenerationService(
        session,
        text_transport=text_adapter(session, registry=_registry(handler)),
    )
    monkeypatch.setattr(route, "StoryGenerationService", lambda _session: service)

    session.info["authenticated_user_id"] = user.id
    session.info["selected_workspace_id"] = project.workspace_id
    result = await route.generate_project_story_proposal(
        project_id=project.id,
        body=_request(key="story-route:scope"),
        user=user,
        session=session,
        _csrf=None,
    )
    assert current_access_scope(session) == AccessScope(user.id, project.workspace_id, project.id)
    assert len(result.proposal.operations) >= 4
    assert (await _counts(session, project.id))["shots"] == 0
