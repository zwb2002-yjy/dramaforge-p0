"""Measure one Director turn at the saver boundary against migrated, isolated PG.

Run pytest with -s to see the JSON byte breakdown. Bytes are payloads before PG
compression/framing: JSON sent for checkpoints and metadata, plus typed blobs
for changed channels and pending writes. This does not measure WAL or disk I/O.
"""

from __future__ import annotations

import json
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from functools import partial
from hashlib import shake_256
from sys import maxsize
from typing import Any, Literal, cast
from uuid import uuid4

import psycopg
import pytest
from app.config import Settings
from app.contracts.agent import AgentMessage, AgentModelResponse, AgentToolCall
from app.director.agent_harness import AgentHalt, AgentLimits, AgentState, DirectorAgentHarness
from app.director.runtime.checkpoint import (
    CHECKPOINT_SCHEMA,
    CheckpointSerializer,
    ProjectCheckpointer,
    checkpoint_dsn,
    scoped_checkpointer,
    verify_checkpoint_store,
)
from app.director.runtime.checkpoint_refs import epoch_key
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.base import SerializerProtocol
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pg_support import _alembic, _async_url, _create_database, _drop_database
from pg_support import pytestmark as pytestmark
from psycopg.rows import dict_row
from psycopg.types.json import set_json_dumps

_READ_TOOL = "project_get"


@dataclass
class SerializedBytes:
    json_bytes: int = 0
    typed_bytes: int = 0

    def json_dumps(self, value: object) -> str:
        # This is psycopg's default JSON encoding. Capture the exact string the
        # driver consumes rather than reserializing PostgreSQL's JSONB output.
        result = json.dumps(value)
        self.json_bytes += len(result.encode())
        return result


class CountingSerializer:
    def __init__(self, delegate: SerializerProtocol, counts: SerializedBytes) -> None:
        self.delegate = delegate
        self.counts = counts

    def dumps_typed(self, obj: Any) -> tuple[str, bytes]:
        kind, payload = self.delegate.dumps_typed(obj)
        self.counts.typed_bytes += len(payload)
        return kind, payload

    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        return self.delegate.loads_typed(data)


class AsyncComparisonHarness(DirectorAgentHarness):
    """Change just the durability argument, without entering production call sites."""

    async def _invoke(self, initial: AgentState, checkpoint_key: str) -> AgentState:
        self._last_progress = self._clock()
        return cast(AgentState, await self._graph.ainvoke(initial, {
            "configurable": {"thread_id": checkpoint_key}, "recursion_limit": maxsize,
        }, durability="async"))


@pytest.fixture
async def measure_pg() -> AsyncIterator[Settings]:
    name = f"dramaforge_checkpoint_bytes_{uuid4().hex[:12]}"
    await _create_database(name)
    try:
        _alembic(name)
        settings = Settings(database_url=_async_url(name))
        await verify_checkpoint_store(settings)
        yield settings
    finally:
        await _drop_database(name)


def _harness(
    saver: ProjectCheckpointer, *, reads: int, durability: Literal["sync", "async"] = "sync",
    halt: bool = False,
) -> DirectorAgentHarness:
    async def guard() -> None:
        return None

    async def model(_messages: list[AgentMessage], step: int) -> AgentModelResponse:
        if step > reads:
            if halt:
                raise AgentHalt("quota_exhausted")
            return AgentModelResponse(text="Review complete.")
        return AgentModelResponse(tool_calls=[AgentToolCall(
            name=_READ_TOOL, call_id=f"read-{step}", arguments={},
        )])

    async def tool(call: AgentToolCall, step: int) -> dict[str, object]:
        # Stable, distinct results so the graph does not stop on repeated reads.
        # 1 KiB of varied text keeps this workload inside the default 64 kB context.
        return {"call_id": call.call_id, "ok": True, "data": {
            "description": shake_256(str(step).encode()).hexdigest(512),
        }}

    harness_type = DirectorAgentHarness if durability == "sync" else AsyncComparisonHarness
    return harness_type(
        checkpointer=saver, limits=AgentLimits(), model=model, tool=tool, guard=guard,
        read_only_tools=frozenset({_READ_TOOL}),
    )


