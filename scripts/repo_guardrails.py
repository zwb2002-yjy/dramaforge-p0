#!/usr/bin/env python3
"""Reject tracked credential files and recognizable secret material in the Git index."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path, PurePosixPath

CREDENTIAL_NAMES = {
    ".env", "credentials.json", "service-account.json",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
}
CREDENTIAL_SUFFIXES = {".key", ".p12", ".pem", ".pfx"}
SECRET_PATTERN = (
    "-----BEGIN ([A-Z0-9]+ )*PRIVATE KEY-----"
    "|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{80,}"
    "|AKIA[0-9A-Z]{16}"
)


ROOT_FILES = {
    ".dockerignore", ".env.example", ".gitattributes", ".gitignore",
    "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "LICENSE", "NOTICE", "README.md",
    "SECURITY.md", "THIRD_PARTY_NOTICES.md", "CODE_OF_CONDUCT.md", "release.env.example",
    "docker-compose.yml", "docker-compose.build.yml", "docker-compose.dev.yml",
    "docker-compose.offline.yml", "docker-compose.quality.yml", "install.ps1", "install.sh",
}
ROOT_DIRECTORIES = {
    ".agents", ".claude", ".github", ".githooks", "backend", "docs", "fixtures", "frontend",
    "infra", "scripts",
}


def check_index(repo_root: Path) -> list[str]:
    git = ["git", "-C", str(repo_root)]
    tracked = subprocess.check_output([*git, "ls-files", "--cached", "-z"])
    errors = []
    for entry in tracked.split(b"\0"):
        if not entry:
            continue
        path = PurePosixPath(os.fsdecode(entry))
        allowed_roots = ROOT_FILES if len(path.parts) == 1 else ROOT_DIRECTORIES
        if path.parts[0] not in allowed_roots:
            errors.append(f"Unregistered repository path: {str(path)!r}")
        name = path.name.lower()
        if (
            name in CREDENTIAL_NAMES
            or (name.startswith(".env.") and name != ".env.example")
            or path.suffix.lower() in CREDENTIAL_SUFFIXES
        ):
            errors.append(f"Tracked credential file: {str(path)!r}")
    # Read staged blobs, even if the working copy was replaced or deleted.
    # Git reports only paths, so diagnostics cannot leak matching secrets.
    result = subprocess.run(
        [*git, "grep", "--cached", "-I", "-l", "-z", "-E", "-e", SECRET_PATTERN],
        stdout=subprocess.PIPE, check=False,
    )
    if result.returncode not in (0, 1):
        result.check_returncode()
    for entry in result.stdout.split(b"\0"):
        if entry:
            errors.append(f"Secret material in tracked file: {os.fsdecode(entry)!r}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        errors = check_index(args.repo_root)
    except (OSError, subprocess.CalledProcessError):
        parser.exit(2, "Unable to inspect the Git index.\n")
    if errors:
        print("\n".join(errors))
        return 1
    print("Tracked credentials check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
