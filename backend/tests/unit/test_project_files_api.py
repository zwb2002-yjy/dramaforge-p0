"""HTTP source lifecycle through the real durable background processing entry."""

from __future__ import annotations

import asyncio
import os
import subprocess
from uuid import UUID

from app.access.models import User, Workspace
from app.api.v1 import knowledge as project_files
from app.assets import project_files as source_service
from app.assets.project_files import ProjectFileService
from app.assets.source_processors import ocr
from app.shared.security import CSRF_HEADER
from app.storage.minio_store import InMemoryObjectStore
from app.workers import project_files as source_worker
from app.workers.project_files import process_project_files
from PIL import Image, ImageDraw, ImageFont
from test_director_turn_api import _csrf, _project, _register
from test_director_turn_api import api as api
from test_project_files import _pdf_pages


def test_http_upload_background_extract_versions_unlink_and_scope(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    uploaded_files = []
    streamed_reads = []
    put_file = store.put_file
    iter_bytes = store.iter_bytes

    async def upload_file(**kwargs):
        uploaded_files.append(kwargs["object_key"])
        return await put_file(**kwargs)

    async def stream_original(**kwargs):
        streamed_reads.append(kwargs["object_key"])
        async for chunk in iter_bytes(**kwargs):
            yield chunk

    monkeypatch.setattr(store, "put_file", upload_file)
    monkeypatch.setattr(store, "iter_bytes", stream_original)
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Sources")
    other = _project(client, workspace, "Other sources")
    path = f"/api/v1/projects/{project}/files"
    query = {"filename": "地方志.txt", "request_key": "upload-once"}
    original = "古桥\n\n年代待核实".encode()
    assert client.post(path, params=query, content=original).status_code == 403
    response = client.post(
        path, params=query, content=original, headers={CSRF_HEADER: _csrf(client)}
    )
    assert response.status_code == 201, response.text
    source = response.json()
    original_key = f"projects/{project}/sources/{source['content_hash']}"
    assert uploaded_files == [original_key]
    assert source["status"] == "pending" and source["source_available"]
    assert "object_key" not in source and "excerpts" not in source
    revision_path = f"/api/v1/projects/{project}/file-revisions/{source['revision_id']}"
    assert client.get(f"/api/v1/projects/{other}/files/{source['id']}").status_code == 404
    assert client.get(revision_path.replace(project, other)).status_code == 404
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 1, "failed": 0}
    # A new scanner invocation models a restarted worker: no completed work is redone.
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 0, "failed": 0}
    revision_read = client.get(revision_path).json()
    assert revision_read["source"]["status"] == "parsed"
    assert revision_read["source_available"] is True
    assert revision_read["extraction"]["attempt"] == 1
    current = client.get(f"/api/v1/projects/{project}/files/{source['id']}").json()
    assert current["current_extraction_id"] is not None
    extraction = client.get(
        f"/api/v1/projects/{project}/extractions/{current['current_extraction_id']}"
    ).json()
    assert extraction["extraction_schema_version"] == 2
    assert extraction["coverage"]["complete"] is True
    assert extraction["processor_evidence"]["coordinate_system"]["index_base"] == 0
    fragments_path = (
        f"/api/v1/projects/{project}/extractions/{current['current_extraction_id']}/fragments"
    )
    page = client.get(fragments_path, params={"limit": 1}).json()
    assert page["total"] == 2 and page["next_offset"] == 1
    assert page["items"][0]["locator"] == {
        "kind": "paragraph", "container_key": "text-lines", "paragraph_start": 0,
        "paragraph_end": 1, "char_start": 0, "char_end": len("古桥"),
    }
    assert page["items"][0]["text_content"] == "古桥"
    assert page["items"][0]["extraction_schema_version"] == 2
    assert page["items"][0]["evidence_meta"]["original_location"] == {"line": 1}
    second = client.get(fragments_path, params={"offset": 1}).json()
    assert second["items"][0]["locator"]["paragraph_start"] == 2
    assert client.get(fragments_path, params={"locator_kind": "table_cells"}).json()["items"] == []
    downloaded = client.get(revision_path + "/original")
    assert (
        downloaded.content == original and downloaded.headers["x-content-type-options"] == "nosniff"
    )
    assert downloaded.headers["content-disposition"].startswith("attachment;")
    assert streamed_reads == [original_key, original_key]
    replay = client.post(path, params=query, content=original, headers={CSRF_HEADER: _csrf(client)})
    assert replay.json()["revision_id"] == source["revision_id"]
    changed = client.post(
        path,
        params={**query, "request_key": "update", "file_id": source["id"], "expected_version": 1},
        content=b"Updated original",
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert changed.status_code == 201, changed.text
    assert changed.json()["content_version"] == 2
    assert client.get(revision_path + "/original").content == original
    assert (
        client.delete(
            path + "/" + source["id"],
            params={"expected_version": 1},
            headers={CSRF_HEADER: _csrf(client)},
        ).status_code
        == 409
    )
    detached = client.delete(
        path + "/" + source["id"],
        params={"expected_version": 2},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert detached.status_code == 200 and not detached.json()["source_available"]
    assert client.get(path).json() == []
    assert not client.get(revision_path).json()["source"]["source_available"]
    assert client.get(revision_path + "/original").status_code == 404
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 0, "failed": 0}


def test_pdf_without_ocr_language_keeps_readable_text_and_its_source(api, monkeypatch, tmp_path):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    # Keep the real executable installed, but expose no language packs.
    default_tessdata = os.environ.get("TESSDATA_PREFIX")
    language_dir = tmp_path / "no-languages"
    language_dir.mkdir()
    monkeypatch.setenv("TESSDATA_PREFIX", str(language_dir))
    assert ocr.executable() is not None
    workspace = _register(client)
    project = _project(client, workspace, "PDF coverage")
    root = f"/api/v1/projects/{project}"
    capabilities = client.get(f"{root}/source-capabilities").json()["components"]
    assert capabilities["pdf_text"] is True and capabilities["pdf_ocr"] is False

    text_pdf = tmp_path / "text.pdf"
    scan_pdf = tmp_path / "scan.pdf"
    mixed_pdf = tmp_path / "mixed.pdf"
    text_pdf.write_bytes(_pdf_pages(1))
    image = Image.new("RGB", (720, 180), "white")
    ImageDraw.Draw(image).text(
        (24, 40), "Scanned source", fill="black", font=ImageFont.load_default(size=56),
    )
    image.save(scan_pdf, resolution=150)
    subprocess.run(
        ["pdfunite", str(text_pdf), str(scan_pdf), str(text_pdf), str(mixed_pdf)],
        check=True, capture_output=True, timeout=20,
    )

    inputs: dict[str, str] = {}
    for pdf_path in (text_pdf, scan_pdf, mixed_pdf):
        response = client.post(
            f"{root}/files",
            params={"filename": pdf_path.name, "request_key": pdf_path.stem},
            content=pdf_path.read_bytes(),
            headers={CSRF_HEADER: _csrf(client), "Content-Type": "application/pdf"},
        )
        assert response.status_code == 201, response.text
        inputs[pdf_path.stem] = response.json()["revision_id"]

    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 2, "failed": 1}
    for pdf_path in (text_pdf, scan_pdf, mixed_pdf):
        revision_id = inputs[pdf_path.stem]
        path = f"{root}/file-revisions/{revision_id}"
        assert client.get(path + "/original").content == pdf_path.read_bytes()
        revision = client.get(path).json()
        if pdf_path == scan_pdf:
            assert revision["source"]["status"] == "failed"
            assert revision["source"]["error_code"] == "source_processor_unavailable"
            assert revision["extraction"] is None
            continue
        assert revision["source"]["status"] == "parsed"
        extraction = revision["extraction"]
        assert extraction["file_revision_id"] == revision_id
        complete = pdf_path == text_pdf
        assert extraction["coverage"]["complete"] is complete
        assert extraction["coverage"]["units_total"] == (1 if complete else 3)
        assert extraction["coverage"]["units_processed"] == (1 if complete else 2)
        assert extraction["coverage"]["omitted_units"] == (0 if complete else 1)
        assert extraction["coverage"]["omitted_page_numbers"] == ([] if complete else [2])
        assert extraction["coverage"]["omitted_reasons"] == (
            [] if complete else ["page_without_text_layer"]
        )
        extracts = f"{root}/extractions/{extraction['id']}"
        proof = client.get(extracts).json()["processor_evidence"]
        assert [tool["ref"] for tool in proof["processors"]] == ["pdftotext"]
        fragments = client.get(extracts + "/fragments").json()["items"]
        page_indices = [0] if complete else [0, 2]
        assert len(fragments) == len(page_indices)
        for index, fragment in zip(page_indices, fragments, strict=True):
            assert fragment["file_revision_id"] == revision_id
            assert fragment["extraction_method"] == "native_text"
            native_text = "Page 1\n\n"
            assert fragment["text_content"] == native_text
            assert fragment["locator"] == {
                "kind": "page_region", "page_start": index, "page_end": index + 1,
                "char_start": 0, "char_end": len(native_text),
            }

    if default_tessdata is None:
        monkeypatch.delenv("TESSDATA_PREFIX")
    else:
        monkeypatch.setenv("TESSDATA_PREFIX", default_tessdata)
    capability = client.get(f"{root}/source-capabilities").json()
    assert capability["components"]["pdf_ocr"] is True
    revision_path = f"{root}/file-revisions/{inputs['mixed']}"
    before = client.get(revision_path).json()
    first_extraction = before["extraction"]["id"]
    first_path = f"{root}/extractions/{first_extraction}"
    original_proof = client.get(first_path + "/fragments").json()
    neighbors = [f"{root}/file-revisions/{inputs[key]}" for key in ("text", "scan")]
    other_sources = [client.get(path).json() for path in neighbors]
    reparse = client.post(
        revision_path + "/reparse",
        json={
            "request_key": "mixed-ocr-recovered",
            "expected_file_version": before["source"]["version"],
            "expected_attempt": before["source"]["attempt"],
            "expected_extraction_id": first_extraction,
            "processor_profile_revision": capability["profile_revision"],
        },
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert reparse.status_code == 202, reparse.text
    assert client.get(revision_path).json()["extraction"] == before["extraction"]
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 1, "failed": 0}
    recovered = client.get(revision_path).json()["extraction"]
    assert recovered["id"] != first_extraction and recovered["coverage"]["complete"] is True
    assert recovered["coverage"]["omitted_page_numbers"] == []
    recovered_fragments = client.get(f"{root}/extractions/{recovered['id']}/fragments").json()
    assert [
        fragment["locator"]["page_start"] for fragment in recovered_fragments["items"]
        if fragment["extraction_method"] == "ocr"
    ] == [1]
    assert client.get(first_path + "/fragments").json() == original_proof
    assert client.get(revision_path + "/original").content == mixed_pdf.read_bytes()
    assert [client.get(path).json() for path in neighbors] == other_sources


