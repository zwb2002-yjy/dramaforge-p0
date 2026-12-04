"""Project permissions, immutable destination revisions and policy head integrity."""

from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from app.access.egress_models import (
    ProjectEgressPolicyHead,
    ProviderDestinationRevision,
)
from app.access.guard import select_access_scope
from app.access.models import Project, User, Workspace
from app.access.project_data_policy import ProjectDataPolicy
from app.providers.destinations import DestinationService
from app.shared.errors import ForbiddenError, NotFoundError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_director_turn_lifecycle_pg import _alembic, _async_url, _create_database, _drop_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


@asynccontextmanager
async def egress_database():
    name = f"dramaforge_egress_{uuid4().hex[:10]}"
    await _create_database(name)
    engine = create_async_engine(_async_url(name))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        _alembic(name)
        yield name, engine, factory
    finally:
        await engine.dispose()
        await _drop_database(name)


async def test_policy_scope_append_only_grants_and_head_composite_fk():
    async with egress_database() as (name, engine, factory):
        async with factory() as session:
            owner = User(email=f"{uuid4()}@example.com", display_name="O", password_hash="x")
            other = User(email=f"{uuid4()}@example.com", display_name="X", password_hash="x")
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
            foreign = Project(
                workspace_id=foreign_workspace.id, name="丙", aspect_ratio="16:9",
                budget_limit=0, work_type="single_comic",
            )
            session.add_all([first, second, foreign])
            await session.commit()
            ids = {
                "owner": owner.id, "other": other.id, "workspace": workspace.id,
                "foreign_workspace": foreign_workspace.id, "first": first.id,
                "second": second.id, "foreign": foreign.id,
            }
            session.info["selected_workspace_id"] = workspace.id
            revision = await ProjectDataPolicy(
                session, actor=owner, project=first,
            ).put(
                expected_revision=0, mode="local_only",
                allowed_destination_revision_ids=[], allowed_purposes=[],
            )
            await session.commit()
            revision_id = revision.id
        async with factory() as session:
            await select_access_scope(
                session, user_id=ids["owner"], workspace_id=ids["workspace"],
                project_id=ids["second"],
            )
            policy = ProjectDataPolicy(session, actor=owner, project=second)
            assert (await policy.read())["revision"] == 0
            assert await policy.head() is None
            with pytest.raises(NotFoundError):
                await ProjectDataPolicy(session, actor=owner, project=first).read()
            with pytest.raises(NotFoundError):
                await ProjectDataPolicy(session, actor=owner, project=first).put(
                    expected_revision=1, mode="current",
                    allowed_destination_revision_ids=[], allowed_purposes=[],
                )
            await session.rollback()
        async with factory() as session:
            await select_access_scope(
                session, user_id=ids["owner"], workspace_id=ids["workspace"],
                project_id=ids["first"],
            )
            policy = ProjectDataPolicy(session, actor=owner, project=first)
            assert (await policy.current()).id == revision_id
            head = await policy.head()
            assert head is not None and head.current_revision_id == revision_id
            # Revisions are append-only; the head may move but never be deleted.
            for statement in (
                "UPDATE project_egress_policy_revisions SET mode = 'current'",
                "DELETE FROM project_egress_policy_revisions",
                "DELETE FROM project_egress_policy_heads",
            ):
                with pytest.raises(ProgrammingError):
                    async with session.begin_nested():
                        await session.execute(text(statement))
            async with session.begin_nested():
                await session.execute(text("UPDATE project_egress_policy_heads SET revision = 2"))
            await session.rollback()
        async with factory() as session:
            # A head can never point at another project's revision (deferred FK).
            with pytest.raises((IntegrityError, DBAPIError)):
                session.add(ProjectEgressPolicyHead(
                    project_id=ids["second"], current_revision_id=revision_id, revision=1,
                ))
                await session.flush()
                await session.commit()
            await session.rollback()


async def test_destination_workspace_scope_and_append_only():
    async with egress_database() as (name, engine, factory):
        async with factory() as session:
            owner = User(email=f"{uuid4()}@example.com", display_name="O", password_hash="x")
            other = User(email=f"{uuid4()}@example.com", display_name="X", password_hash="x")
            session.add_all([owner, other])
            await session.flush()
            workspace = Workspace(name="机构", owner_user_id=owner.id)
            foreign_workspace = Workspace(name="其它", owner_user_id=other.id)
            session.add_all([workspace, foreign_workspace])
            await session.flush()
            row = ProviderDestinationRevision(
                workspace_id=workspace.id, binding_ref=str(uuid4()), revision=1,
                origin_expected_revision=0, upstream_origin="http://litellm-proxy:4000",
                processing_location="local", purposes=["director_text"],
                declaration_hash="a" * 64, configuration_hash="b" * 64,
                route_manifest={"schema_version": 1}, location_evidence={},
                created_by=owner.id,
            )
            session.add(row)
            await session.commit()
            ids = {
                "owner": owner.id, "other": other.id,
                "workspace": workspace.id, "foreign_workspace": foreign_workspace.id,
                "destination": row.id,
            }
        async with factory() as session:
            await select_access_scope(
                session, user_id=ids["other"], workspace_id=ids["foreign_workspace"],

            )
            destinations = DestinationService(session, actor=other, workspace=foreign_workspace)
            assert await destinations.list_destinations() == []
            with pytest.raises(NotFoundError):
                await destinations.get_destination(row.id)
            with pytest.raises(ForbiddenError):
                foreign_view = DestinationService(session, actor=other, workspace=workspace)
                await foreign_view.list_destinations()
            await session.rollback()
        async with factory() as session:
            await select_access_scope(
                session, user_id=ids["owner"], workspace_id=ids["workspace"],
            )
            destinations = DestinationService(session, actor=owner, workspace=workspace)
            assert [item.id for item in await destinations.list_destinations()] == [row.id]
            assert (await destinations.get_destination(row.id)).id == row.id
            for statement in (
                "UPDATE provider_destination_revisions SET processing_location = 'external'",
                "DELETE FROM provider_destination_revisions",
            ):
                with pytest.raises(ProgrammingError):
                    async with session.begin_nested():
                        await session.execute(text(statement))
            await session.rollback()


async def test_director_submission_cannot_overtake_uncommitted_local_policy():
    import asyncio

    from app.director.text_transport import director_egress_decision

    async with egress_database() as (_, __, factory), factory() as writer, factory() as reader:
        owner = User(email=f"{uuid4()}@example.com", display_name="Owner", password_hash="x")
        writer.add(owner)
        await writer.flush()
        workspace = Workspace(name="fixture", owner_user_id=owner.id)
        writer.add(workspace)
        await writer.flush()
        project = Project(
            workspace_id=workspace.id,
            name="灯会",
            aspect_ratio="16:9",
            budget_limit=0,
            work_type="single_comic",
        )
        writer.add(project)
        await writer.commit()
        await ProjectDataPolicy(writer, actor=owner, project=project).put(
            expected_revision=0,
            mode="local_only",
            allowed_destination_revision_ids=[],
            allowed_purposes=[],
        )
        await select_access_scope(
            reader, user_id=owner.id, workspace_id=workspace.id, project_id=project.id
        )
        visible = await reader.get(Project, project.id)
        assert visible is not None
        task = asyncio.create_task(director_egress_decision(reader, project=visible, resolution={}))
        try:
            done, _pending = await asyncio.wait({task}, timeout=0.2)
            assert not done
        finally:
            await writer.commit()
            decision = await asyncio.wait_for(task, timeout=5)
        assert not decision.allowed and decision.reason_code == "EGRESS_LOCAL_ONLY"
        assert decision.policy_revision == 1
