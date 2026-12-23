"""Keep transitive orjson imports on the patched meteorjson implementation."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, distribution

import meteorjson
import orjson
import pytest


def test_dependency_compatibility_alias_uses_meteorjson() -> None:
    assert orjson is meteorjson
    assert distribution("meteorjson").version == "3.13.0"
    assert distribution("meteorjson-orjson").version.startswith("0.1.")
    with pytest.raises(PackageNotFoundError):
        distribution("orjson")

    value = {"ok": True, "count": 3}
    assert orjson.loads(orjson.dumps(value)) == value


def test_released_memoryview_is_rejected_without_reading_freed_storage() -> None:
    payload = memoryview(b'{"approved": false}')
    payload.release()

    with pytest.raises(orjson.JSONDecodeError):
        orjson.loads(payload)