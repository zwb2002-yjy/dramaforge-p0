"""Application-scoped LangGraph checkpoints in the installation database."""

from __future__ import annotations

import zlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.postgres.base import MIGRATIONS as _CHECKPOINT_MIGRATIONS
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.config import Settings
from app.shared.errors import NotFoundError, ValidationAppError

CHECKPOINT_SCHEMA = "director_runtime_checkpoints"
SUPPORTED_CHECKPOINT_VERSION = len(_CHECKPOINT_MIGRATIONS) - 1


# Limit compression to large serialized msgpack values. Keep the ordinary
# format for small, oversized and poorly compressible values. Readers of
# this database must keep support for this tag once it has been written.
# The cap applies only to this codec, not to the graph or legacy msgpack.
_COMPRESSED_MSGPACK = "dramaforge-zlib-msgpack-v1"
_MIN_COMPRESS_BYTES = 4 * 1024
_MAX_INFLATED_BYTES = 8 * 1024 * 1024
_MAX_COMPRESSED_BYTES = _MAX_INFLATED_BYTES * 7 // 8


class CheckpointSerializer(JsonPlusSerializer):
    """Compress large checkpoint and pending write payloads without changing state."""

    def __init__(self) -> None:
        super().__init__(allowed_msgpack_modules=())

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        kind, payload = super().dumps_typed(obj)
        if kind == "msgpack" and _MIN_COMPRESS_BYTES <= len(payload) <= _MAX_INFLATED_BYTES:
            compressed = zlib.compress(payload, level=1)
            if len(compressed) <= len(payload) * 7 // 8:
                return _COMPRESSED_MSGPACK, compressed
        return kind, payload

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        kind, payload = data
        if kind != _COMPRESSED_MSGPACK:
            return super().loads_typed(data)
        if len(payload) > _MAX_COMPRESSED_BYTES:
            raise ValueError("Invalid compressed Director checkpoint payload")
        decoder = zlib.decompressobj()
        try:
            decoded = decoder.decompress(payload, _MAX_INFLATED_BYTES + 1)
        except zlib.error as exc:
            raise ValueError("Invalid compressed Director checkpoint payload") from exc
        if len(decoded) > _MAX_INFLATED_BYTES or not decoder.eof or decoder.unused_data:
            raise ValueError("Invalid compressed Director checkpoint payload")
        return super().loads_typed(("msgpack", decoded))


def checkpoint_dsn(settings: Settings) -> str:
    """Use the same database and credentials as the application, with a fixed schema."""
    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    try:
        if not url.startswith("postgresql://"):
            raise ValueError("PostgreSQL is required")
        parameters = conninfo_to_dict(url)
    except (ValueError, psycopg.Error) as exc:
        raise ValidationAppError(
            "Director storage requires a PostgreSQL connection",
            details={"code": "DIRECTOR_CHECKPOINT_DATABASE_INVALID"},
        ) from exc
    if parameters.get("options"):
        raise ValidationAppError(
            "Director database options must be runtime-owned",
            details={"code": "DIRECTOR_CHECKPOINT_OPTIONS_FORBIDDEN"},
        )
    return make_conninfo(
        url,
        sslmode="require" if settings.database_ssl else "disable",
        application_name="dramaforge-director-checkpoint",
        options=f"-c search_path={CHECKPOINT_SCHEMA}",
    )


class ProjectCheckpointer(BaseCheckpointSaver[str]):
    """Expose only exact, project-bound checkpoint reads and writes to the graph."""

    def __init__(self, saver: AsyncPostgresSaver, project_id: UUID):
        super().__init__(serde=saver.serde)
        self._saver = saver
        self._prefix = f"dramaforge:{project_id}:"

    def _check(self, config: RunnableConfig) -> None:
        key = config.get("configurable", {}).get("thread_id")
        if not isinstance(key, str) or not key.startswith(self._prefix):
            raise NotFoundError("Director runtime checkpoint not found")

    def get_next_version(self, current: str | None, channel: None) -> str:
        return self._saver.get_next_version(current, channel)

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        self._check(config)
        return await self._saver.aget_tuple(config)

    async def aput(
        self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        self._check(config)
        return await self._saver.aput(config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self, config: RunnableConfig, writes: Sequence[tuple[str, Any]],
        task_id: str, task_path: str = "",
    ) -> None:
        self._check(config)
        await self._saver.aput_writes(config, writes, task_id, task_path)


@asynccontextmanager
async def scoped_checkpointer(
    settings: Settings, *, project_id: UUID,
) -> AsyncIterator[ProjectCheckpointer]:
    serializer = CheckpointSerializer()
    connection = AsyncPostgresSaver.from_conn_string(checkpoint_dsn(settings), serde=serializer)
    async with connection as saver:
        yield ProjectCheckpointer(saver, project_id)


async def verify_checkpoint_store(settings: Settings) -> None:
    async with await psycopg.AsyncConnection.connect(checkpoint_dsn(settings)) as connection:
        cursor = await connection.execute("SELECT max(v) FROM checkpoint_migrations")
        row = await cursor.fetchone()
    if row is None or row[0] != SUPPORTED_CHECKPOINT_VERSION:
        raise ValidationAppError(
            "Director checkpoint schema is not at the supported version",
            details={"code": "DIRECTOR_CHECKPOINT_SCHEMA_UNSUPPORTED"},
        )
