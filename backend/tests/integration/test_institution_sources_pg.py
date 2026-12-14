"""Immutable extraction snapshots: legacy conversion, RLS scope and append-only grants."""

from __future__ import annotations

from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.assets.project_files import ProjectFileService, current_processor_profile
from app.shared.errors import NotFoundError
from app.storage.minio_store import InMemoryObjectStore
from app.workers.project_files import process_project_files
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from pg_support import pytestmark as pytestmark
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.media.test_source_processors import _png_bytes, _speech_wav, _video
from tests.unit.test_source_parser import _pdf_bytes, _xlsx_bytes, docx


@asynccontextmanager
async def source_database():
    name = f"dramaforge_sources_{uuid4().hex[:10]}"
    await _create_database(name)
    engine = create_async_engine(_async_url(name))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        _alembic(name)
        yield name, engine, factory
    finally:
        await engine.dispose()
        await _drop_database(name)


async def test_app_role_reads_only_its_project_and_cannot_rewrite_snapshots():
    async with source_database() as (name, engine, factory):
        async with factory() as session:
            owner = User(email=f"{uuid4()}@example.com", display_name="Owner", password_hash="x")
            other = User(email=f"{uuid4()}@example.com", display_name="Other", password_hash="x")
            session.add_all([owner, other])
            await session.flush()
            workspace = Workspace(name="机构", owner_user_id=owner.id)
            foreign_workspace = Workspace(name="其它", owner_user_id=other.id)
            session.add_all([workspace, foreign_workspace])
            await session.flush()
            first = Project(
                workspace_id=workspace.id, name="甲", aspect_ratio="16:9", budget_limit=0,
                work_type="single_comic",
            )
            second = Project(
                workspace_id=workspace.id, name="乙", aspect_ratio="16:9", budget_limit=0,
                work_type="single_comic",
            )
            session.add_all([first, second])
            await session.commit()
            ids = (owner.id, workspace.id, first.id, second.id)
            store = InMemoryObjectStore()
            extractions = []
            for project_id, body in ((first.id, b"alpha\n\nbeta"), (second.id, b"other project")):
                await select_access_scope(
                    session, user_id=owner.id, workspace_id=workspace.id, project_id=project_id,
                )
                session.info["selected_workspace_id"] = workspace.id
                actor = await session.get(User, owner.id)
                service = ProjectFileService(
                    session, store=store, actor=actor, project_id=project_id,
                )
                revision = await service.upload(
                    filename="source.txt", data=body, mime_type="text/plain",
                    request_key=f"upload-{project_id}",
                )
                await service.extract(revision.id)
                extractions.append((project_id, revision.current_extraction_id))
            await session.commit()
        async with factory() as session:
            await select_access_scope(
                session, user_id=ids[0], workspace_id=ids[1], project_id=ids[2],
            )
            session.info["selected_workspace_id"] = ids[1]
            actor = await session.get(User, ids[0])
            service = ProjectFileService(
                session, store=InMemoryObjectStore(), actor=actor, project_id=ids[2],
            )
            visible = await service.read_extraction(extractions[0][1])
            assert visible.project_id == ids[2]
            with pytest.raises(NotFoundError):
                await service.read_extraction(extractions[1][1])
            # Append-only: the runtime role holds no UPDATE/DELETE on evidence.
            for statement in (
                "UPDATE source_fragments SET text_content='rewritten'",
                "DELETE FROM source_fragments",
                "UPDATE source_extractions SET coverage='{}'::jsonb",
            ):
                with pytest.raises(ProgrammingError):
                    async with session.begin_nested():
                        await session.execute(text(statement))


