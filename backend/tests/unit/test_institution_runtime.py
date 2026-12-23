"""The quality-only speech wrapper fails closed before setting any Provider trust."""

from __future__ import annotations

import importlib
import ipaddress
import json
import socket
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
from app.config import Settings
from pydantic import ValidationError

_RUN_ID = "df-quality-a1b2c3d4-spec-123456789abc-institution-1"
_TRUST_KEYS = (
    "PROVIDER_BASE_URL_ALLOW_PRIVATE",
    "PROVIDER_TRUSTED_HTTP_NETWORKS",
    "INSTITUTION_SYNTHETIC_SPEECH_URL",
)


@pytest.fixture
def quality_runtime(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    # This executable fixture imports its sibling as it does in the quality image.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "fixtures"))
    return importlib.import_module("institution_runtime")


@pytest.fixture
def quality_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "INSTITUTION_QUALITY_FIXTURE": "1",
        "INSTITUTION_QUALITY_RUN_ID": _RUN_ID,
        "APP_ENV": "development",
        "DATABASE_URL": (
            "postgresql+asyncpg://dramaforge_app:fixture@postgres-quality/dramaforge_institution"
        ),
        "MINIO_BUCKET": "quality-institution",
        "LITELLM_GATEWAY_URL": "http://institution-litellm-quality:4000",
    }.items():
        monkeypatch.setenv(key, value)
    for key in _TRUST_KEYS:
        # Record original absence as well, since the wrapper sets these directly.
        monkeypatch.setenv(key, "fixture-reset-placeholder")
        monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "argv", ["institution_runtime.py", "gateway"])


def _dns_records(*addresses: str) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 9000)) for address in addresses]


def _peer(runtime: ModuleType, run_id: str) -> Mock:
    identity = {
        "kind": "synthetic-institution-speech",
        "run_id": run_id,
        "model": runtime.SPEECH_FIXTURE_MODEL,
    }
    peer = Mock()
    peer.getresponse.return_value.status = 200
    peer.getresponse.return_value.read.return_value = json.dumps(identity).encode()
    return peer


@pytest.mark.parametrize("run_id", [
    "", "foreign-institution-1", "df-quality-ci-institution-0",
    "df-quality-CI-institution-1", "df-quality-ci-institution-1\n",
])
def test_invalid_quality_run_id_sets_no_provider_trust(
    quality_runtime: ModuleType, quality_environment: None, monkeypatch: pytest.MonkeyPatch,
    run_id: str,
) -> None:
    monkeypatch.setenv("INSTITUTION_QUALITY_RUN_ID", run_id)
    pin_origin = Mock(side_effect=AssertionError("malformed identity reached the network"))
    execute = Mock()
    monkeypatch.setattr(quality_runtime, "pin_quality_speech_origin", pin_origin)
    monkeypatch.setattr(quality_runtime.os, "execv", execute)

    with pytest.raises(RuntimeError, match="outside the exact quality runtime"):
        quality_runtime.main()

    pin_origin.assert_not_called()
    execute.assert_not_called()
    assert set(_TRUST_KEYS).isdisjoint(quality_runtime.os.environ)


@pytest.mark.parametrize(("addresses", "hint"), [
    ((), "one fixed internal IPv4"),
    (("172.30.40.8", "172.30.40.9"), "one fixed internal IPv4"),
    (("192.0.2.8",), "non-private address"),
])
def test_dns_without_one_private_peer_never_opens_http(
    quality_runtime: ModuleType, quality_environment: None, monkeypatch: pytest.MonkeyPatch,
    addresses: tuple[str, ...], hint: str,
) -> None:
    resolve = Mock(return_value=_dns_records(*addresses))
    connect = Mock(side_effect=AssertionError("invalid DNS reached HTTP"))
    execute = Mock()
    monkeypatch.setattr(quality_runtime.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(quality_runtime.http.client, "HTTPConnection", connect)
    monkeypatch.setattr(quality_runtime.os, "execv", execute)

    with pytest.raises(RuntimeError, match=hint):
        quality_runtime.main()

    connect.assert_not_called()
    execute.assert_not_called()
    assert set(_TRUST_KEYS).isdisjoint(quality_runtime.os.environ)


@pytest.mark.parametrize("peer_run_id", [_RUN_ID, _RUN_ID.removesuffix("1") + "2"])
def test_only_same_run_peer_enables_exact_synthetic_transport(
    quality_runtime: ModuleType, quality_environment: None, monkeypatch: pytest.MonkeyPatch,
    peer_run_id: str,
) -> None:
    address = "172.30.40.8"
    resolve = Mock(return_value=_dns_records(address))
    peer = _peer(quality_runtime, peer_run_id)
    connect = Mock(return_value=peer)
    execute = Mock()
    monkeypatch.setattr(quality_runtime.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(quality_runtime.http.client, "HTTPConnection", connect)
    monkeypatch.setattr(quality_runtime.os, "execv", execute)

    if peer_run_id == _RUN_ID:
        quality_runtime.main()
        environment = quality_runtime.os.environ
        assert environment["PROVIDER_BASE_URL_ALLOW_PRIVATE"] == "true"
        settings = Settings(_env_file=None)
        assert environment["PROVIDER_TRUSTED_HTTP_NETWORKS"] == f"{address}/32"
        assert settings.provider_base_url_allow_private is True
        assert settings.provider_trusted_network_objects() == (
            ipaddress.IPv4Network(f"{address}/32"),
        )
        assert environment["INSTITUTION_SYNTHETIC_SPEECH_URL"] == (
            f"http://{address}:9000/n13-narration"
        )
        execute.assert_called_once_with(
            sys.executable, (sys.executable, "tests/fixtures/institution_bootstrap.py", "gateway"),
        )
    else:
        with pytest.raises(RuntimeError, match="not the companion of this Compose run"):
            quality_runtime.main()
        execute.assert_not_called()
        assert set(_TRUST_KEYS).isdisjoint(quality_runtime.os.environ)

    resolve.assert_called_once_with(
        "institution-upstream-quality", 9000, socket.AF_INET, socket.SOCK_STREAM,
    )
    connect.assert_called_once_with(address, 9000, timeout=4)
    peer.request.assert_called_once_with("GET", "/n13-narration/fixture-identity")
    peer.close.assert_called_once_with()


def test_legacy_json_network_is_rejected_by_real_settings(
    quality_environment: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROVIDER_TRUSTED_HTTP_NETWORKS", '["172.30.40.8/32"]')
    with pytest.raises(ValidationError, match="entry is not a valid network"):
        Settings(_env_file=None)


@pytest.mark.parametrize("key", _TRUST_KEYS)
def test_preconfigured_trust_is_not_replaced(
    quality_runtime: ModuleType, quality_environment: None, monkeypatch: pytest.MonkeyPatch,
    key: str,
) -> None:
    monkeypatch.setenv(key, "do-not-replace")
    pin_origin = Mock(side_effect=AssertionError("preconfigured trust reached the network"))
    execute = Mock()
    monkeypatch.setattr(quality_runtime, "pin_quality_speech_origin", pin_origin)
    monkeypatch.setattr(quality_runtime.os, "execv", execute)

    with pytest.raises(RuntimeError, match="outside the exact quality runtime"):
        quality_runtime.main()

    pin_origin.assert_not_called()
    execute.assert_not_called()
    assert set(_TRUST_KEYS).intersection(quality_runtime.os.environ) == {key}
    assert quality_runtime.os.environ[key] == "do-not-replace"