def test_storage_failure_is_per_file_retry_is_fenced_and_upload_is_bounded(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Recovery")
    path = f"/api/v1/projects/{project}/files"

    def upload(key, data):
        response = client.post(
            path,
            params={"filename": "source.txt", "request_key": key},
            content=data,
            headers={CSRF_HEADER: _csrf(client)},
        )
        assert response.status_code == 201, response.text
        return response.json()

    broken = upload("broken", b"temporarily missing")
    good = upload("good", b"good original")
    key = f"projects/{project}/sources/{broken['content_hash']}"
    asyncio.run(store.delete_bytes(object_key=key))
    counts = asyncio.run(process_project_files(factory, store=store))
    assert counts == {"processed": 1, "failed": 1}
    assert client.get(path + "/" + good["id"]).json()["status"] == "parsed"
    failed = client.get(path + "/" + broken["id"]).json()
    assert failed["error_code"] == "source_processing_failed"
    asyncio.run(
        store.put_bytes(object_key=key, data=b"temporarily missing", mime_type="text/plain")
    )
    retry_path = f"/api/v1/projects/{project}/file-revisions/{broken['revision_id']}/retry"
    profile = client.get(
        f"/api/v1/projects/{project}/source-capabilities"
    ).json()["profile_revision"]
    retry_body = {
        "request_key": "retry-once",
        "expected_file_version": 1,
        "expected_attempt": 1,
        "processor_profile_revision": profile,
    }
    retried = client.post(retry_path, json=retry_body, headers={CSRF_HEADER: _csrf(client)})
    assert retried.status_code == 202, retried.text
    acceptance = retried.json()
    assert acceptance["accepted_attempt"] == 2 and acceptance["action"] == "retry"
    assert acceptance["file_revision_id"] == broken["revision_id"]
    assert len(acceptance["event_id"]) == 36
    # A drifted profile is refused before anything is accepted.
    drifted = client.post(
        retry_path,
        json={**retry_body, "request_key": "retry-drift", "processor_profile_revision": "0" * 64},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert drifted.status_code == 409
    assert drifted.json()["code"] == "SOURCE_PROFILE_DRIFT"
    # A stale basis is refused; the accepted attempt stays intact.
    stale = client.post(
        retry_path,
        json={**retry_body, "request_key": "retry-stale", "expected_attempt": 5},
        headers={CSRF_HEADER: _csrf(client)},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "SOURCE_STALE_ACCEPTANCE"

    async def old_worker_result():
        async with factory() as session:
            ws = await session.get(Workspace, UUID(workspace))
            actor = await session.get(User, ws.owner_user_id)
            session.info["selected_workspace_id"] = UUID(workspace)
            service = ProjectFileService(
                session, store=store, actor=actor, project_id=UUID(project)
            )
            await service.fail_extraction(UUID(broken["revision_id"]), expected_attempt=1)
            row = await service.extract(UUID(broken["revision_id"]), expected_attempt=1)
            assert row.status == "pending" and row.attempt == 2
            assert row.current_extraction_id is None
            await session.commit()

    asyncio.run(old_worker_result())
    assert asyncio.run(process_project_files(factory, store=store))["processed"] == 1
    replay = client.post(retry_path, json=retry_body, headers={CSRF_HEADER: _csrf(client)})
    assert replay.status_code == 202
    assert replay.json()["event_id"] == acceptance["event_id"]
    assert client.get(path + "/" + broken["id"]).json()["status"] == "parsed"
    assert client.get(path + "/" + broken["id"]).json()["attempt"] == 2
    monkeypatch.setattr(source_service, "source_upload_limit", lambda _filename: 2)
    files_before_limit = client.get(path).json()
    originals_before_limit = store.keys()
    oversized_request = {"filename": "large.txt", "request_key": "large"}
    headers = {CSRF_HEADER: _csrf(client)}
    oversized = client.post(path, params=oversized_request, content=b"too large", headers=headers)
    assert oversized.status_code == 413
    assert oversized.json()["code"] == "SOURCE_TOO_LARGE"
    assert client.get(path).json() == files_before_limit
    assert store.keys() == originals_before_limit
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 0, "failed": 0}
    # A size refusal did not consume the upload key. Only the accepted original
    # binds it, after which replay returns its exact revision.
    accepted = client.post(path, params=oversized_request, content=b"ok", headers=headers)
    assert accepted.status_code == 201
    repeated = client.post(path, params=oversized_request, content=b"ok", headers=headers)
    assert repeated.status_code == 201
    assert repeated.json()["revision_id"] == accepted.json()["revision_id"]
    assert len(client.get(path).json()) == len(files_before_limit) + 1


def test_blocked_failure_receipt_does_not_starve_later_files(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Blocked source")
    path = f"/api/v1/projects/{project}/files"
    rows = []
    originals = {}
    for key in ("first", "second", "third"):
        response = client.post(
            path,
            params={"filename": "source.txt", "request_key": key},
            content=key.encode(),
            headers={CSRF_HEADER: _csrf(client)},
        )
        assert response.status_code == 201
        rows.append(response.json())
        originals[rows[-1]["content_hash"]] = key.encode()
    rows.sort(key=lambda row: row["revision_id"])
    missing_key = f"projects/{project}/sources/{rows[0]['content_hash']}"
    asyncio.run(store.delete_bytes(object_key=missing_key))

    async def blocked_receipt(*args, **kwargs):
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(ProjectFileService, "fail_extraction", blocked_receipt)
        patch.setattr(source_worker, "FAILURE_RECEIPT_TIMEOUT_SECONDS", 0.01)
        cursor = source_worker.SourceScanCursor()
        counts = [
            asyncio.run(process_project_files(factory, store=store, limit=1, cursor=cursor))
            for _ in range(3)
        ]
        assert counts == [
            {"processed": 0, "failed": 1},
            {"processed": 1, "failed": 0},
            {"processed": 1, "failed": 0},
        ]
        assert asyncio.run(process_project_files(factory, store=store, limit=1, cursor=cursor)) == {
            "processed": 0,
            "failed": 0,
        }
        assert cursor.after_revision_id is None
    assert client.get(path + "/" + rows[0]["id"]).json()["status"] == "pending"
    assert client.get(path + "/" + rows[1]["id"]).json()["status"] == "parsed"
    assert client.get(path + "/" + rows[2]["id"]).json()["status"] == "parsed"
    asyncio.run(
        store.put_bytes(
            object_key=missing_key, data=originals[rows[0]["content_hash"]], mime_type="text/plain"
        )
    )
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 1, "failed": 0}


def test_fixed_pdf_flow_preserves_pause_and_reads_the_original_failure(api, monkeypatch):
    client, factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Fixed source flow")
    headers = {CSRF_HEADER: _csrf(client)}
    source_url = f"/api/v1/projects/{project}/files"
    query = {"filename": "broken.pdf", "request_key": "confirm-local-recognition"}
    original = b"%PDF-invalid"
    accepted = client.post(source_url, params=query, content=original, headers=headers)
    assert accepted.status_code == 201, accepted.text
    replay = client.post(source_url, params=query, content=original, headers=headers)
    assert replay.status_code == 201 and replay.json() == accepted.json()

    goals = f"/api/v1/projects/{project}/director/master-runs"
    goal, = client.get(goals).json()["items"]
    goal_url = f"{goals}/{goal['id']}"
    flow, = client.get(goal_url + "/business-flows").json()["items"]
    assert flow["definition_key"] == "source_extract_v1"
    assert goal["status"] == flow["status"] == "waiting"
    paused = client.post(
        goal_url + "/pause", json={"expected_revision": goal["revision"]}, headers=headers,
    )
    assert paused.status_code == 200, paused.text
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 0, "failed": 0}
    revision = f"/api/v1/projects/{project}/file-revisions/{accepted.json()['revision_id']}"
    assert client.get(revision).json()["source"]["status"] == "pending"

    resumed = client.post(
        goal_url + "/resume",
        json={"expected_revision": paused.json()["result_revision"]}, headers=headers,
    )
    assert resumed.status_code == 200, resumed.text
    assert asyncio.run(process_project_files(factory, store=store)) == {"processed": 0, "failed": 1}
    assert client.get(revision).json()["source"]["status"] == "failed"
    assert client.get(revision + "/original").content == original
    assert client.get(goal_url).json()["status"] == "failed"
    assert client.get(goal_url + "/business-flows").json()["items"][0]["status"] == "failed"


def test_source_capabilities_report_real_components_without_parsing(api, monkeypatch):
    client, _factory = api
    store = InMemoryObjectStore()
    monkeypatch.setattr(project_files, "get_object_store", lambda: store)
    workspace = _register(client)
    project = _project(client, workspace, "Capabilities")
    path = f"/api/v1/projects/{project}/source-capabilities"
    response = client.get(path)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(payload["profile_revision"]) == 64
    formats = {item["format"]: item for item in payload["formats"]}
    assert {"txt", "docx", "pdf", "xlsx", "image", "audio", "video"} <= set(formats)
    assert all(isinstance(item["available"], bool) for item in formats.values())
    assert formats["txt"]["available"] is True
    assert formats["pdf"]["max_bytes"] == 64 * 1024 * 1024
    assert formats["image"]["max_bytes"] == 32 * 1024 * 1024
    assert formats["audio"]["max_bytes"] == formats["video"]["max_bytes"] == 512 * 1024 * 1024
    assert formats["audio"]["max_duration_ms"] == formats["video"]["max_duration_ms"] == 3_600_000
    assert payload["components"]["native_text"] is True
    assert payload["auto_analysis"]["enabled"] is True
    assert payload["auto_analysis"]["requires_confirmation"] is True
    # Read-only: no extraction or upload rows are created by a capability query.
    assert client.get(path).json()["profile_revision"] == payload["profile_revision"]
    assert client.get(f"/api/v1/projects/{project}/files").json() == []
    unknown = f"{'0' * 8}-0000-0000-0000-000000000000"
    missing = client.get(f"/api/v1/projects/{unknown}/source-capabilities")
    assert missing.status_code == 404
