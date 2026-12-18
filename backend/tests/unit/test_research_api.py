"""HTTP research result lifecycle over the real service and extraction evidence."""

from __future__ import annotations

import asyncio

import pytest
from app.api.v1 import knowledge as project_files
from app.shared.security import CSRF_HEADER
from app.storage.minio_store import InMemoryObjectStore
from app.workers.project_files import process_project_files
from test_director_turn_api import _csrf, _project, _register
from test_director_turn_api import api as api


def _research_source(
    client, project: str, store, factory, *, allow_ai: bool = True,
) -> tuple[str, str, str]:
    """Upload and extract one project file, then return its frozen identifiers."""
    path = f"/api/v1/projects/{project}/files"
    response = client.post(
        path,
        params={
            "filename": "地方志.txt", "request_key": "research-upload", "allow_ai": allow_ai,
        },
        content="古桥始建于明代。\n桥体为石拱结构。".encode(),
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert response.status_code == 201, response.text
    source = response.json()
    asyncio.run(process_project_files(factory, store=store))
    current = client.get(f"/api/v1/projects/{project}/files/{source['id']}").json()
    fragments = client.get(
        f"/api/v1/projects/{project}/extractions/{current['current_extraction_id']}/fragments"
    ).json()
    return (
        fragments["items"][0]["id"],
        source["revision_id"],
        fragments["items"][0]["extraction_id"],
    )


def test_research_result_lifecycle_and_typed_validation(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Research")
    fragment_id, file_revision_id, extraction_id = _research_source(
        client, project, store, factory
    )
    base = f"/api/v1/projects/{project}/research-results"
    csrf = {CSRF_HEADER: _csrf(client)}

    created = client.post(
        base,
        json={
            "request_key": "create-person",
            "kind": "person",
            "body": {"schema_version": 1, "display_name": "张某", "aliases": ["张公"]},
            "verification": "user_asserted",
            "citations": [
                {
                    "source_fragment_id": fragment_id,
                    "file_revision_id": file_revision_id,
                    "claim_key": "root",
                    "quoted_text": "古桥始建于明代。",
                }
            ],
        },
        headers=csrf,
    )
    assert created.status_code == 201, created.text
    receipt = created.json()
    assert receipt["result_version"] == 2 and receipt["revision_number"] == 1
    result_id = receipt["result_id"]
    # Same key and payload returns the original receipt.
    replay = client.post(
        base,
        json={
            "request_key": "create-person",
            "kind": "person",
            "body": {"schema_version": 1, "display_name": "张某", "aliases": ["张公"]},
            "verification": "user_asserted",
            "citations": [
                {
                    "source_fragment_id": fragment_id,
                    "file_revision_id": file_revision_id,
                    "claim_key": "root",
                    "quoted_text": "古桥始建于明代。",
                }
            ],
        },
        headers=csrf,
    )
    assert replay.status_code == 201 and replay.json()["revision_id"] == receipt["revision_id"]
    listed = client.get(base).json()
    assert listed["total"] == 1 and listed["items"][0]["current"]["summary"] == "张某"
    read = client.get(f"{base}/{result_id}").json()
    assert read["version"] == 2 and read["current_revision_id"] == receipt["revision_id"]
    revisions = client.get(f"{base}/{result_id}/revisions").json()
    assert revisions["total"] == 1 and revisions["items"][0]["origin"] == "user"
    revision = client.get(
        f"/api/v1/projects/{project}/research-revisions/{receipt['revision_id']}"
    ).json()
    assert revision["citations"][0]["quoted_text"] == "古桥始建于明代。"
    cite = revision["citations"][0]
    assert cite["source_available"] is True
    assert (cite["filename"], cite["file_version"], cite["extraction_schema_version"]) == (
        "地方志.txt",
        1,
        2,
    )
    assert (
        cite["locator"]["paragraph_start"] == 0 and cite["locator"]["container_key"] == "text-lines"
    )
    assert not cite["limitations"] and "object_key" not in cite

    corrected = client.post(
        f"{base}/{result_id}/revisions",
        json={
            "request_key": "correct-1",
            "expected_version": 2,
            "base_revision_id": receipt["revision_id"],
            "body": {"schema_version": 1, "display_name": "张某", "description": "用户修正"},
            "verification": "user_asserted",
            "citations": [],
        },
        headers=csrf,
    )
    assert corrected.status_code == 201, corrected.text
    assert corrected.json()["revision_number"] == 2
    stale = client.post(
        f"{base}/{result_id}/revisions",
        json={
            "request_key": "correct-stale",
            "expected_version": 2,
            "base_revision_id": corrected.json()["revision_id"],
            "body": {"schema_version": 1, "display_name": "迟到"},
            "verification": "unverified",
            "citations": [],
        },
        headers=csrf,
    )
    assert stale.status_code == 409 and stale.json()["code"] == "RESEARCH_STALE_VERSION"

    restored = client.post(
        f"{base}/{result_id}/restore",
        json={
            "request_key": "restore-1",
            "expected_version": 3,
            "base_revision_id": corrected.json()["revision_id"],
            "restore_revision_id": receipt["revision_id"],
        },
        headers=csrf,
    )
    assert restored.status_code == 201 and restored.json()["origin"] == "restore"
    archived = client.patch(
        f"{base}/{result_id}",
        json={"expected_version": 4, "archived": True},
        headers=csrf,
    )
    assert archived.status_code == 200 and archived.json()["archived_at"] is not None
    blocked = client.post(
        f"{base}/{result_id}/revisions",
        json={
            "request_key": "after-archive",
            "expected_version": 5,
            "base_revision_id": restored.json()["revision_id"],
            "body": {"schema_version": 1, "display_name": "迟到"},
            "verification": "unverified",
            "citations": [],
        },
        headers=csrf,
    )
    assert blocked.status_code == 409 and blocked.json()["code"] == "RESEARCH_RESULT_ARCHIVED"

    invalid_body = client.post(
        base,
        json={
            "request_key": "invalid-body",
            "kind": "person",
            "body": {"schema_version": 1, "display_name": ""},
            "verification": "unverified",
            "citations": [],
        },
        headers=csrf,
    )
    assert invalid_body.status_code == 422
    assert invalid_body.json()["code"] == "VALIDATION_ERROR"
    bad_quote = client.post(
        base,
        json={
            "request_key": "invalid-quote",
            "kind": "summary",
            "body": {"schema_version": 1, "text": "伪引文"},
            "verification": "unverified",
            "citations": [
                {
                    "source_fragment_id": fragment_id,
                    "file_revision_id": file_revision_id,
                    "claim_key": "root",
                    "quoted_text": "并不存在的原文",
                }
            ],
        },
        headers=csrf,
    )
    assert bad_quote.status_code == 422
    assert bad_quote.json()["details"]["code"] == "RESEARCH_QUOTE_NOT_VERBATIM"


def test_analysis_preview_reports_blockers_without_calling_a_model(api, monkeypatch):
    from app.director.invocation_models import DirectorInvocation
    from sqlalchemy import func, select

    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Preview")
    _fragment_id, file_revision_id, extraction_id = _research_source(
        client, project, store, factory, allow_ai=False,
    )
    path = f"/api/v1/projects/{project}/file-revisions/{file_revision_id}/analysis-preview"
    response = client.post(
        path,
        json={"source_extraction_id": extraction_id, "expected_file_version": 1},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(payload["preview_fingerprint"]) == 64
    assert payload["max_model_calls"] == 1
    assert payload["missing_categories"] == [
        "summary", "person", "place", "event", "timeline", "cultural_clue",
    ]
    assert "text_model_unavailable" in payload["blockers"]
    assert "source_use_blocked" in payload["blockers"]
    assert "egress_blocked:SOURCE_USE_BLOCKED" in payload["blockers"]
    assert payload["model_identity"] is None
    assert payload["source_use_summary"]["allowed"] is False
    # Repeating the same preview is stable and still writes nothing.
    again = client.post(
        path,
        json={"source_extraction_id": extraction_id, "expected_file_version": 1},
    )
    assert again.json()["preview_fingerprint"] == payload["preview_fingerprint"]

    async def count_invocations() -> int:
        async with factory() as session:
            return int(
                await session.scalar(select(func.count()).select_from(DirectorInvocation)) or 0
            )

    assert asyncio.run(count_invocations()) == 0
    stale = client.post(
        path,
        json={"source_extraction_id": extraction_id, "expected_file_version": 2},
    )
    assert stale.status_code == 422
    assert stale.json()["details"]["code"] == "RESEARCH_PREVIEW_STALE"


def test_analysis_reads_expose_manifest_and_results(api, monkeypatch):
    from uuid import UUID, uuid4

    from app.access.models import User, Workspace
    from app.assets.research import CitationInput
    from app.assets.research_analysis import (
        CategoryOutcome,
        FindingInput,
        ResearchAnalysisService,
    )
    from app.assets.research_models import RESEARCH_KINDS

    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Analysis")
    fragment_id, file_revision_id, extraction_id = _research_source(
        client, project, store, factory
    )

    async def publish() -> str:
        async with factory() as session:
            ws = await session.get(Workspace, UUID(workspace))
            assert ws is not None
            actor = await session.get(User, ws.owner_user_id)
            assert actor is not None
            session.info["selected_workspace_id"] = UUID(workspace)
            service = ResearchAnalysisService(
                session, actor=actor, project_id=UUID(project)
            )
            outcomes = {
                kind: CategoryOutcome("none", [], 0) for kind in RESEARCH_KINDS
            }
            outcomes["summary"] = CategoryOutcome("findings", [UUID(fragment_id)], 1)
            result = await service.publish(
                UUID(file_revision_id),
                source_extraction_id=UUID(extraction_id),
                request_key="api-analysis",
                request_hash="a" * 64,
                category_outcomes=outcomes,
                findings=[
                    FindingInput(
                        kind="summary",
                        body={"schema_version": 1, "text": "古桥始建于明代"},
                        citations=[
                            CitationInput(
                                UUID(fragment_id),
                                UUID(file_revision_id),
                                quoted_text="古桥始建于明代。",
                            )
                        ],
                    )
                ],
                invocation_ids=[uuid4()],
                coverage={"schema_version": 1, "complete": True},
            )
            await session.commit()
            return str(result.analysis_id)

    analysis_id = asyncio.run(publish())
    listing = client.get(
        f"/api/v1/projects/{project}/file-revisions/{file_revision_id}/analyses"
    ).json()
    assert listing["total"] == 1
    assert listing["items"][0]["category_outcomes"]["summary"]["outcome"] == "findings"
    detail = client.get(f"/api/v1/projects/{project}/analyses/{analysis_id}").json()
    assert detail["manifest_hash"]
    assert detail["results"][0]["disposition"] == "current"
    page = client.get(
        f"/api/v1/projects/{project}/analyses/{analysis_id}/results"
    ).json()
    assert page["total"] == 1 and page["items"][0]["category"] == "summary"
    missing = client.get(
        f"/api/v1/projects/{'0' * 8}-0000-0000-0000-000000000000/analyses/{analysis_id}"
    )
    assert missing.status_code == 404


def test_http_identity_comparison_preserves_evidence_identity_after_detach(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    project = _project(client, _register(client), "Namesakes")
    base = f"/api/v1/projects/{project}"
    csrf = {CSRF_HEADER: _csrf(client)}
    name = "林川"
    originals = ("县志：北村林川是木匠。", "访谈：南村林川经营药铺。")
    uploads = []
    for index, original in enumerate(originals):
        response = client.post(
            f"{base}/files", headers=csrf, content=original.encode(),
            params={"filename": f"原件{index}.txt", "request_key": f"source-{index}"},
        )
        assert response.status_code == 201, response.text
        uploads.append(response.json())
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 2, "failed": 0}

    def read(revision_id):
        response = client.get(f"{base}/research-revisions/{revision_id}")
        assert response.status_code == 200, response.text
        return response.json()

    records = []
    citations = []
    for index, (source, original) in enumerate(zip(uploads, originals, strict=True)):
        current = client.get(f"{base}/files/{source['id']}").json()
        fragments = client.get(
            f"{base}/extractions/{current['current_extraction_id']}/fragments"
        ).json()
        citation = {
            "file_revision_id": source["revision_id"],
            "source_fragment_id": fragments["items"][0]["id"],
            "quoted_text": original,
        }
        response = client.post(
            f"{base}/research-results", headers=csrf, json={
                "request_key": f"record-{index}", "kind": "person", "verification": "unverified",
                "body": {"display_name": name}, "citations": [citation],
            },
        )
        assert response.status_code == 201, response.text
        citations.append(citation)
        records.append(response.json())

    first, second = [read(record["revision_id"]) for record in records]
    decision = {
        "decision": "different",
        "evidence": [
            {"revision_id": item["id"], "citation_id": item["citations"][0]["id"]}
            for item in (first, second)
        ],
    }
    result_path = f"{base}/research-results/{first['result_id']}"
    response = client.post(
        f"{result_path}/revisions", headers=csrf, json={
            "request_key": "confirmed-namesakes", "expected_version": records[0]["result_version"],
            "base_revision_id": first["id"], "verification": "user_asserted",
            "body": {**first["body"], "identity_review": decision}, "citations": [citations[0]],
        },
    )
    assert response.status_code == 201, response.text
    saved = read(response.json()["revision_id"])
    assert saved["body"]["identity_review"] == decision
    assert saved["verification"] == "unverified"
    assert {
        item["quoted_text"] for item in saved["citations"] if item["claim_key"] == "identity"
    } == set(originals)

    detach = client.delete(
        f"{base}/files/{uploads[1]['id']}", headers=csrf,
        params={"expected_version": uploads[1]["content_version"]},
    )
    assert detach.status_code == 200, detach.text
    historical = read(saved["id"])
    assert historical["body"]["identity_review"] == decision
    assert historical["content_hash"] == saved["content_hash"]
    assert originals[1] not in str(historical)
    [unavailable] = [item for item in historical["citations"] if not item["source_available"]]
    assert unavailable["claim_key"] == "identity" and unavailable["quoted_text"] == ""
    assert unavailable["file_revision_id"] == uploads[1]["revision_id"]
    assert unavailable["locator"]["kind"] == "paragraph"
    original_path = f"{base}/file-revisions/{uploads[1]['revision_id']}/original"
    assert client.get(original_path).status_code == 404
    assert client.get(f"{base}/research-results/{second['result_id']}").json()[
        "current_revision_id"
    ] == second["id"]


@pytest.mark.parametrize("judgment", ["different", "unknown"])
def test_event_stage_review_has_its_own_citations_and_does_not_change_the_year(
    api, monkeypatch, judgment,
):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    project = _project(client, _register(client), "Event stages")
    base = f"/api/v1/projects/{project}"
    csrf = {CSRF_HEADER: _csrf(client)}
    quotes = (
        "地方志：旧桥初建于1886年。",
        "校勘札记：旧桥初建于1892年。",
        "碑文：旧桥复建于1930年。",
    )
    files = []
    for index, quote in enumerate(quotes):
        upload = client.post(
            f"{base}/files", headers=csrf, content=quote.encode(),
            params={"filename": f"桥史原件{index}.txt", "request_key": f"bridge-source-{index}"},
        )
        assert upload.status_code == 201, upload.text
        files.append(upload.json())
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 3, "failed": 0}

    def read(revision_id):
        response = client.get(f"{base}/research-revisions/{revision_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def evidence(revision, file):
        cite = next(item for item in revision["citations"] if (
            item["file_revision_id"] == file["revision_id"] and item["claim_key"] != "event_stage"
        ))
        return {"revision_id": revision["id"], "citation_id": cite["id"]}

    results = []
    for index, (file, quote) in enumerate(zip(files, quotes, strict=True)):
        item = client.get(f"{base}/files/{file['id']}").json()
        fragments = client.get(
            f"{base}/extractions/{item['current_extraction_id']}/fragments"
        ).json()["items"]
        response = client.post(
            f"{base}/research-results", headers=csrf, json={
                "request_key": f"bridge-event-{index}", "kind": "event",
                "verification": "unverified",
                "body": {"description": f"旧桥研究说法 {index + 1}"},
                "citations": [{
                    "file_revision_id": file["revision_id"],
                    "source_fragment_id": fragments[0]["id"],
                    "quoted_text": quote,
                }],
            },
        )
        assert response.status_code == 201, response.text
        results.append((response.json(), read(response.json()["revision_id"])))
    (initial, first), (_, alternative), (_, later) = results
    target = f"{base}/research-results/{initial['result_id']}"
    time_review = {
        "stage": "first_build", "year": "1886", "choice": "first",
        "evidence": [evidence(first, files[0]), evidence(alternative, files[1])],
    }

    def append(receipt, body, key):
        return client.post(f"{target}/revisions", headers=csrf, json={
            "request_key": key, "expected_version": receipt["result_version"],
            "base_revision_id": receipt["revision_id"], "verification": "user_asserted",
            "body": body, "citations": [],
        })

    accepted = append(initial, {**first["body"], "time_review": time_review}, "bridge-date")
    assert accepted.status_code == 201, accepted.text
    dated = read(accepted.json()["revision_id"])
    assert dated["body"]["time"]["start"] == "1886"
    note = {
        "decision": judgment, "evidence": [evidence(dated, files[0]), evidence(later, files[2])],
    }
    body = {**dated["body"], "event_stage_review": note}
    mixed = append(accepted.json(), {**body, "time": None}, "try-changing-date-with-stage")
    assert mixed.status_code == 409
    assert mixed.json()["code"] == "RESEARCH_EVENT_STAGE_SAVE_TEXT_FIRST"
    assert client.get(target).json()["current_revision_id"] == dated["id"]
    saved = append(accepted.json(), body, "bridge-stage")
    assert saved.status_code == 201, saved.text
    assert append(accepted.json(), body, "bridge-stage").json() == saved.json()
    saved_version = read(saved.json()["revision_id"])
    assert saved_version["body"] == body and saved_version["verification"] == dated["verification"]
    assert read(dated["id"]) == dated
    assert read(later["id"]) == later
    assert client.get(f"{base}/research-results/{later['result_id']}").json()[
        "current_revision_id"
    ] == later["id"]

    stage = [item for item in saved_version["citations"] if item["claim_key"] == "event_stage"]
    assert {item["quoted_text"] for item in stage} == {quotes[0], quotes[2]}
    assert {item["file_revision_id"] for item in stage} == {
        files[0]["revision_id"], files[2]["revision_id"],
    }
    original = f"{base}/file-revisions/{files[2]['revision_id']}/original"
    assert client.get(original).status_code == 200
    for file in [files[0], files[2]]:
        detached = client.delete(
            f"{base}/files/{file['id']}", headers=csrf,
            params={"expected_version": file["content_version"]},
        )
        assert detached.status_code == 200, detached.text
    historical = read(saved_version["id"])
    assert historical["content_hash"] == saved_version["content_hash"]
    assert historical["body"] == body
    unavailable = [item for item in historical["citations"] if not item["source_available"]]
    assert {item["claim_key"] for item in unavailable} == {"time", "event_stage"}
    assert all(item["quoted_text"] == "" and item["locator"]["kind"] == "paragraph"
               for item in unavailable)
    assert quotes[0] not in str(historical) and quotes[2] not in str(historical)
    assert client.get(original).status_code == 404
    assert not read(later["id"])["citations"][0]["quoted_text"]
    assert append(accepted.json(), body, "bridge-stage").json() == saved.json()
