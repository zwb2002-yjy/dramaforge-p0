"""Project ownership, shared writer locks and guarded project intent on PostgreSQL."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.access.projects import ProjectService
from app.api.schemas.projects import (
    ProjectUpdate,
)
from app.api.v1.projects import (
    update_project,
)
from app.assets.models import Episode, ScriptDocument
from app.assets.script_import import import_script
from app.config import clear_settings_cache
from app.director.proposal_commands import ProposalCommandError, ProposalCommandRegistry
from app.events.models import EventLog, OutboxEvent
from app.shared.errors import AppError, ConflictError, NotFoundError
from app.workers.director import execute_agent_turn
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
)
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


@asynccontextmanager
async def project_database():
    name = f"dramaforge_institution_{uuid4().hex[:10]}"
    await _create_database(name)
    engine = create_async_engine(_async_url(name))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        _alembic(name)
        async with factory() as session:
            owner = User(email=f"{uuid4()}@example.com", display_name="Owner", password_hash="x")
            other = User(email=f"{uuid4()}@example.com", display_name="Other", password_hash="x")
            session.add_all([owner, other])
            await session.flush()
            workspace = Workspace(name="机构", owner_user_id=owner.id)
            foreign_workspace = Workspace(name="其它机构", owner_user_id=other.id)
            session.add_all([workspace, foreign_workspace])
            await session.flush()
            project = await ProjectService(session).create_project(
                workspace_id=workspace.id,
                actor=owner,
                name="单集作品",
                aspect_ratio="16:9",
                work_type="single_comic",
            )
            await session.commit()
            ids = (owner.id, workspace.id, project.id, other.id, foreign_workspace.id)
        yield factory, ids
    finally:
        await engine.dispose()
        await _drop_database(name)


async def app_scope(session, user_id, workspace_id, project_id):
    await select_access_scope(
        session,
        user_id=user_id,
        workspace_id=workspace_id,
        project_id=project_id,
    )
    session.info["selected_workspace_id"] = workspace_id
    actor = await session.get(User, user_id)
    assert actor is not None
    return actor


@pytest.mark.parametrize("writers", [("import", "import"), ("import", "apply"), ("apply", "apply")])
async def test_single_comic_concurrent_writers_have_one_episode_winner(writers):
    async with project_database() as (factory, ids):
        owner_id, workspace_id, project_id, _, _ = ids
        ready = asyncio.Queue()
        start = asyncio.Event()

        async def write(kind, number):
            async with factory() as session:
                actor = await app_scope(session, owner_id, workspace_id, project_id)
                await ready.put(number)
                await start.wait()
                try:
                    if kind == "import":
                        await import_script(
                            session,
                            project_id=project_id,
                            actor_id=owner_id,
                            actor=actor,
                            filename=f"episode-{number}.md",
                            text=(
                                f"# Episode {number} — Synthetic\n"
                                "## Scene 1 — Square / day\nSynthetic place\n"
                                "### Shot 1 — medium\nvisual: Synthetic scene\ndialogue: Hello\n"
                            ),
                        )
                    else:
                        await ProposalCommandRegistry(session, actor_id=owner_id).apply(
                            project_id=project_id,
                            command="story.upsert_episode",
                            payload={"episode_number": number, "title": "Synthetic"},
                            expected_target_version=None,
                        )
                    await session.commit()
                    return "accepted", kind
                except (ConflictError, ProposalCommandError) as exc:
                    assert exc.details["code"] == "PROJECT_STRUCTURE_CONFLICT"
                    await session.rollback()
                    return "refused", kind

        async with asyncio.TaskGroup() as tasks:
            attempts = [tasks.create_task(write(kind, i + 1)) for i, kind in enumerate(writers)]
            await asyncio.wait_for(ready.get(), timeout=10)
            await asyncio.wait_for(ready.get(), timeout=10)
            start.set()
        outcomes = [attempt.result() for attempt in attempts]
        assert sorted(status for status, _ in outcomes) == ["accepted", "refused"]
        winning_kind = next(kind for status, kind in outcomes if status == "accepted")
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(Episode)) == 1
            assert await session.scalar(select(func.count()).select_from(ScriptDocument)) == int(
                winning_kind == "import"
            )


async def test_project_cas_event_and_foreign_owner_refusal():
    async with project_database() as (factory, ids):
        owner_id, workspace_id, project_id, other_id, foreign_workspace_id = ids
        async with factory() as session:
            owner = await session.get(User, owner_id)
            other = await session.get(User, other_id)
            sibling_workspace = Workspace(name="第二工作空间", owner_user_id=owner_id)
            session.add(sibling_workspace)
            await session.flush()
            sibling = await ProjectService(session).create_project(
                workspace_id=sibling_workspace.id,
                actor=owner,
                name="宣传片",
                aspect_ratio="16:9",
                work_type="animation_promo",
            )
            foreign = await ProjectService(session).create_project(
                workspace_id=foreign_workspace_id,
                actor=other,
                name="他人的连续剧",
                aspect_ratio="16:9",
                work_type="serial_comic",
            )
            await session.commit()
            sibling_workspace_id, sibling_id, foreign_id = (
                sibling_workspace.id,
                sibling.id,
                foreign.id,
            )
        ready = asyncio.Queue()
        start = asyncio.Event()

        async def update(goal):
            async with factory() as session:
                actor = await app_scope(session, owner_id, workspace_id, project_id)
                await ready.put(goal)
                await start.wait()
                try:
                    result = await update_project(
                        project_id=project_id,
                        user=actor,
                        session=session,
                        _=None,
                        body=ProjectUpdate(expected_version=1, creative_goal=goal),
                    )
                    assert result.version == 2
                    return "accepted"
                except ConflictError as exc:
                    assert exc.details["code"] == "PROJECT_VERSION_CONFLICT"
                    await session.rollback()
                    return "refused"

        async with asyncio.TaskGroup() as tasks:
            attempts = [tasks.create_task(update(goal)) for goal in ("first", "second")]
            await asyncio.wait_for(ready.get(), timeout=10)
            await asyncio.wait_for(ready.get(), timeout=10)
            start.set()
        assert sorted(task.result() for task in attempts) == ["accepted", "refused"]
        async with factory() as session:
            project = await session.get(Project, project_id)
            assert project.version == 2 and project.creative_goal in {"first", "second"}
            event = (await session.scalars(select(EventLog))).one()
            outbox = (await session.scalars(select(OutboxEvent))).one()
            assert event.event_id == outbox.event_id
            assert event.payload["notice"]["project_version"] == 2
        for selected, visible, hidden in (
            (workspace_id, project_id, sibling_id),
            (sibling_workspace_id, sibling_id, project_id),
        ):
            async with factory() as session:
                actor = await app_scope(session, owner_id, selected, visible)
                service = ProjectService(session)
                assert (
                    await service.get_project_for_owner(project_id=visible, actor=actor)
                ).id == visible
                with pytest.raises(NotFoundError):
                    await service.get_project_for_owner(project_id=hidden, actor=actor)
                with pytest.raises(NotFoundError):
                    await service.get_project_for_owner(project_id=foreign_id, actor=actor)
        async with factory() as session:
            actor = await app_scope(session, other_id, foreign_workspace_id, foreign_id)
            service = ProjectService(session)
            with pytest.raises(NotFoundError):
                await service.get_project_for_owner(project_id=project_id, actor=actor)
            visible = await service.get_project_for_owner(
                project_id=foreign_id,
                actor=actor,
            )
            assert visible.id == foreign_id
            with pytest.raises(NotFoundError):
                await service.update_project(
                    project_id=project_id,
                    actor=actor,
                    expected_version=2,
                    updates={"creative_goal": "forbidden"},
                )


async def test_recovery_mode_rejects_new_project_and_director_work(monkeypatch):
    async with project_database() as (factory, ids), factory() as session:
        owner_id, workspace_id, project_id, _, _ = ids
        actor = await app_scope(session, owner_id, workspace_id, project_id)
        service = ProjectService(session)
        with monkeypatch.context() as settings:
            settings.setenv("RUNTIME_ADMISSION_MODE", "recovery_only")
            clear_settings_cache()
            try:
                project = await service.get_project_for_owner(project_id=project_id, actor=actor)
                with pytest.raises(AppError) as rejected:
                    await service.update_project(
                        project_id=project_id,
                        actor=actor,
                        expected_version=project.version,
                        updates={"creative_goal": "forbidden"},
                    )
                with pytest.raises(AppError) as worker_rejected:
                    await execute_agent_turn({}, str(uuid4()))
                assert rejected.value.status_code == worker_rejected.value.status_code == 409
                assert project.creative_goal == ""
            finally:
                clear_settings_cache()
