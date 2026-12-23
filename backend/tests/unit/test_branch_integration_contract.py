"""Guard the requested runtime upgrades and their explicit compatibility boundaries."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from app.director.creative_capabilities.pack_registry import PackRegistry
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[3]


def test_python_314_images_are_admitted_by_project_and_lock_metadata() -> None:
    project = tomllib.loads((ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "backend/uv.lock").read_text(encoding="utf-8"))
    expected = ">=3.12,<3.15"
    assert project["project"]["requires-python"].replace(" ", "") == expected
    assert lock["requires-python"].replace(" ", "") == expected
    for name in ("Dockerfile", "Dockerfile.quality"):
        dockerfile = (ROOT / "backend" / name).read_text(encoding="utf-8")
        assert "FROM python:3.14-slim-bookworm" in dockerfile


def test_native_typescript_7_is_explicit_and_api_peers_remain_supported() -> None:
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    assert package["devDependencies"]["@typescript/native"] == "npm:typescript@^7.0.2"
    assert package["devDependencies"]["typescript"] == "^5.9.3"
    assert package["scripts"]["typecheck"] == (
        "node ./node_modules/@typescript/native/bin/tsc --noEmit -p tsconfig.json"
    )
    # The production image builds without `tests/`, so the build step must first
    # reject a vite.config.ts that reaches into an excluded path.
    assert package["scripts"]["build"] == (
        "npm run typecheck && node scripts/check-build-context.mjs && vite build"
    )
    assert (ROOT / "frontend/scripts/check-build-context.mjs").is_file()
    compiler = lock["packages"]["node_modules/@typescript/native"]
    api = lock["packages"]["node_modules/typescript"]
    assert compiler["name"] == "typescript"
    assert compiler["version"].startswith("7.")
    assert api["version"].startswith("5.")
    generator = lock["packages"]["node_modules/openapi-typescript"]
    assert generator["peerDependencies"]["typescript"] == "^5.x"


def test_browser_target_resolution_does_not_restore_known_vulnerable_cache_code() -> None:
    lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    entries = [
        package
        for path, package in lock["packages"].items()
        if path.endswith("/browserslist")
    ]
    assert entries
    for package in entries:
        version = tuple(int(part) for part in package["version"].split(".")[:3])
        assert version >= (4, 28, 7)


def test_pack_registry_keeps_version_and_contract_identity_with_scoped_type_parameters() -> None:
    class PackSpec(BaseModel):
        key: str
        version: str
        contract_hash: str

    registry = PackRegistry[PackSpec](key_field="key")
    old = PackSpec(key="character", version="1.0", contract_hash="old")
    latest = PackSpec(key="character", version="2.0", contract_hash="new")
    assert registry.register(old) is old
    assert registry.register(latest) is latest
    assert registry.get("character") is latest
    assert registry.all() == [latest]
    assert registry.keys() == ["character"]
    with pytest.raises(ValueError, match="contract mismatch"):
        registry.register(PackSpec(key="character", version="2.0", contract_hash="changed"))
    assert registry.get("character") is latest
