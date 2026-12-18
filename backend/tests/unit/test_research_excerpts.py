"""Versioned raw excerpt consent and payload through the real research read services."""

import json
from uuid import uuid4

import httpx
import pytest
from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project, User, Workspace
from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.source_retrieval import SourceRetrieval
from app.assets.source_use import SourceUseService
from app.config import Settings
from app.contracts.agent import AgentModelResponse
from app.director import research_discussion, text_admission
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.research_discussion import (
    ResearchDiscussionRef,
    ResearchExcerptPreviewInput,
    preview_research_excerpts,
    read_discussion,
)
from app.providers.contracts.text import text_request_hash
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.registry import ModelRegistry
from app.providers.text_model import CapabilityTextModel
from app.shared.errors import AppError, ConflictError
from app.storage.minio_store import InMemoryObjectStore
from langgraph.checkpoint.memory import MemorySaver
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.unit.test_director_agent_service import ScriptedModel
from tests.unit.test_litellm_text_bridge import strict_text_budget


async def test_exact_preview_rejects_bad_scope_stale_grants_and_keeps_original_payload(
    session, monkeypatch,
):
    owner = User(email=f"owner-{uuid4()}@example.com", display_name="研究员", password_hash="x")
    session.add(owner)
    await session.flush()
    workspace = Workspace(name="研究", owner_user_id=owner.id)
    session.add(workspace)
    await session.flush()
    session.info["selected_workspace_id"] = workspace.id
    project, other = (
        Project(
            workspace_id=workspace.id, name=name, aspect_ratio="16:9",
            budget_limit=0, allow_external_cloud=True,
        ) for name in ("文化研究", "另一个项目")
    )
    session.add_all([project, other])
    await session.flush()
    destination = ProviderDestinationRevision(
        workspace_id=workspace.id, binding_ref="test-only", revision=1,
        upstream_origin="https://synthetic.example.invalid",
        processing_location="external", purposes=["director_text", "research_text"],
        declaration_hash="0" * 64, configuration_hash="1" * 64, created_by=owner.id,
        route_manifest={"primary_origin": "https://synthetic.example.invalid"},
    )
    session.add(destination)
    await session.flush()

    async def model_identity(*args):
        return {
            "model_id": "test-only", "destination_revision_id": str(destination.id),
            "processing_location": "external",
        }

    monkeypatch.setattr(research_discussion, "research_model_identity", model_identity)
    store = InMemoryObjectStore()

    async def original(where, number):
        service = ProjectFileService(session, store=store, actor=owner, project_id=where.id)
        version = await service.upload(
            filename=f"卷-{number}.txt", data=(
                f"所选甲乙-{number}" + "甲" * 800 + "同原件未选末段"
            ).encode(), mime_type="text/plain", request_key=f"original-{number}", allow_ai=True,
        )
        await service.extract(version.id)
        fragments, _ = await service.list_fragments(version.current_extraction_id, limit=10)
        uses = SourceUseService(session, actor=owner, project=where)
        await uses.declare(
            file_revision_id=version.id, allowed_uses=["research", "external_processing"],
            statement="授权离线替身", request_key=f"allow-{number}",
        )
        retrieval = SourceRetrieval(
            session, actor_id=owner.id, workspace_id=workspace.id, project_id=where.id,
        )
        chunks, _ = await retrieval.list_chunks(version.file_id, version.id, limit=20)
        return chunks, [CitationInput(part.id, version.id) for part in fragments]

    (first, first_cites), (second, second_cites), (elsewhere, _) = [
        await original(where, number)
        for number, where in enumerate((project, project, other))
    ]
    receipt = await ResearchService(
        session, actor=owner, project_id=project.id,
    ).create_result(
        kind="summary", body={"text": "不会被附送的旧研究正文"},
        verification="unverified", citations=[*first_cites, *second_cites],
        request_key="research-two-originals",
    )
    await session.commit()
    ref = ResearchDiscussionRef(
        result_id=receipt.result_id, revision_id=receipt.revision_id,
        content_hash=receipt.content_hash,
    )

    def select_hit(hit):
        return {
            "doc_id": hit.source_id, "revision_id": hit.revision_id,
            "chunk_id": hit.chunk_id, "content_hash": hit.content_hash,
        }

    async def preview(passages):
        return await preview_research_excerpts(
            session, project=project, actor_id=owner.id, resolution={},
            request=ResearchExcerptPreviewInput.model_validate({
                "research_ref": ref, "excerpts": {"passages": passages},
            }),
        )

    selected = [select_hit(first[0]), select_hit(second[0])]
    with pytest.raises(ValidationError):
        await preview([selected[0], selected[0]])
    with pytest.raises(AppError):
        await preview([selected[0], {**selected[1], "revision_id": selected[0]["revision_id"]}])
    with pytest.raises(AppError):
        await preview([selected[0], select_hit(elsewhere[0])])
    with pytest.raises(AppError):
        await preview([selected[0], {**selected[1], "content_hash": "5" * 64}])
    result = await preview(selected)
    assert result.destination_host == "synthetic.example.invalid"
    assert not session.new and not session.dirty
    assert [item.text for item in result.passages] == [first[0].text, second[0].text]
    admitted = ResearchDiscussionRef.model_validate({
        **ref.model_dump(mode="json"),
        "excerpts": {"passages": selected, "preview_fingerprint": result.preview_fingerprint},
    })
    basis, _, initial_evidence = await read_discussion(
        session, project, admitted, {}, actor_id=owner.id,
    )
    assert initial_evidence is None
    _, _, body = await read_discussion(
        session, project, admitted, {}, actor_id=owner.id, expected=basis,
    )
    assert body is not None
    assert "同原件未选末段" not in body and "不会被附送的旧研究正文" not in body
    assert [item["text"] for item in json.loads(body)["excerpts"]] == [
        first[0].text, second[0].text,
    ]
    assert [item.content_hash for item in admitted.excerpts.library_references(uuid4())] == [
        item.content_hash for item in sorted([first[0], second[0]], key=lambda hit: hit.source_id)
    ]
    request = {"content": "比较原文", "request_key": "explicit", "research_ref": admitted}
    with pytest.raises(ConflictError):
        AgentRequest.for_retry(AgentRequest.model_validate(request).model_dump(mode="json"))

    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    await session.commit()
    driver = DirectorAgentService(
        factory, actor_id=owner.id, project_id=project.id, workspace_id=workspace.id,
    )
    thread = await driver.open_thread(AgentThreadCreate())
    prior_model = ScriptedModel(AgentModelResponse(text="仅存于旧会话的答复"))
    prior_turn, _ = await driver.accept(
        thread.id, AgentRequest(content="仅存于旧会话的原句", request_key="prior-history"),
        model=prior_model,
    )
    previous = await driver.execute_queued(
        prior_turn.turn_id, model=prior_model, checkpointer=MemorySaver(),
    )
    assert previous.status == "completed"
    budget = strict_text_budget()
    counts = []
    generations = []
    revoke_during_count = False

    async def upstream(http_request):
        payload = json.loads(http_request.content)
        assert not payload.get("tools")
        messages = payload["messages"]
        evidence = json.loads(messages[-1]["content"])
        assert evidence == json.loads(body) and len(evidence["excerpts"]) == 2
        assert "body" not in evidence and "同原件未选末段" not in str(messages)
        assert "仅存于旧会话" not in str(messages)
        request_hash = text_request_hash(payload["model"], payload)
        if http_request.url.path.endswith("/context-check"):
            counts.append(request_hash)
            if revoke_during_count:
                async with factory() as db:
                    actor = await db.get(User, owner.id)
                    where = await db.get(Project, project.id)
                    await SourceUseService(db, actor=actor, project=where).declare(
                        file_revision_id=second[0].revision_id, allowed_uses=[], state="revoked",
                        statement="接受后、生成前撤回授权", request_key="late-use-removal",
                    )
                    await db.commit()
            return httpx.Response(200, json={
                "counting_mode": "estimated", "contract_hash": budget.fingerprint(),
                "request_hash": request_hash, "input_tokens": 200,
                "reserved_output_tokens": 4096, "context_window_tokens": 16384,
                "counter_version": "utf8-estimate-v1", "proof": "synthetic-only",
            })
        assert http_request.url.path.endswith("/chat/completions")
        generations.append(request_hash)
        return httpx.Response(200, json={
            "model": payload["model"],
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({
                    "protocol": "dramaforge_reply_v1", "answer": "对照原文后的待核实建议",
                    "citations": [str(item["chunk_id"]) for item in selected],
                }),
            }}],
        })

    manifest = litellm_logical_manifest("exact-excerpt-fixture")
    manifest.metadata["text_context_budget"] = budget.model_dump(mode="json")
    manifest.metadata["contract_profile"] = "chat_tools_v1"
    registry = ModelRegistry()
    registry.register(manifest, LiteLLMModelAdapter(
        manifest, settings=Settings(
            litellm_gateway_url="http://controlled.invalid/v1",
            litellm_api_key="synthetic-only",
        ), transport=httpx.MockTransport(upstream),
    ))
    binding = text_admission.ResolvedAgentTextModel(
        model_id=manifest.id,
        resolution={
            "model_id": manifest.id, "connection_revision_id": "r1",
            "text_context_budget": budget.model_dump(mode="json"),
        },
        text_model=CapabilityTextModel(registry, model_id=manifest.id),
        native_options={},
    )

    async def resolve(_session, *, project):
        return binding

    monkeypatch.setattr(text_admission, "resolve_agent_text_model", resolve)
    confirmation, created = await driver.accept(
        thread.id, AgentRequest.model_validate(request), model=binding,
    )
    assert created and not counts and not generations
    completed = await driver.execute_queued(
        confirmation.turn_id, model=binding, checkpointer=MemorySaver(),
    )
    assert completed.status == "completed", (completed.stop_reason, completed.model_usage)
    assert counts == generations and len(generations) == 1
    transcript = await driver.read_thread(thread.id)
    assert {item["chunk_id"] for item in transcript["messages"][-1]["citations"]} == {
        str(item["chunk_id"]) for item in selected
    }

    await SourceUseService(session, actor=owner, project=project).declare(
        file_revision_id=second[0].revision_id, allowed_uses=["research", "external_processing"],
        statement="同用途，新的声明版本也必须重新预览", request_key="fresh-declaration",
    )
    with pytest.raises(AppError) as stale:
        await read_discussion(session, project, admitted, {}, actor_id=owner.id, expected=basis)
    assert stale.value.details["code"] == "RESEARCH_EXCERPT_PREVIEW_STALE"
    refreshed = await preview(selected)
    await session.commit()
    approved_again, created = await driver.accept(
        thread.id, AgentRequest.model_validate({
            **request, "request_key": "late-revocation",
            "research_ref": {
                **ref.model_dump(mode="json"),
                "excerpts": {
                    "passages": selected, "preview_fingerprint": refreshed.preview_fingerprint,
                },
            },
        }), model=binding,
    )
    assert created and len(counts) == len(generations) == 1
    revoke_during_count = True
    stopped = await driver.execute_queued(
        approved_again.turn_id, model=binding, checkpointer=MemorySaver(),
    )
    assert stopped.status == "stale" and len(counts) == 2 and len(generations) == 1
