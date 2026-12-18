"""Shared PostgreSQL reachability and isolated database fixtures for integration tests."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest
from app.storage.minio_store import reset_object_store_for_tests
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


def sync_url(url: str) -> str:
    """Use psycopg for synchronous probes regardless of the async driver."""
    return url.replace("postgresql+asyncpg://", "postgresql+psycopg://").replace(
        "postgresql+psycopg2://", "postgresql+psycopg://"
    )


def target(url: str) -> tuple[str, int]:
    parsed = urlsplit(sync_url(url))
    return parsed.hostname or "127.0.0.1", parsed.port or 5432


def available(url: str) -> bool:
    """Return whether the configured PostgreSQL endpoint accepts a query."""
    host, port = target(url)
    try:
        with socket.create_connection((host, port), timeout=2.0):
            pass
        engine = create_engine(
            sync_url(url), pool_pre_ping=True, connect_args={"connect_timeout": 2}
        )
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        engine.dispose()
        return True
    except Exception:
        return False


def env_target() -> tuple[str, str]:
    """Return the isolated-test host/port, honoring container service DNS."""
    database_url = os.environ.get("DATABASE_URL", "")
    default_host, default_port = target(database_url) if database_url else ("127.0.0.1", 5432)
    return (
        os.environ.get("TEST_PG_HOST", default_host),
        os.environ.get("TEST_PG_PORT", str(default_port)),
    )


def database_url(driver: str = "postgresql+asyncpg") -> str:
    """Resolve the PostgreSQL URL the integration suite should talk to.

    ``TEST_PG_HOST``/``TEST_PG_PORT``/``TEST_PG_USER``/``TEST_PG_PASSWORD`` take
    precedence so the same suite can run against an isolated container service
    name instead of a published host port.  When a test needs its own database it
    replaces only the path with :func:`database_url_for`.

    Six legacy PG modules hard-coded ``127.0.0.1:5432`` while every module added
    later honored ``TEST_PG_*``.  The difference was not cosmetic: in a container
    run the hard-coded ones silently probed localhost, skipped, and still reported
    a green suite -- so ~40 PostgreSQL proofs (RLS isolation, concurrent insert,
    recovery matrix, golden project, migration audit) were not running at all.
    """
    explicit = os.environ.get("DATABASE_URL", "")
    if explicit:
        if driver != "postgresql+asyncpg":
            return sync_url(explicit).replace("postgresql+psycopg://", f"{driver}://")
        return explicit
    user = os.environ.get("TEST_PG_USER", "dramaforge")
    password = os.environ.get("TEST_PG_PASSWORD", "dramaforge")
    host, port = env_target()
    return f"{driver}://{user}:{password}@{host}:{port}/dramaforge"


def database_url_for(dbname: str, driver: str = "postgresql+asyncpg") -> str:
    """The isolated-test URL with the database name replaced by ``dbname``."""
    base = database_url(driver)
    head, _, _tail = base.rpartition("/")
    return f"{head}/{dbname}"


def alembic_head() -> str:
    """Revision id the migration chain currently ends at.

    Migration tests must not hard-code a head: a new revision would make them
    assert a stale value and fail for the wrong reason. Asserting against the
    real chain keeps the check meaningful ("upgrade head reaches the chain's
    head") without coupling every future migration to three test files.
    """
    head = _alembic_script().get_current_head()
    if head is None:
        raise AssertionError("migration chain has no head")
    return head


def _alembic_script():
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend = Path(__file__).resolve().parents[2]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    return ScriptDirectory.from_config(config)


@pytest.fixture
async def pg_session() -> AsyncGenerator[AsyncSession, None]:
    reset_object_store_for_tests()
    engine = create_async_engine(database_url(), pool_pre_ping=True)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        try:
            yield session
        finally:
            await session.rollback()
    await engine.dispose()
    reset_object_store_for_tests()


BACKEND = Path(__file__).resolve().parents[2]
DB_USER = os.environ.get("TEST_PG_USER", "dramaforge")
DB_PASSWORD = os.environ.get("TEST_PG_PASSWORD", "dramaforge")


def _admin_url() -> str:
    host, port = env_target()
    return os.environ.get(
        "TEST_PG_ADMIN_URL",
        f"postgresql://{DB_USER}:{DB_PASSWORD}@{host}:{port}/postgres",
    )


def _sync_url(dbname: str) -> str:
    host, port = env_target()
    return f"postgresql+psycopg://{DB_USER}:{DB_PASSWORD}@{host}:{port}/{dbname}"


def _async_url(dbname: str) -> str:
    host, port = env_target()
    return f"postgresql+asyncpg://{DB_USER}:{DB_PASSWORD}@{host}:{port}/{dbname}"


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


def _alembic(dbname: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = _async_url(dbname)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
