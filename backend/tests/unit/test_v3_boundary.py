"""V3 Architecture Boundary Test (spec §68, Phase 12).

Business code must depend on :class:`Capability` + :class:`CapabilityRouter` +
typed contracts — never on a concrete provider module. This test scans every
business source file under ``backend/app`` (excluding ``providers/``) for
imports of concrete provider modules. No business file is exempt from this
restriction.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
APP_DIR = REPO_ROOT / "backend" / "app"

# Concrete provider modules business code must not import. The abstraction
# modules (capabilities, router, contracts, manifest, registry, adapters_v2,
# workspace_router, ...) are allowed.
_FORBIDDEN_PROVIDER_MODULES = (
    "app.providers.agnes",
    "app.providers.volcengine",
    "app.providers.openai",
    "app.providers.local_tts",
    "app.providers.fake",
)

_IMPORT_RE = re.compile(
    r"^\s*(?:from (app\.providers\.[a-z_0-9]+) import|import (app\.providers\.[a-z_0-9]+))\b"
)


def _business_files() -> list[Path]:
    return sorted(
        path
        for path in APP_DIR.rglob("*.py")
        if path.is_file() and "providers" not in path.relative_to(APP_DIR).parts
    )


def _rel(path: Path) -> str:
    return str(path.relative_to(APP_DIR)).replace("\\", "/")


def _concrete_imports(path: Path) -> list[str]:
    hits: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _IMPORT_RE.match(line)
        if not match:
            continue
        module = match.group(1) or match.group(2)
        if module in _FORBIDDEN_PROVIDER_MODULES:
            hits.append(module)
    return hits


def test_architecture_boundary_business_never_imports_concrete_providers() -> None:
    violations: dict[str, list[str]] = {}
    for path in _business_files():
        rel = _rel(path)
        imports = _concrete_imports(path)
        if not imports:
            continue
        violations[rel] = imports
    assert not violations, (
        "business code imports concrete provider modules: "
        + "; ".join(f"{path} -> {mods}" for path, mods in sorted(violations.items()))
    )


def test_providers_layer_never_imports_api_routes() -> None:
    """The dependency direction is one-way: providers must never import the
    HTTP/API layer. (Providers legitimately read shared data models from
    access/execution/creation for lineage and RLS; the hard boundary is that
    provider logic never knows about API routes.)"""
    forbidden_parents = ("app.api",)
    for path in (APP_DIR / "providers").rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            for parent in forbidden_parents:
                assert parent not in line, f"providers/{path.name} imports {parent}: {line}"


# Spec §126: business code must never *branch* on a concrete provider name.
# The provider-management surface (credentials / provider-connections / config
# settings) legitimately names providers. Everything else must route through
# Capability + ModelSlot.
_PROVIDER_BRANCH_RE = re.compile(
    r"(if |elif |\band\b|\bor\b|\bnot\b|\bin\b).*"
    r"(minimax|volcengine|agnes|kling|jimeng|seedance|seedream)"
)
_PROVIDER_BRANCH_ALLOWLIST = {
    "config.py",
    # provider selection is delegated to the unified runtime/compiler.
}


def test_business_code_never_branches_on_provider_names() -> None:
    violations: dict[str, list[str]] = {}
    for path in _business_files():
        rel = _rel(path)
        if rel in _PROVIDER_BRANCH_ALLOWLIST:
            continue
        hits = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if _PROVIDER_BRANCH_RE.search(line)
        ]
        if hits:
            violations[rel] = hits
    assert not violations, (
        "business code branches on provider names: "
        + "; ".join(f"{path}: {lines[0]}" for path, lines in sorted(violations.items()))
    )
