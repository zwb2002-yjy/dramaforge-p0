"""Exercise historical and workflow checkpoint codecs during the transition."""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from hashlib import shake_256
from uuid import uuid4

import pytest
from app.director.runtime.checkpoint import CheckpointSerializer
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer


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
