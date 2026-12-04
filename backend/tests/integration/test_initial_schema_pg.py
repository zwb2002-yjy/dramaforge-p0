"""PostgreSQL contracts beyond what Alembic can compare to ORM metadata."""

from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest
from app.director.runtime.checkpoint import SUPPORTED_CHECKPOINT_VERSION
from test_director_turn_lifecycle_pg import _admin_url, _alembic, _create_database, _drop_database
from test_director_turn_lifecycle_pg import pytestmark as pytestmark


@pytest.mark.asyncio
async def test_initial_schema_keeps_postgresql_invariants() -> None:
    dbname = f"initial_schema_{uuid4().hex[:12]}"
    await _create_database(dbname)
    try:
        _alembic(dbname)
        connection = await asyncpg.connect(f"{_admin_url().rsplit('/', 1)[0]}/{dbname}")
        try:
            assert not await connection.fetchval("""
                SELECT EXISTS (
                    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname IN ('public', 'director_runtime_checkpoints')
                      AND (c.relrowsecurity OR c.relforcerowsecurity)
                )
            """)
            assert not await connection.fetchval("""
                SELECT EXISTS (
                    SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'app' AND p.prosecdef
                )
            """)
            assert await connection.fetchval("""
                SELECT array_agg(v ORDER BY v)
                FROM director_runtime_checkpoints.checkpoint_migrations
            """) == list(range(SUPPORTED_CHECKPOINT_VERSION + 1))
            assert await connection.fetchval("""
                SELECT tgdeferrable AND tginitdeferred FROM pg_trigger
                WHERE tgname = 'validate_cross_context_provenance'
                  AND tgrelid = 'artifact_source_uses'::regclass
            """)
            assert dict(await connection.fetch("""
                SELECT conname, confdeltype FROM pg_constraint WHERE contype = 'f'
                  AND conname IN ('fk_shot_human_locks_shot', 'fk_exports_episode')
            """)) == {"fk_shot_human_locks_shot": b"c", "fk_exports_episode": b"r"}
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await connection.execute("TRUNCATE director_business_flow_step_attempts CASCADE")
            await assert_profile_uniqueness(connection)
        finally:
            await connection.close()
    finally:
        await _drop_database(dbname)


async def assert_profile_uniqueness(connection: asyncpg.Connection) -> None:
    owner = await connection.fetchval("""
        INSERT INTO users (email, display_name, password_hash)
        VALUES ($1, 'Owner', 'not-a-password') RETURNING id
    """, f"baseline-{uuid4()}@example.test")
    workspace = await connection.fetchval("""
        INSERT INTO workspaces (owner_user_id, name)
        VALUES ($1, 'Profiles') RETURNING id
    """, owner)
    insert_profile = """
        INSERT INTO production_model_profiles (id, workspace_id, name, created_by, updated_by)
        VALUES ($1, $2, 'Default', $3, $3)
    """
    await connection.execute(insert_profile, uuid4(), workspace, owner)
    with pytest.raises(asyncpg.UniqueViolationError) as duplicate:
        await connection.execute(insert_profile, uuid4(), workspace, owner)
    assert duplicate.value.constraint_name == "uq_model_profile_workspace_name_null_project"