async def _measure(
    settings: Settings, *, reads: int, durability: Literal["sync", "async"] = "sync",
    compress: bool = False,
) -> dict[str, int]:
    project = uuid4()
    key = epoch_key(project=project, turn=uuid4(), execution=uuid4(), epoch=1)
    counts = SerializedBytes()
    async with await psycopg.AsyncConnection.connect(
        checkpoint_dsn(settings), autocommit=True, row_factory=dict_row, prepare_threshold=0,
    ) as conn:
        # functools.partial gives psycopg a distinct dumper cache key for each
        # connection; a bound method would share its code key with prior runs.
        set_json_dumps(partial(SerializedBytes.json_dumps, counts), conn)
        serializer = (
            CheckpointSerializer() if compress else JsonPlusSerializer(allowed_msgpack_modules=())
        )
        saver = ProjectCheckpointer(
            AsyncPostgresSaver(conn, serde=CountingSerializer(serializer, counts)), project,
        )
        harness = _harness(saver, reads=reads, durability=durability, halt=True)
        state = await harness.run(
            messages=[AgentMessage(role="user", content="Check the synthetic project.")],
            checkpoint_key=key,
        )
        assert state["stop_reason"] == "quota_exhausted"
        assert state["tool_calls"] == reads and state["model_calls"] == reads + 1
        ref = await harness.committed_candidate(checkpoint_key=key, epoch=1)

        cursor = await conn.execute(f"""
            SELECT
              (SELECT count(*) FROM {CHECKPOINT_SCHEMA}.checkpoints
               WHERE thread_id = %(key)s) AS checkpoints,
              (SELECT count(*) FROM {CHECKPOINT_SCHEMA}.checkpoint_blobs
               WHERE thread_id = %(key)s) AS blobs,
              (SELECT sum(octet_length(blob)) FROM {CHECKPOINT_SCHEMA}.checkpoint_blobs
               WHERE thread_id = %(key)s) AS blob_bytes,
              (SELECT count(*) FROM {CHECKPOINT_SCHEMA}.checkpoint_writes
               WHERE thread_id = %(key)s) AS writes,
              (SELECT sum(octet_length(blob)) FROM {CHECKPOINT_SCHEMA}.checkpoint_writes
               WHERE thread_id = %(key)s) AS write_bytes,
              (SELECT coalesce(sum(octet_length(blob)), 0)
               FROM {CHECKPOINT_SCHEMA}.checkpoint_blobs
               WHERE thread_id = %(key)s AND channel = 'messages') AS message_blob_bytes,
              (SELECT coalesce(sum(octet_length(blob)), 0)
               FROM {CHECKPOINT_SCHEMA}.checkpoint_writes
               WHERE thread_id = %(key)s AND channel IN ('messages', '__start__'))
               AS message_write_bytes
        """, {"key": key})
        row = await cursor.fetchone()
        assert row is not None
        result = {**row, "json_bytes": counts.json_bytes,
                  "total_bytes": counts.json_bytes + counts.typed_bytes}
        assert result["checkpoints"] > 0 and result["writes"] > 0
        assert counts.json_bytes > 0
        # The driver serialization count includes repeat attempts if any; in
        # these fresh runs none should be discarded by an ON CONFLICT clause.
        assert counts.typed_bytes == result["blob_bytes"] + result["write_bytes"]

    # Ensure the same terminal state/hash is readable through the production
    # opener on a new connection, with all completed tools still in the history.
    async with scoped_checkpointer(settings, project_id=project) as reopened:
        loaded = await _harness(reopened, reads=reads).halted_state(ref)
        assert loaded == state
        assert len([m for m in loaded["messages"] if m["role"] == "tool"]) == reads
        # Inspect pending writes on the parent checkpoint through the normal
        # decoder as well as the terminal channel values via halted_state.
        record = await reopened.aget_tuple(ref.config())
        assert record is not None and record.parent_config is not None
        parent = await reopened.aget_tuple(record.parent_config)
        assert parent is not None and any(
            channel == "messages" and value == loaded["messages"]
            for _, channel, value in parent.pending_writes or ()
        )
        if compress and reads == 32:
            continuing = _harness(reopened, reads=reads)
            # The worker normally retains this deadline in the same live lease.
            continuing._deadline = harness._deadline
            continued = await continuing.continue_exploration(ref)
            assert continued["stop_reason"] == "completed"
            assert continued["tool_calls"] == reads  # no read was re-executed
            assert continued["model_calls"] == reads + 2
            assert await continuing.halted_state(ref) == state
    return result


