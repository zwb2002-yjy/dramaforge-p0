#!/usr/bin/env python3
"""Keep source growth and new backend import-time cycles out of CI candidates."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "oversized_source_baseline.txt"
MAX_LINES = 800
BACKEND = ROOT / "backend" / "app"
FRONTEND = ROOT / "frontend" / "src"


def _module(path: Path) -> str:
    parts = path.relative_to(BACKEND.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _runtime_imports(nodes: Iterable[ast.stmt]) -> Iterable[ast.Import | ast.ImportFrom]:
    for node in nodes:
        if isinstance(node, ast.Import | ast.ImportFrom):
            yield node
        elif isinstance(node, ast.If):
            if ast.unparse(node.test) not in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}:
                yield from _runtime_imports(node.body)
            yield from _runtime_imports(node.orelse)
        elif isinstance(node, ast.Try | ast.TryStar):
            yield from _runtime_imports(node.body)
            for handler in node.handlers:
                yield from _runtime_imports(handler.body)
            yield from _runtime_imports(node.orelse)
            yield from _runtime_imports(node.finalbody)


def _import_targets(
    module: str, path: Path, modules: set[str], text: str,
) -> set[str]:
    package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    targets = set()
    for node in _runtime_imports(ast.parse(text, filename=str(path)).body):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif node.level <= len(package):
            prefix = package[:len(package) - node.level + 1] if node.level else []
            absolute = ".".join([*prefix, node.module or ""]).rstrip(".")
            targets.add(absolute)
            targets.update(f"{absolute}.{alias.name}" for alias in node.names)
    return (targets & modules) - {module}


def _reachable(start: str, edges: dict[str, set[str]]) -> set[str]:
    pending = [start]
    seen = set()
    while pending:
        node = pending.pop()
        if node not in seen:
            seen.add(node)
            pending.extend(edges[node] - seen)
    return seen


def source_structure() -> tuple[set[str], set[str]]:
    backend = {path: path.read_text(encoding="utf-8-sig") for path in BACKEND.rglob("*.py")}
    frontend = {
        path: path.read_text(encoding="utf-8")
        for path in FRONTEND.rglob("*")
        if path.suffix in {".ts", ".tsx", ".css"}
        and path != FRONTEND / "shared" / "api" / "generated.ts"
    }
    modules = {_module(path) for path in backend}
    edges = {
        _module(path): _import_targets(_module(path), path, modules, text)
        for path, text in backend.items()
    }
    reachable = {module: _reachable(module, edges) for module in edges}
    oversized = {
        path.relative_to(ROOT).as_posix() for path, text in (backend | frontend).items()
        if len(text.splitlines()) > MAX_LINES
    }
    cycle_edges = {
        f"{module} -> {target}"
        for module, targets in edges.items()
        for target in targets if module in reachable[target]
    }
    return oversized, cycle_edges


def main() -> int:
    baseline = set(BASELINE.read_text(encoding="utf-8").splitlines())
    oversized, cycle_edges = source_structure()
    errors = [
        *(f"New source file exceeds {MAX_LINES} lines: {path}"
          for path in sorted(oversized - baseline)),
        *(f"Stale source size exemption: {path}" for path in sorted(baseline - oversized)),
        *(f"New backend import cycle edge: {edge}"
          for edge in sorted(cycle_edges)),
    ]
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
