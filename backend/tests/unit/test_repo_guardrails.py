"""Current repository entrypoints and the real main-push boundary."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "repo_guardrails", ROOT / "scripts/repo_guardrails.py",
)
assert spec and spec.loader
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def test_index_accepts_templates_and_ignores_local_credentials(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env.example").write_text("API_KEY=\n")
    (tmp_path / ".env").write_text("local only")
    subprocess.run(["git", "add", ".env.example"], cwd=tmp_path, check=True)
    assert guard.main(["--repo-root", str(tmp_path)]) == 0


def test_staged_credentials_fail_even_after_worktree_edits(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env.production").touch()
    document = tmp_path / "notes.md"
    value = "ghp_" + "A" * 36
    document.write_text(value)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    document.write_text("redacted")
    assert guard.main(["--repo-root", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert ".env.production" in output and "notes.md" in output
    assert value not in output


def test_guard_requires_a_git_checkout(tmp_path):
    with pytest.raises(SystemExit) as error:
        guard.main(["--repo-root", str(tmp_path)])
    assert error.value.code == 2


@pytest.mark.parametrize("remote_branch,allowed", [("dev", True), ("main", False)])
def test_real_pre_push_hook_protects_main(remote_branch, allowed):
    sha = "0" * 40
    result = subprocess.run(
        ["sh", str(ROOT / ".githooks/pre-push")],
        input=f"refs/heads/dev {sha} refs/heads/{remote_branch} {sha}\n",
        text=True, capture_output=True, check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
