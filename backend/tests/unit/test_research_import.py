"""Accepted analysis requests become one frozen queued Director Turn (I4-02)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.api.v1 import knowledge as research_api
from app.assets.project_files import ProjectFileService
from app.assets.research_analysis import ResearchAnalysisService
from app.assets.source_models import SourceFragment
from app.assets.source_parser import parse_source
from app.assets.source_use import SourceUseService
from app.director.business_flow_models import DirectorBusinessFlowInstance
from app.director.context_builder import MAX_CONTEXT_BYTES
from app.director.master_run_models import DirectorMasterRun
from app.director.research_import import (
    ResearchImportService,
    ResearchRequest,
    _request_payload,
    _source_coverage,
    build_request_payload,
    context_snapshot,
)
from app.director.turn_models import DirectorTurn
from app.director.turn_service import DirectorTurnService
from app.shared.errors import AppError
from app.shared.security import CSRF_HEADER
from app.storage.minio_store import InMemoryObjectStore
from test_director_turn_api import _csrf, _project, _register
from test_director_turn_api import api as api


@pytest.fixture
async def import_world(session, request, monkeypatch):
    actor = User(email=f"accept-{uuid4()}@example.com", display_name="A", password_hash="x")
    session.add(actor)
    await session.flush()
    workspace = Workspace(name="Accept", owner_user_id=actor.id)
    session.add(workspace)
    await session.flush()
    project = Project(
        workspace_id=workspace.id, name="P", aspect_ratio="16:9", budget_limit=0,
        allow_external_cloud=True,
    )
    session.add(project)
    await session.commit()
    session.info["selected_workspace_id"] = workspace.id
    files = ProjectFileService(
        session, store=InMemoryObjectStore(), actor=actor, project_id=project.id
    )
    content = getattr(request, "param", "古桥始建于明代。\n桥体为石拱结构。")
    if isinstance(content, dict):
        # Research consumes an immutable parser receipt, including page omissions;
        # this fixture tests that boundary rather than the PDF decoder itself.
        parsed = replace(
            parse_source(filename="地方志.txt", data=content["text"].encode()),
            coverage=content["source_coverage"],
        )

        async def parse_with_coverage(*_args, **_kwargs):
            return parsed

        monkeypatch.setattr(files, "_parse", parse_with_coverage)
        content = content["text"]
    revision = await files.upload(
        filename="地方志.txt",
        data=content.encode(),
        mime_type="text/plain",
        request_key="accept-upload",
    )
    await files.extract(revision.id)
    fragments, _total = await files.list_fragments(revision.current_extraction_id, limit=10)
    await SourceUseService(session, actor=actor, project=project).declare(
        file_revision_id=revision.id,
        allowed_uses=["research", "external_processing"],
        statement="合成资料",
        request_key="declare",
    )
    preview = await ResearchAnalysisService(session, actor=actor, project_id=project.id).preview(
        revision.id,
        source_extraction_id=revision.current_extraction_id,
        expected_file_version=1,
        category_set=["summary", "person"],
        target_results=[],
        model_identity={"model_id": "text-model-1"},
    )
    return {
        "fingerprint": preview.preview_fingerprint,
        "session": session,
        "actor": actor,
        "project": project,
        "revision": revision,
        "extraction_id": revision.current_extraction_id,
        "fragments": fragments,
        "service": ResearchImportService(session),
    }


def _request(world, *, key: str = "accept-1", fingerprint: str | None = None) -> ResearchRequest:
    return ResearchRequest(
        file_revision_id=world["revision"].id,
        source_extraction_id=world["extraction_id"],
        categories=["summary", "person"],
        targets=[],
        model_identity={"model_id": "text-model-1"},
        preview_fingerprint=fingerprint or world["fingerprint"],
        request_key=key,
    )


async def test_accept_creates_one_queued_research_turn(import_world):
    world = import_world
    acceptance = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=_request(world)
    )
    assert acceptance.created is True and acceptance.accepted_revision == world["fingerprint"]
    session = world["session"]
    turn = await session.get(DirectorTurn, acceptance.turn_id)
    assert turn is not None
    assert turn.scope_type == "research_analysis"
    assert turn.status == "queued"
    assert turn.input_versions["preview_fingerprint"] == world["fingerprint"]
    assert turn.input_versions["categories"] == ["summary", "person"]
    assert turn.input_versions["fragment_ids"] == [
        str(fragment.id) for fragment in world["fragments"]
    ]
    replay = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=_request(world)
    )
    assert replay.turn_id == acceptance.turn_id and replay.created is False
    with pytest.raises(AppError):
        await world["service"].accept(
            project=world["project"],
            actor=world["actor"],
            request=_request(world, fingerprint="b" * 64),
        )


@pytest.mark.parametrize("import_world", ["\n".join(["志" * 2000] * 200)], indirect=True)
async def test_large_research_input_fits_full_snapshot_and_freezes_same_prefix(import_world):
    world = import_world
    request = _request(world)
    acceptance = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=request
    )
    turn = await world["session"].get(DirectorTurn, acceptance.turn_id)
    assert turn is not None
    payload = await build_request_payload(
        world["session"], project=world["project"], request=ResearchRequest.from_turn(turn)
    )
    snapshot = context_snapshot(project=world["project"], request=request, payload=payload)
    assert len(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()) <= (
        MAX_CONTEXT_BYTES
    )
    supplied = payload.context_payload["fragments"]
    assert 0 < len(supplied) < 200
    assert all(item["text"] == "志" * 2000 for item in supplied)
    assert payload.input_versions == turn.input_versions
    assert payload.intent_snapshot["max_model_calls"] == 1
    assert payload.coverage == {
        "schema_version": 1,
        "units_total": 200,
        "units_processed": len(supplied),
        "omitted_units": 200 - len(supplied),
        "omitted_reasons": ["context_budget"],
        "complete": False,
        "categories": ["summary", "person"],
    }
    replay = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=request
    )
    assert replay.turn_id == turn.id and replay.created is False


@pytest.mark.parametrize("import_world", ["\n".join(["古桥"] * 201)], indirect=True)
async def test_research_fragment_limit_records_omitted_units(import_world):
    world = import_world
    payload = await build_request_payload(
        world["session"], project=world["project"], request=_request(world)
    )
    assert len(payload.context_payload["fragments"]) == 200
    assert payload.coverage["units_total"] == 201
    assert payload.coverage["units_processed"] == 200
    assert payload.coverage["omitted_units"] == 1
    assert payload.coverage["omitted_reasons"] == ["fragment_budget"]
    assert payload.coverage["complete"] is False


@pytest.mark.parametrize(("import_world", "expected_reason"), [
    ({"text": "古桥", "source_coverage": {
        "units_total": 2, "units_processed": 1, "omitted_units": 1,
        "complete": False, "omitted_reasons": ["page_without_text_layer"],
    }}, "source_extraction_incomplete"),
    ({"text": "古桥", "source_coverage": {
        "units_total": 1, "units_processed": 1, "omitted_units": 0,
    }}, "source_coverage_unknown"),
    ({"text": "古桥", "source_coverage": {
        "units_total": 2, "units_processed": 1, "omitted_units": 1, "complete": True,
    }}, "source_extraction_incomplete"),
], indirect=["import_world"], ids=["partial-pdf-pages", "unknown", "contradictory"])
async def test_source_coverage_is_frozen_without_turning_pages_into_fragments(
    import_world, expected_reason,
):
    world = import_world
    request = _request(world)
    payload = await build_request_payload(
        world["session"], project=world["project"], request=request
    )
    assert payload.coverage["units_total"] == payload.coverage["units_processed"] == 1
    assert payload.coverage["omitted_units"] == 0
    assert payload.coverage["complete"] is False
    assert payload.coverage["omitted_reasons"] == [expected_reason]
    if expected_reason == "source_coverage_unknown":
        assert "complete" not in payload.context_payload["source_coverage"]
    else:
        assert payload.context_payload["source_coverage"]["omitted_units"] == 1
    receipt = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=request
    )
    turn = await world["session"].get(DirectorTurn, receipt.turn_id)
    rebuilt = await build_request_payload(
        world["session"], project=world["project"], request=ResearchRequest.from_turn(turn)
    )
    assert rebuilt == payload
    replay = await world["service"].accept(
        project=world["project"], actor=world["actor"], request=request
    )
    assert replay.turn_id == turn.id and replay.created is False


@pytest.mark.parametrize("identity", ["source_extraction_id", "file_revision_id", "project_id"])
async def test_research_source_coverage_requires_the_exact_extraction_scope(import_world, identity):
    world = import_world
    project = world["project"]
    request = _request(world)
    if identity == "project_id":
        project = Project(id=uuid4(), workspace_id=project.workspace_id, name="other")
    else:
        request = replace(request, **{identity: uuid4()})
    with pytest.raises(AppError) as error:
        await build_request_payload(
            world["session"], project=project, request=request
        )
    assert error.value.details["code"] == "RESEARCH_SEND_BASIS_CHANGED"


def test_source_coverage_projection_is_bounded_and_does_not_forward_arbitrary_metadata():
    source = {
        "complete": "true",
        "units_total": 2**100,
        "units_processed": True,
        "omitted_units": 0,
        "omitted_reasons": ["page_without_text_layer"] * 100,
        "private_note": "not part of the model input",
        "nested_metadata": {"unbounded": "x" * 10000},
    }
    projected = _source_coverage(source)
    assert set(projected) == {"omitted_units", "omitted_reasons"}
    assert len(projected["omitted_reasons"]) == 16
    assert _source_coverage({"omitted_reasons": ["x" * 81, "not a reason code", "ocr_failed"]}) == {
        "omitted_reasons": ["ocr_failed"],
    }


async def test_research_metadata_that_cannot_fit_is_rejected_without_a_turn(import_world):
    world = import_world
    request = _request(world)
    request.model_identity["description"] = "志" * MAX_CONTEXT_BYTES
    preview = await ResearchAnalysisService(
        world["session"], actor=world["actor"], project_id=world["project"].id
    ).preview(
        request.file_revision_id,
        source_extraction_id=request.source_extraction_id,
        expected_file_version=1,
        category_set=request.categories,
        target_results=request.targets,
        model_identity=request.model_identity,
    )
    request = replace(request, preview_fingerprint=preview.preview_fingerprint)
    with pytest.raises(AppError) as error:
        await world["service"].accept(
            project=world["project"], actor=world["actor"], request=request
        )
    assert error.value.details["code"] == "DIRECTOR_CONTEXT_TOO_LARGE"
    assert await world["service"].receipt_for_decision(
        project_id=world["project"].id,
        revision_id=world["revision"].id,
        request_key=request.request_key,
        decision_hash="unused",
    ) is None


async def test_old_research_turn_is_not_resubmitted_with_new_context(import_world):
    world = import_world
    request = _request(world)
    payload = await build_request_payload(
        world["session"], project=world["project"], request=request
    )
    old_snapshot = context_snapshot(project=world["project"], request=request, payload=payload)
    old_snapshot["context"].pop("coverage")
    old_snapshot["context"].pop("source_coverage")
    for fragment in old_snapshot["context"]["fragments"]:
        fragment.pop("text_truncated")
        fragment.pop("extraction_method")
    turns = DirectorTurnService(world["session"])
    turn, _created = await turns.create_or_get(
        project=world["project"],
        actor=world["actor"],
        scope_type="research_analysis",
        scope_entity_id=request.file_revision_id,
        request_key=request.request_key,
        context_snapshot=old_snapshot,
        input_versions=payload.input_versions,
        intent_snapshot=payload.intent_snapshot,
    )
    claimed = await turns.claim(
        project_id=world["project"].id, turn_id=turn.id, expected_revision=turn.revision
    )
    original_hash = claimed.context_hash
    with pytest.raises(AppError) as error:
        await world["service"].execute(
            project=world["project"], actor=world["actor"], turn=claimed
        )
    assert error.value.details["code"] == "DIRECTOR_REQUEST_KEY_REUSED"
    assert claimed.context_hash == original_hash
    assert claimed.transport_status == "created"


@pytest.mark.parametrize("ocr_text", [None, "古桥"], ids=["image-only", "image-with-ocr"])
def test_text_research_does_not_claim_image_semantics_were_inspected(ocr_text):
    revision_id = uuid4()
    fragments = [
        SourceFragment(
            id=uuid4(), file_revision_id=revision_id, locator_kind="image_region",
            locator={"kind": "image_region", "frame": 0},
            text_content="", extraction_method="visual_input",
        )
    ]
    if ocr_text is not None:
        fragments.append(SourceFragment(
            id=uuid4(), file_revision_id=revision_id, locator_kind="image_region",
            locator={"kind": "image_region", "frame": 0},
            text_content=ocr_text, extraction_method="ocr",
        ))
    payload = _request_payload(
        ResearchRequest(
            file_revision_id=revision_id, source_extraction_id=uuid4(),
            categories=["summary"], targets=[], model_identity={"model_id": "text-model-1"},
            preview_fingerprint="a" * 64, request_key="image-text-analysis",
        ),
        fragments,
        total=len(fragments),
        source_coverage={
            "complete": True, "units_total": 1, "units_processed": 1, "omitted_units": 0,
        },
    )
    assert payload.coverage["complete"] is False
    assert payload.coverage["units_processed"] == (0 if ocr_text is None else 1)
    assert payload.coverage["omitted_units"] == 1
    assert payload.coverage["omitted_reasons"] == ["visual_input_only"]
    assert payload.context_payload["fragments"][0]["extraction_method"] == "visual_input"
    assert payload.intent_snapshot["max_model_calls"] == 1


class _FakeResolved:
    model_id = "text-model-1"
    resolution = {
        "model_id": "text-model-1",
        "profile_id": None,
        "profile_version": None,
        "manifest_version": "v1",
        "connection_revision_id": "conn-1",
    }


def test_http_acceptance_creates_turn_and_rejects_drift(api, monkeypatch):
    from uuid import UUID

    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr("app.api.v1.knowledge.get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Accept")
    cloud_path = f"/api/v1/projects/{project}/library/cloud-access"
    allowed = client.put(
        cloud_path,
        json={"allow_external_cloud": True, "expected_permission_revision": 1},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert allowed.status_code == 200, allowed.text

    async def fake_resolve(session, *, project):
        return _FakeResolved()

    monkeypatch.setattr(research_api, "resolve_agent_text_model", fake_resolve)
    path = f"/api/v1/projects/{project}/files"
    uploaded = client.post(
        path,
        params={"filename": "地方志.txt", "request_key": "accept-src"},
        content="古桥始建于明代。\n桥体为石拱结构。".encode(),
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert uploaded.status_code == 201, uploaded.text
    source = uploaded.json()

    async def setup() -> tuple[str, str]:
        async with factory() as session:
            ws = await session.get(Workspace, UUID(workspace))
            assert ws is not None
            actor = await session.get(User, ws.owner_user_id)
            assert actor is not None
            session.info["selected_workspace_id"] = UUID(workspace)
            service = ProjectFileService(
                session, store=store, actor=actor, project_id=UUID(project)
            )
            await service.extract(UUID(source["revision_id"]))
            await session.commit()
            project_row = await session.get(Project, UUID(project))
            assert project_row is not None
            await SourceUseService(session, actor=actor, project=project_row).declare(
                file_revision_id=UUID(source["revision_id"]),
                allowed_uses=["research", "external_processing"],
                statement="研究用途",
                request_key="accept-su",
            )
            await session.commit()
            current = await service.read_current(UUID(source["id"]))
            return str(current[1].current_extraction_id), str(current[1].id)

    extraction_id, revision_id = asyncio.run(setup())
    preview_path = (
        f"/api/v1/projects/{project}/file-revisions/{revision_id}/analysis-preview"
    )
    preview_body = {"source_extraction_id": extraction_id, "expected_file_version": 1}
    preview = client.post(preview_path, json=preview_body).json()
    assert preview["blockers"] == [], preview["blockers"]
    analyses_path = (
        f"/api/v1/projects/{project}/file-revisions/{revision_id}/analyses"
    )
    accepted = client.post(
        analyses_path,
        json={
            "request_key": "accept-http-1",
            "preview": preview_body,
            "preview_fingerprint": preview["preview_fingerprint"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert accepted.status_code == 202, accepted.text
    payload = accepted.json()
    assert payload["accepted_revision"] == preview["preview_fingerprint"]
    turn_id = payload["turn_id"]

    async def read_turn() -> tuple[str, str, str]:
        async with factory() as session:
            turn = await session.get(DirectorTurn, UUID(turn_id))
            run = await session.get(DirectorMasterRun, UUID(payload["master_run_id"]))
            flow = await session.get(
                DirectorBusinessFlowInstance, UUID(payload["flow_instance_id"]),
            )
            assert turn is not None
            assert run is not None and run.project_id == UUID(project)
            assert flow is not None and flow.project_id == run.project_id
            assert flow.definition_key == "research_import_v1"
            assert turn.master_run_id == flow.supervisor_run_id == run.id
            assert turn.scope_entity_id == UUID(revision_id)
            return turn.scope_type, turn.status, turn.request_key

    scope_type, status, request_key = asyncio.run(read_turn())
    assert scope_type == "research_analysis" and status == "queued"
    assert request_key == "accept-http-1"
    replay = client.post(
        analyses_path,
        json={
            "request_key": "accept-http-1",
            "preview": preview_body,
            "preview_fingerprint": preview["preview_fingerprint"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert replay.status_code == 202 and replay.json() == payload
    drift = client.post(
        analyses_path,
        json={
            "request_key": "accept-http-2",
            "preview": preview_body,
            "preview_fingerprint": "0" * 64,
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert drift.status_code == 409
    assert drift.json()["code"] == "RESEARCH_PREVIEW_DRIFT"


def test_http_acceptance_reports_blockers(api, monkeypatch):
    client, _factory = api
    workspace = _register(client)
    project = _project(client, workspace, "Blocked")
    # No source use declaration and no model: the preview carries blockers and the
    # acceptance refuses without creating a Turn.
    path = f"/api/v1/projects/{project}/files"
    uploaded = client.post(
        path,
        params={"filename": "blocked.txt", "request_key": "blocked-src"},
        content=b"no model",
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert uploaded.status_code == 201
    preview_path = (
        f"/api/v1/projects/{project}/file-revisions/"
        f"{uploaded.json()['revision_id']}/analysis-preview"
    )
    response = client.post(
        preview_path,
        json={"source_extraction_id": str(uuid4()), "expected_file_version": 1},
    )
    assert response.status_code == 200
    blockers = response.json()["blockers"]
    assert "text_model_unavailable" in blockers
    assert "source_extraction_missing" in blockers
    analyses_path = (
        f"/api/v1/projects/{project}/file-revisions/"
        f"{uploaded.json()["revision_id"]}/analyses"
    )
    refused = client.post(
        analyses_path,
        json={
            "request_key": "blocked-accept",
            "preview": {
                "source_extraction_id": str(uuid4()),
                "expected_file_version": 1,
            },
            "preview_fingerprint": response.json()["preview_fingerprint"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert refused.status_code == 409
    assert refused.json()["code"] == "RESEARCH_BLOCKED"
    assert "text_model_unavailable" in refused.json()["details"]["blockers"]
