"""Immutable extraction snapshots: legacy conversion, RLS scope and append-only grants."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from app.access.models import Project, User, Workspace
from app.assets.project_files import ProjectFileService
from app.shared.db import set_rls_context
from app.shared.errors import NotFoundError
from app.storage.minio_store import InMemoryObjectStore
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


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
                await set_rls_context(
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
            await session.execute(text("SET LOCAL ROLE dramaforge_app"))
            await set_rls_context(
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
