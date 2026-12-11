"""R4a PostgreSQL proof for one-winner DirectorTurn claim semantics."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from app.access.guard import select_access_scope
from app.director.turn_service import DirectorTurnService
from app.shared.errors import ConflictError
from pg_support import (
    _alembic,
    _async_url,
    _create_database,
    _drop_database,
    _sync_url,
)
from pg_support import (
    pytestmark as pytestmark,
)
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.mark.asyncio
async def test_only_one_postgres_worker_claims_and_restart_recovery_is_fail_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dbname = f"dramaforge_turn_claim_{uuid.uuid4().hex[:8]}"
    try:
        await _create_database(dbname)
        _alembic(dbname)
        ids = {
            key: uuid.uuid4()
            for key in ("user", "workspace", "project", "scope", "turn", "stale_turn")
        }
        sync_engine = create_engine(_sync_url(dbname))
        with sync_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (id,email,display_name,password_hash) "
                    "VALUES (:id,:email,'Director','x')"
                ),
                {"id": ids["user"], "email": f"turn-claim-{uuid.uuid4().hex}@example.com"},
            )
            connection.execute(
                text(
                    "INSERT INTO workspaces (id,owner_user_id,name) "
                    "VALUES (:id,:owner,'Turn claim WS')"
                ),
                {"id": ids["workspace"], "owner": ids["user"]},
            )
            connection.execute(
                text(
                    "INSERT INTO projects (id,workspace_id,name,aspect_ratio,budget_limit) "
                    "VALUES (:id,:workspace,'Turn claim project','9:16',0)"
                ),
                {"id": ids["project"], "workspace": ids["workspace"]},
            )
            connection.execute(
                text(
                    "INSERT INTO director_turns "
                    "(id,workspace_id,project_id,actor_id,scope_type,scope_entity_id,"
                    "request_key,context_hash,request_summary,status,revision,step_count) "
                    "VALUES (:id,:workspace,:project,:actor,'shot',:scope,"
                    "'claim-once',:hash,CAST(:summary AS jsonb),'queued',1,0)"
                ),
                {
                    "id": ids["turn"],
                    "workspace": ids["workspace"],
                    "project": ids["project"],
                    "actor": ids["user"],
                    "scope": ids["scope"],
                    "hash": "a" * 64,
                    "summary": '{"max_steps": 2}',
                },
            )
            connection.execute(
                text(
                    "INSERT INTO director_turns "
                    "(id,workspace_id,project_id,actor_id,scope_type,scope_entity_id,"
                    "request_key,context_hash,request_summary,status,transport_status,"
                    "revision,step_count,updated_at) "
                    "VALUES (:id,:workspace,:project,:actor,'shot',:scope,"
                    "'interrupted-once',:hash,CAST(:summary AS jsonb),'thinking',"
                    "'submission_started',1,1,now() - interval '20 minutes')"
                ),
                {
                    "id": ids["stale_turn"],
                    "workspace": ids["workspace"],
                    "project": ids["project"],
                    "actor": ids["user"],
                    "scope": ids["scope"],
                    "hash": "b" * 64,
                    "summary": '{"max_steps": 2}',
                },
            )
        sync_engine.dispose()

        engine = create_async_engine(_async_url(dbname))
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def claim() -> str:
            async with factory() as session:
                await select_access_scope(
                    session,
                    user_id=ids["user"],
                    workspace_id=ids["workspace"],
                    project_id=ids["project"],
                )
                try:
                    turn = await DirectorTurnService(session).claim(
                        project_id=ids["project"],
                        turn_id=ids["turn"],
                        expected_revision=1,
                    )
                    await session.commit()
                    return f"claimed:{turn.revision}"
                except ConflictError as exc:
                    await session.rollback()
                    return str(exc.details["code"])

        outcomes = await asyncio.gather(claim(), claim())
        assert sorted(outcomes) == ["DIRECTOR_TURN_CLAIM_CONFLICT", "claimed:2"]

        from app.director.turn_models import DirectorTurn
        from app.workers import jobs

        monkeypatch.setattr(jobs, "get_session_factory", lambda: factory)
        startup_ctx = {"job_id": "restart-proof"}
        recovery = await jobs.recover_interrupted_director_turns(startup_ctx)
        assert startup_ctx["director_scan_state"] == {"cursor": None}
        assert recovery == {"recovered": 1, "unchanged": 0}

        async with factory() as session:
            await select_access_scope(
                session,
                user_id=ids["user"],
                workspace_id=ids["workspace"],
                project_id=ids["project"],
            )
            stale = await session.get(DirectorTurn, ids["stale_turn"])
            assert stale is not None
            assert stale.status == "failed"
            assert stale.transport_status == "unknown_submission"
            assert stale.wait_reason == "text_submission_unknown"

        await engine.dispose()
    finally:
        await _drop_database(dbname)