async def test_director_checkpoint_serialized_bytes(measure_pg: Settings) -> None:
    reports = {
        "short_sync": await _measure(measure_pg, reads=2, durability="sync"),
        "long_sync": await _measure(measure_pg, reads=32, durability="sync"),
        "long_async": await _measure(measure_pg, reads=32, durability="async"),
        "short_compressed_sync": await _measure(measure_pg, reads=2, compress=True),
        "long_compressed_sync": await _measure(measure_pg, reads=32, compress=True),
    }
    print("Director checkpoint bytes:", json.dumps(reports, sort_keys=True))
    short = reports["short_sync"]
    long = reports["long_sync"]
    asynchronous = reports["long_async"]
    compressed = reports["long_compressed_sync"]
    assert long["total_bytes"] > short["total_bytes"]
    for key in ("checkpoints", "blobs", "writes", "blob_bytes", "write_bytes"):
        assert asynchronous[key] == long[key], key
    # PG channel versions include variable-length random text. JSON should be
    # comparable without pretending that independent runs are byte identical.
    assert asynchronous["total_bytes"] == pytest.approx(long["total_bytes"], rel=0.01)
    for key in ("checkpoints", "blobs", "writes"):
        assert compressed[key] == long[key], key
    for key in ("message_blob_bytes", "message_write_bytes"):
        assert compressed[key] < long[key] * 0.7, key
    # This is a guardrail for this input fixture, not a production SLO: with
    # this workload the raw transcripts dominate, so require at least 25%
    # total savings and <= 2 MiB before PG framing, WAL and physical storage.
    assert compressed["total_bytes"] < long["total_bytes"] * 0.75
    assert compressed["total_bytes"] <= 2 * 1024 * 1024
    assert reports["short_compressed_sync"]["blob_bytes"] == short["blob_bytes"]
    assert reports["short_compressed_sync"]["write_bytes"] == short["write_bytes"]


@dataclass
class _NonAllowlistedCheckpointObject:
    description: str


def test_checkpoint_compression_preserves_langgraph_allowlist() -> None:
    legacy = JsonPlusSerializer(allowed_msgpack_modules=())
    codec = CheckpointSerializer()
    value = {"approved_uuid": uuid4(), "blocked": _NonAllowlistedCheckpointObject("桥" * 4096)}
    legacy_payload = legacy.dumps_typed(value)
    compressed = codec.dumps_typed(value)
    assert compressed[0] != legacy_payload[0]
    recovered = codec.loads_typed(compressed)
    assert recovered == legacy.loads_typed(legacy_payload)
    assert recovered["approved_uuid"] == value["approved_uuid"]
    assert not isinstance(recovered["blocked"], _NonAllowlistedCheckpointObject)


def test_checkpoint_serializer_limits_compression_not_state_size() -> None:
    legacy = JsonPlusSerializer(allowed_msgpack_modules=())
    codec = CheckpointSerializer()
    # These sizes refer to the serialized msgpack bytes, not the Python string.
    empty_size = len(legacy.dumps_typed({"text": "a" * 1024})[1]) - 1024
    for size in (4095, 4096, 8 * 1024 * 1024, 8 * 1024 * 1024 + 1):
        # A larger msgpack string header adds two bytes past uint16 length.
        overhead = empty_size + (2 if size > 65535 else 0)
        value = {"text": "a" * (size - overhead)}
        original = legacy.dumps_typed(value)
        assert len(original[1]) == size
        encoded = codec.dumps_typed(value)
        if size in (4096, 8 * 1024 * 1024):
            assert encoded[0] != original[0]
        else:
            assert encoded == original
        assert codec.loads_typed(encoded) == value

    incompressible = {"bytes": shake_256(b"checkpoint").digest(16 * 1024)}
    assert codec.dumps_typed(incompressible) == legacy.dumps_typed(incompressible)


def test_checkpoint_serializer_round_trips_legacy_and_rejects_invalid_streams() -> None:
    legacy = JsonPlusSerializer(allowed_msgpack_modules=())
    codec = CheckpointSerializer()
    small = {"description": "bridge"}
    assert codec.dumps_typed(small) == legacy.dumps_typed(small)
    value = {"description": "桥边场景" * 1024}
    assert codec.loads_typed(legacy.dumps_typed(value)) == value
    kind, payload = codec.dumps_typed(value)
    assert kind != "msgpack"
    assert codec.loads_typed((kind, payload)) == value
    oversized = zlib.compress(b"a" * (8 * 1024 * 1024 + 1))
    oversized_input = b"x" * (7 * 1024 * 1024 + 1)
    for invalid in (b"not zlib", payload[:-1], payload + payload, oversized, oversized_input):
        with pytest.raises(ValueError, match="Invalid compressed Director checkpoint payload"):
            codec.loads_typed((kind, invalid))
