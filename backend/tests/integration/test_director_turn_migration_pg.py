"""Upgrade a populated Director installation and check its PostgreSQL contracts."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from hashlib import sha256
from pathlib import Path

import asyncpg
import pytest
from app.maintenance.backup_manifest import (
    BucketMember,
    DatabaseMember,
    DeploymentMember,
    build_manifest,
)
from app.maintenance.backup_runner import dump_database, pg_client_environment, plan_commands
from app.maintenance.restic_repository import ResticRepository, seal_bundle
from pg_support import alembic_head, env_target
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

BACKEND = Path(__file__).resolve().parents[2]
DB_USER = os.environ.get("TEST_PG_USER", "dramaforge")
DB_PASSWORD = os.environ.get("TEST_PG_PASSWORD", "dramaforge")


def _pg_host() -> str:
    return env_target()[0]


def _pg_port() -> str:
    return env_target()[1]


def _admin_url() -> str:
    return os.environ.get(
        "TEST_PG_ADMIN_URL",
        f"postgresql://{DB_USER}:{DB_PASSWORD}@{_pg_host()}:{_pg_port()}/postgres",
    )


def _sync_url(dbname: str) -> str:
    return f"postgresql+psycopg://{DB_USER}:{DB_PASSWORD}@{_pg_host()}:{_pg_port()}/{dbname}"


def _async_url(dbname: str) -> str:
    return f"postgresql+asyncpg://{DB_USER}:{DB_PASSWORD}@{_pg_host()}:{_pg_port()}/{dbname}"


def _pg_available() -> bool:
    try:
        engine = create_engine(_sync_url("dramaforge"), connect_args={"connect_timeout": 2})
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        engine.dispose()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    os.environ.get("TEST_PG_ENABLED") != "1" or not _pg_available(),
    reason="requires the explicitly configured isolated PostgreSQL quality target",
)


async def _create_database(name: str) -> None:
    connection = await asyncpg.connect(_admin_url())
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()


async def _drop_database(name: str) -> None:
    connection = await asyncpg.connect(_admin_url())
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


def _alembic(dbname: str, *args: str, error: str | None = None) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = _async_url(dbname)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if error is None:
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0 and error in result.stderr, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_populated_director_upgrade_preserves_history_and_turn_constraints(tmp_path) -> None:
    dbname = f"dramaforge_director_turn_{uuid.uuid4().hex[:8]}"
    try:
        await _create_database(dbname)
        _alembic(dbname, "upgrade", "0001_initial_schema")
        engine = create_engine(_sync_url(dbname))
        ids = {key: uuid.uuid4() for key in ("user", "workspace", "project", "scope", "thread")}
        revision = text("SELECT version_num FROM alembic_version")
        turn_evidence = text("""
            SELECT id, thread_id, status, context_hash, output_hash, output_snapshot
            FROM director_turns WHERE project_id=:project AND request_key='request-unique'
        """)
        transcript = text("""
            SELECT id, thread_id, turn_id, ordinal, role, content, metadata, created_at
            FROM director_messages WHERE thread_id=:thread ORDER BY ordinal
        """)
        checkpoint = text("""
            SELECT checkpoint, metadata FROM director_runtime_checkpoints.checkpoints
            WHERE thread_id=:checkpoint_thread AND checkpoint_id='historical'
        """)
        with engine.begin() as connection:
            assert connection.scalar(revision) == "0001_initial_schema"
            assert connection.scalar(text(
                "SELECT to_regclass('public.ix_director_messages_content_fts')"
            )) is None
            connection.execute(
                text(
                    "INSERT INTO users (id,email,display_name,password_hash) "
                    "VALUES (:id,:email,'Director','x')"
                ),
                {"id": ids["user"], "email": f"turn-{uuid.uuid4().hex}@example.com"},
            )
            connection.execute(
                text(
                    "INSERT INTO workspaces (id,owner_user_id,name) VALUES (:id,:owner,'Turn WS')"
                ),
                {"id": ids["workspace"], "owner": ids["user"]},
            )
            connection.execute(
                text(
                    "INSERT INTO projects "
                    "(id,workspace_id,name,aspect_ratio,budget_limit) "
                    "VALUES (:id,:workspace,'Turn Project','16:9',0)"
                ),
                {"id": ids["project"], "workspace": ids["workspace"]},
            )
            connection.execute(
                text(
                    "INSERT INTO director_threads "
                    "(id,project_id,created_by,scope_type,scope_entity_id,title) "
                    "VALUES (:thread,:project,:actor,'shot',:scope,'Historical discussion')"
                ),
                {**ids, "actor": ids["user"]},
            )
            turn_id = connection.scalar(text("""
                INSERT INTO director_turns
                  (workspace_id,project_id,actor_id,thread_id,scope_type,scope_entity_id,
                   request_key,context_hash,output_hash,status,turn_kind,output_snapshot)
                VALUES (:workspace,:project,:actor,:thread,'shot',:scope,
                        'request-unique',:context_hash,:output_hash,'completed','agent',
                        '{"answer":"已保留拱洞。"}')
                RETURNING id
            """), {**ids, "actor": ids["user"], "context_hash": "a" * 64, "output_hash": "b" * 64})
            connection.execute(text("""
                INSERT INTO director_messages
                  (thread_id,project_id,turn_id,ordinal,role,content,metadata)
                VALUES (:thread,:project,:turn,0,'user','请保留石桥拱洞。','{}'),
                       (:thread,:project,:turn,1,'assistant','已保留拱洞。','{"citations":[]}')
            """), {**ids, "turn": turn_id})
            checkpoint_thread = f"dramaforge:{ids['project']}:{turn_id}:{uuid.uuid4()}:epoch:1"
            connection.execute(text("""
                INSERT INTO director_runtime_checkpoints.checkpoints
                  (thread_id,checkpoint_id,checkpoint,metadata)
                VALUES (:checkpoint_thread,'historical',
                        jsonb_build_object('v', 2, 'channel_versions', '{}'::jsonb,
                                           'versions_seen', '{}'::jsonb),
                        jsonb_build_object('source', 'loop', 'step', 1))
            """), {"checkpoint_thread": checkpoint_thread})
            old_turn = connection.execute(turn_evidence, ids).one()
            old_messages = connection.execute(transcript, ids).all()
            old_checkpoint = connection.execute(
                checkpoint, {"checkpoint_thread": checkpoint_thread},
            ).one()

        async def archive_copy(label: str) -> None:
            with engine.connect() as connection:
                head = connection.scalar(revision)
                cluster = connection.scalar(text(
                    "SELECT system_identifier::text FROM pg_control_system()"
                ))
                expected_turn = connection.execute(turn_evidence, ids).one()
                expected_fragments = connection.execute(text(
                    "SELECT turn_id, digest, payload FROM director_request_fragments "
                    "WHERE project_id=:project ORDER BY digest"
                ), ids).all()
            staging, repository_path, restored = [tmp_path / f"{label}-{part}" for part in (
                "staging", "repository", "restored",
            )]
            for folder in (staging, repository_path, restored):
                folder.mkdir()
            password = tmp_path / f"{label}-key"
            password.write_text("synthetic-local-backup-passphrase", encoding="utf-8")
            manifest = build_manifest(
                databases=[
                    DatabaseMember(role="primary", server_identity=cluster, database=dbname,
                                   alembic_head=head),
                    DatabaseMember(role="checkpoint", server_identity=cluster, database=dbname,
                                   schema="director_runtime_checkpoints"),
                ],
                buckets=[
                    BucketMember(purpose="media", endpoint_identity="fixture", bucket="empty"),
                ],
                deployment=DeploymentMember(
                    app_image="sha256:" + "1" * 64, app_schema_version=head,
                ),
                objects=[],
            )
            source_dsn = _async_url(dbname).replace("postgresql+asyncpg://", "postgresql://", 1)
            for command in plan_commands(manifest=manifest, staging_dir=staging):
                assert dump_database(command, source_dsn=source_dsn) == 0
            seal_bundle(staging, manifest)
            repository = ResticRepository(repository=repository_path, password_file=password)
            repository.initialize_empty()
            receipt = repository.snapshot(staging)
            repository.restore_bundle(receipt, restored)
            copy_name = f"dramaforge_restore_{uuid.uuid4().hex[:10]}"
            await _create_database(copy_name)
            copy_engine = create_engine(_sync_url(copy_name))
            try:
                target_dsn = _async_url(copy_name).replace(
                    "postgresql+asyncpg://", "postgresql://", 1,
                )
                for member in ("primary", "checkpoint"):
                    result = subprocess.run(
                        ["pg_restore", "--exit-on-error", "--single-transaction", "--no-password",
                         "--dbname", copy_name, str(restored / f"{member}.dump")],
                        env=pg_client_environment(target_dsn, copy_name), capture_output=True,
                        text=True, check=False,
                    )
                    assert result.returncode == 0, result.stderr
                _alembic(copy_name, "upgrade", "head")
                with copy_engine.connect() as connection:
                    assert connection.scalar(revision) == alembic_head()
                    assert connection.execute(turn_evidence, ids).one() == expected_turn
                    assert connection.execute(transcript, ids).all() == old_messages
                    assert connection.execute(
                        checkpoint, {"checkpoint_thread": checkpoint_thread},
                    ).one() == old_checkpoint
                    assert connection.execute(text(
                        "SELECT turn_id, digest, payload FROM director_request_fragments "
                        "WHERE project_id=:project ORDER BY digest"
                    ), ids).all() == expected_fragments
            finally:
                copy_engine.dispose()
                await _drop_database(copy_name)

        # Exercise a real forward upgrade from the populated task-root revision.
        _alembic(dbname, "upgrade", "0005_director_task_root")
        root_id = old_messages[0].id
        with engine.begin() as connection:
            assert connection.scalar(revision) == "0005_director_task_root"
            connection.execute(text("""
                UPDATE director_turns SET task_root_message_id=:root WHERE id=:turn
            """), {"root": root_id, "turn": turn_id})

        _alembic(dbname, "upgrade", "0007_director_request_journal")
        execution_id = uuid.uuid4()
        with engine.begin() as connection:
            connection.execute(text("""
                UPDATE director_turns
                SET status='thinking', engine_version='langgraph:1.2.14:director-agent-v2',
                    state_schema_version='director-agent-v2', runtime_execution_id=:execution
                WHERE id=:turn
            """), {"turn": turn_id, "execution": execution_id})
        _alembic(dbname, "upgrade", "head", error="Settle 1 unfinished legacy Director turns")
        with engine.begin() as connection:
            assert connection.scalar(revision) == "0007_director_request_journal"
            assert connection.scalar(text(
                "SELECT status FROM director_turns WHERE id=:turn",
            ), {"turn": turn_id}) == "thinking"
            connection.execute(text(
                "UPDATE director_turns SET status='completed' WHERE id=:turn",
            ), {"turn": turn_id})

        await archive_copy("old-runtime")
        _alembic(dbname, "upgrade", "head")
        with engine.connect() as connection:
            assert connection.scalar(revision) == alembic_head()
            assert connection.scalar(text("""
                SELECT memory_promotions FROM director_threads WHERE id=:thread
            """), ids) == {}
            assert connection.scalar(text("""
                SELECT task_root_message_id FROM director_turns WHERE id=:turn
            """), {"turn": turn_id}) == root_id
            assert connection.execute(turn_evidence, ids).one() == old_turn
            prior_binding = connection.execute(text("""
                SELECT engine_version, state_schema_version, runtime_execution_id
                FROM director_turns WHERE id=:turn
            """), {"turn": turn_id}).one()
            assert tuple(prior_binding) == (
                "langgraph:1.2.14:director-agent-v2", "director-agent-v2", execution_id,
            )
            assert connection.execute(transcript, ids).all() == old_messages
            assert connection.execute(
                checkpoint, {"checkpoint_thread": checkpoint_thread},
            ).one() == old_checkpoint
            columns = set(connection.scalars(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='director_turns'"
            )))
            assert {
                "workspace_id", "project_id", "actor_id", "request_key", "context_hash",
                "model_resolution", "transport_record_id", "token_usage", "provider_cost",
                "output_hash", "status", "revision", "schema_repair_count",
            } <= columns
            indexes = dict(connection.execute(text("""
                SELECT indexname, indexdef FROM pg_indexes
                WHERE schemaname='public' AND tablename IN ('director_turns', 'director_messages')
            """)).tuples().all())
            assert {"ix_director_turns_scope", "ix_director_turns_status"} <= indexes.keys()
            assert "USING gin (to_tsvector('simple'::regconfig, content))" in indexes[
                "ix_director_messages_content_fts"
            ]
            assert "USING gin (content gin_trgm_ops)" in indexes[
                "ix_director_messages_content_trgm"
            ]
            assert connection.scalar(text("""
                SELECT id FROM director_messages
                WHERE thread_id=:thread AND content ILIKE '%石桥拱洞%'
            """), ids) == old_messages[0].id
        payload = '{"content":"same immutable request fragment","role":"user","weight":-0.0}'
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO director_request_fragments (turn_id, project_id, digest, payload)
                VALUES (:turn, :project, :digest, :payload)
            """), {"turn": turn_id, "project": ids["project"],
                   "digest": sha256(payload.encode()).hexdigest(), "payload": payload})
        await archive_copy("new-runtime")
        duplicate = text(
            "INSERT INTO director_turns "
            "(workspace_id,project_id,actor_id,scope_type,scope_entity_id,"
            "request_key,context_hash) "
            "VALUES (:workspace,:project,:actor,'shot',:scope,'request-unique',:hash)"
        )
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                duplicate,
                {
                    "workspace": ids["workspace"],
                    "project": ids["project"],
                    "actor": ids["user"],
                    "scope": uuid.uuid4(),
                    "hash": "b" * 64,
                },
            )
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE director_turns SET schema_repair_count=2 "
                    "WHERE project_id=:project AND request_key='request-unique'"
                ),
                {"project": ids["project"]},
            )
        engine.dispose()
    finally:
        await _drop_database(dbname)