async def test_mixed_archive_recovers_one_original_at_a_time_across_worker_sessions(tmp_path):
    # Use the same local processor samples as the format tests, now through the dispatcher,
    # immutable revisions and PG fragment reads. CSV recovery is exercised in the browser.
    samples = {
        "record.pdf": (b"%PDF", "source_pdf_invalid", _pdf_bytes("Bridge"), "page_region"),
        "record.docx": (
            b"PK\x03\x04broken-docx", "source_docx_invalid",
            docx("<w:p><w:r><w:t>古桥</w:t></w:r></w:p>"), "paragraph",
        ),
        "notice.txt": (b"\xff", "source_encoding_unsupported", "古桥".encode(), "paragraph"),
        "archive.xlsx": (
            b"PK\x03\x04broken-xlsx", "source_xlsx_invalid", _xlsx_bytes(), "table_cells",
        ),
        "tablet.png": (b"\x89PNG\r\n\x1a\n", "source_image_invalid", _png_bytes(), "image_region"),
        "interview.wav": (
            b"broken audio", "source_media_invalid",
            _speech_wav(tmp_path).read_bytes(), "time_range",
        ),
        "tour.mp4": (
            b"broken video", "source_media_invalid", _video(tmp_path).read_bytes(), "image_region",
        ),
    }
    store = InMemoryObjectStore()
    async with source_database() as (_, __, factory):
        async with factory() as db:
            owner = User(email=f"{uuid4()}@example.com", display_name="Owner", password_hash="x")
            db.add(owner)
            await db.flush()
            space = Workspace(name="档案室", owner_user_id=owner.id)
            db.add(space)
            await db.flush()
            project = Project(
                workspace_id=space.id, name="古桥", aspect_ratio="16:9", budget_limit=0,
                work_type="animation_promo",
            )
            db.add(project)
            await db.commit()

        @asynccontextmanager
        async def files():
            async with factory() as db:
                await select_access_scope(
                    db, user_id=owner.id, workspace_id=space.id, project_id=project.id,
                )
                db.info["selected_workspace_id"] = space.id
                yield ProjectFileService(
                    db, store=store, actor=await db.get(User, owner.id), project_id=project.id,
                )
                await db.commit()

        async with files() as service:
            damaged = {}
            for name, (invalid, _, _, _) in samples.items():
                damaged[name] = await service.upload(
                    filename=name, data=invalid, mime_type="application/octet-stream",
                    request_key=f"damaged-{name}",
                )
            index = await service.upload(
                filename="index.txt", data=b"Bridge archive", mime_type="text/plain",
                request_key="valid-index",
            )
        assert await process_project_files(factory, store=store, limit=20) == {
            "processed": 1, "failed": len(samples),
        }
        async with files() as service:
            _, ready = await service.read_revision(index.id)
            assert ready.status == "parsed" and ready.current_extraction_id is not None
            snapshots = {index.id: ready.current_extraction_id}

        for name, (_, error, data, location) in samples.items():
            async with files() as service:
                item, failed = await service.read_revision(damaged[name].id)
                assert (failed.status, failed.error_code) == ("failed", error), name
                assert failed.current_extraction_id is None and failed.attempt == 1
                repaired = await service.upload(
                    filename=name, data=data, mime_type="application/octet-stream",
                    request_key=f"corrected-{name}", file_id=item.id, expected_version=item.version,
                )
                assert repaired.number == 2 and repaired.content_hash == sha256(data).hexdigest()
            if name == "tour.mp4":
                # A storage outage needs a retry of this revision, not a third upload.
                await store.delete_bytes(object_key=repaired.object_key)
                assert await process_project_files(factory, store=store) == {
                    "processed": 0, "failed": 1,
                }
                await store.put_bytes(
                    object_key=repaired.object_key, data=data, mime_type="application/octet-stream",
                )
                async with files() as service:
                    item, failed = await service.read_revision(repaired.id)
                    assert failed.error_code == "source_processing_failed"
                    accepted = await service.accept_extraction(
                        failed.id, action="retry", request_key="resume-tour",
                        expected_file_version=item.version, expected_attempt=1,
                        expected_extraction_id=None,
                        processor_profile_revision=current_processor_profile(),
                    )
                    assert accepted.accepted_attempt == 2
                async with files() as service:
                    await service.fail_extraction(repaired.id, expected_attempt=1)
                    stale = await service.extract(repaired.id, expected_attempt=1)
                    assert stale.status == "pending" and stale.current_extraction_id is None
            assert await process_project_files(factory, store=store) == {
                "processed": 1, "failed": 0,
            }, name
            async with files() as service:
                _, current = await service.read_current(repaired.file_id)
                assert current.id == repaired.id and current.status == "parsed", name
                evidence = await service.read_extraction(current.current_extraction_id)
                assert evidence.file_revision_id == current.id and evidence.coverage["complete"]
                assert evidence.attempt == current.attempt == (2 if name == "tour.mp4" else 1)
                fragments, total = await service.list_fragments(evidence.id)
                assert total == len(fragments) > 0 and all(
                    part.file_revision_id == repaired.id and part.extraction_id == evidence.id
                    for part in fragments
                )
                assert location in {part.locator_kind for part in fragments}, name
                text = "".join(part.text_content for part in fragments).lower()
                if name.endswith((".wav", ".mp4")):
                    assert "bridge" in text
                    assert any(
                        part.locator_kind == "time_range"
                        and part.locator["start_ms"] < part.locator["end_ms"]
                        for part in fragments
                    )
                elif name.endswith(".pdf"):
                    assert "bridge" in text and fragments[0].locator["page_start"] == 0
                else:
                    assert "古桥" in "".join(text.split()), name
                snapshots[current.id] = evidence.id

        assert await process_project_files(factory, store=store) == {"processed": 0, "failed": 0}
        async with files() as service:
            for revision_id, extraction_id in snapshots.items():
                _, revision = await service.read_revision(revision_id)
                assert revision.current_extraction_id == extraction_id
            for name, original in damaged.items():
                _, failed = await service.read_revision(original.id)
                assert failed.error_code == samples[name][1]
                assert failed.current_extraction_id is None
