"""The ORM registration root has only its exact startup and ORM dependencies."""

from __future__ import annotations

import runpy
from importlib import import_module
from pathlib import Path

from pytest import CaptureFixture, MonkeyPatch

_STARTUP_CALLERS = (
    "app.prepare_database",
    "app.workers.director",
    "app.workers.dispatcher",
    "app.workers.jobs",
)


def test_orm_registry_scanner_only_accepts_the_existing_composition_edges(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str],
) -> None:
    scanner_path = Path(__file__).resolve().parents[3] / "scripts" / "arch_import_scan.py"
    scanner = runpy.run_path(str(scanner_path))["main"]
    monkeypatch.setitem(scanner.__globals__, "ROOT", tmp_path)
    monkeypatch.setitem(scanner.__globals__, "APP", tmp_path / "backend" / "app")
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"version": 1, "dependencies": []}', encoding="utf-8")

    def write(module: str, source: str = "") -> None:
        path = tmp_path.joinpath("backend", *module.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    import_registry = "from app.model_registry import load_all_models\n"
    for caller in _STARTUP_CALLERS:
        write(caller, import_registry)
    write("app.access.models")
    write("app.director.turn_models")
    write("app.events.models")
    orm_only = (
        "from app.access import models\n"
        "from app.director import turn_models\n"
        "from app.events import models as event_models\n"
    )
    write("app.model_registry", orm_only)
    assert scanner(["--check", "--baseline", str(baseline)]) == 0
    capsys.readouterr()

    for caller in ("app.access.projects", "app.api.v1.projects"):
        write(caller, import_registry)
    write("app.main", "from . import model_registry\n")
    write("app.workers.complete_film", "from app import model_registry\n")
    write("app.shared.db")
    write("app.execution.models")
    write("app.providers.registry", "from app.execution import models\n")
    write(
        "app.model_registry",
        orm_only + "import app\nfrom app.shared import db\n"
        "from app.prepare_database import sync_catalog\n",
    )
    assert scanner(["--check", "--baseline", str(baseline)]) == 1
    assert set(capsys.readouterr().err.splitlines()) == {
        "NEW-VIOLATION app.access.projects -> app.model_registry",
        "NEW-VIOLATION app.api.v1.projects -> app.model_registry",
        "NEW-VIOLATION app.main -> app.model_registry",
        "NEW-VIOLATION app.model_registry -> app",
        "NEW-VIOLATION app.model_registry -> app.prepare_database",
        "NEW-VIOLATION app.model_registry -> app.shared.db",
        "NEW-VIOLATION app.providers.registry -> app.execution.models",
        "NEW-VIOLATION app.workers.complete_film -> app.model_registry",
    }


def test_orm_registry_is_not_exported_by_its_startup_callers() -> None:
    for caller in _STARTUP_CALLERS:
        module = import_module(caller)
        assert not hasattr(module, "load_all_models")
        assert not hasattr(module, "_load_all_models")
