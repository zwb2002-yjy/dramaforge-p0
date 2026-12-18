"""Release metadata and tag-to-source binding contracts."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_script():
    path = REPO_ROOT / "scripts" / "release_contract.py"
    spec = importlib.util.spec_from_file_location("dramaforge_release_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_repository_release_versions_are_consistent() -> None:
    module = _load_script()
    versions = module.collect_versions(REPO_ROOT)
    assert len(versions) >= 10
    assert module.validate_versions(REPO_ROOT) == next(iter(versions.values()))


def test_expected_tag_version_mismatch_fails_closed() -> None:
    module = _load_script()
    with pytest.raises(module.ReleaseContractError, match="tag/version mismatch"):
        module.validate_versions(REPO_ROOT, "99.0.0")


def test_manifest_is_immutable_and_machine_readable(tmp_path: Path) -> None:
    module = _load_script()
    digest = "sha256:" + "a" * 64
    offline_id = "sha256:" + "c" * 64
    payload = module.build_manifest(
        version="1.0.0",
        source_commit="b" * 40,
        migration_head="0001_initial_schema",
        backend_image="ghcr.io/example/dramaforge-backend",
        backend_tag="v1.0.0",
        backend_digest=digest,
        backend_offline_id=offline_id,
        frontend_image="ghcr.io/example/dramaforge-frontend",
        frontend_tag="v1.0.0",
        frontend_digest="sha256:" + "d" * 64,
        frontend_offline_id="sha256:" + "e" * 64,
        proxy_image="proxy",
        proxy_tag="v1",
        proxy_digest="sha256:" + "7" * 64,
        proxy_offline_id="sha256:" + "8" * 64,
        published=True,
    )
    output = tmp_path / "release-manifest.json"
    output.write_text(json.dumps(payload), encoding="utf-8")
    restored = json.loads(output.read_text(encoding="utf-8"))
    assert restored["source_commit"] == "b" * 40
    assert restored["images"]["backend"]["digest"] == digest
    assert restored["images"]["backend"]["offline_id"] == offline_id
    assert restored["images"]["frontend"]["offline_id"] == "sha256:" + "e" * 64
    assert restored["deployment_scope"]["mode"] == "self-hosted single-owner Docker"
    assert restored["offline_fixture"] == {
        "inputs": {
            "bind_address": "127.0.0.1",
            "entry_port": 8091,
            "services": ["postgres", "redis", "minio", "litellm", "api", "worker", "frontend"],
            "bootstrap_status": {
                "owner_initialized": False,
                "registration_available": True,
                "public_registration_enabled": False,
            },
        },
        "contract": [
            "bundle_identity",
            "archive_integrity",
            "entry_port",
            "installed_image_identity",
            "service_health",
            "runtime_identity",
            "bootstrap_seed",
        ],
        "probe": ["memory", "disk", "docker_version", "network"],
    }


def test_manifest_rejects_mutable_or_ambiguous_identity() -> None:
    module = _load_script()
    kwargs = {
        "version": "1.0.0",
        "source_commit": "b" * 40,
        "migration_head": "0001_initial_schema",
        "backend_image": "backend",
        "backend_tag": "v1.0.0",
        "backend_digest": "sha256:" + "a" * 64,
        "backend_offline_id": "sha256:" + "b" * 64,
        "frontend_image": "frontend",
        "frontend_tag": "v1.0.0",
        "frontend_digest": "sha256:" + "c" * 64,
        "frontend_offline_id": "sha256:" + "d" * 64,
        "proxy_image": "proxy",
        "proxy_tag": "v1",
        "proxy_digest": "sha256:" + "7" * 64,
        "proxy_offline_id": "sha256:" + "8" * 64,
        "published": False,
    }
    with pytest.raises(module.ReleaseContractError, match="source_commit"):
        module.build_manifest(**{**kwargs, "source_commit": "main"})
    with pytest.raises(module.ReleaseContractError, match="digest"):
        module.build_manifest(**{**kwargs, "backend_digest": "latest"})
    with pytest.raises(module.ReleaseContractError, match="offline image ID"):
        module.build_manifest(**{**kwargs, "frontend_offline_id": "frontend:latest"})
    with pytest.raises(module.ReleaseContractError, match="distinct images"):
        module.build_manifest(**{**kwargs, "frontend_offline_id": kwargs["backend_offline_id"]})


@pytest.mark.parametrize("offline", [False, True])
def test_bundle_checks_installer_references_against_the_manifest(tmp_path, offline):
    module = _load_script()
    manifest = module.build_manifest(
        version="1.0.0",
        source_commit="1" * 40,
        migration_head="0001_initial_schema",
        backend_image="backend",
        backend_tag="v1",
        backend_digest="sha256:" + "2" * 64,
        backend_offline_id="sha256:" + "3" * 64,
        frontend_image="frontend",
        frontend_tag="v1",
        frontend_digest="sha256:" + "4" * 64,
        frontend_offline_id="sha256:" + "5" * 64,
        proxy_image="proxy",
        proxy_tag="v1",
        proxy_digest="sha256:" + "7" * 64,
        proxy_offline_id="sha256:" + "8" * 64,
        published=True,
    )
    (tmp_path / "release-manifest.json").write_text(json.dumps(manifest))
    version, source, backend, frontend, proxy = module.RELEASE_IDENTITY
    values = {version: manifest["version"], source: manifest["source_commit"]}
    for role, key in (("backend", backend), ("frontend", frontend), ("proxy", proxy)):
        image = manifest["images"][role]
        values[key] = f"{role}:{image['tag']}" if offline else f"{role}@{image['digest']}"
        if offline:
            values[key + "_ID"] = image["offline_id"]
    release_env = tmp_path / "release.env"
    release_env.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    options = ["check-bundle", "--root", str(tmp_path), *(["--offline"] if offline else [])]
    assert module.main(options) == 0

    key = backend + "_ID" if offline else backend
    previous = values[key]
    values[key] = ("sha256:" if offline else "backend@sha256:") + "6" * 64
    release_env.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    assert module.main(options) == 2
    values[key] = previous

    duplicate_field = "offline_id" if offline else "digest"
    shared = manifest["images"]["backend"][duplicate_field]
    manifest["images"]["frontend"][duplicate_field] = shared
    (tmp_path / "release-manifest.json").write_text(json.dumps(manifest))
    key = frontend + "_ID" if offline else frontend
    values[key] = shared if offline else f"frontend@{shared}"
    release_env.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    with pytest.raises(module.ReleaseContractError, match="distinct images"):
        module.bundle_identity(tmp_path, offline=offline)


def test_release_workflow_cannot_publish_before_verification() -> None:
    import yaml

    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    config = yaml.safe_load(workflow)
    verify = config["jobs"]["verify-release-source"]
    publish = config["jobs"]["containers-and-sbom"]
    assert config["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert publish["needs"] == "verify-release-source"
    assert publish["if"] == "${{ needs.verify-release-source.result == 'success' }}"
    for job in (verify, publish):
        steps = job["steps"]
        guard = next(s for s in steps if s.get("run") == "bash scripts/verify_release_source.sh")
        assert guard["if"] == "github.ref_type == 'tag'"
        assert guard["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert not guard.get("continue-on-error")
        if job is verify:
            identity = next(s for s in steps if s.get("id") == "identity")
            assert steps.index(guard) < steps.index(identity)
            continue
        for index, step in enumerate(steps):
            if step.get("with", {}).get("push") or step.get("uses", "").startswith("softprops/"):
                assert step["if"] == "startsWith(github.ref, 'refs/tags/v')"
                assert steps.index(guard) < index
    assert "verify-release-source:" in workflow
    assert "release-platform-baseline:" not in workflow
    assert "docker-compose.quality.yml" in workflow
    assert "docker run --rm" in workflow
    assert "release_contract.py check" in workflow
    assert "run_quality_in_docker.ps1 -Stage Full" in workflow
    assert "DRAMAFORGE_VERSION=${{ needs.verify-release-source.outputs.version }}" in workflow
    assert "DRAMAFORGE_SOURCE_COMMIT=${{ github.sha }}" in workflow
    assert "release-manifest.json" in workflow
    assert "actions/setup-python" not in workflow
    assert "actions/setup-node" not in workflow


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({}, 0),
        ({"GITHUB_REPOSITORY": "fork/project"}, 1),
        ({"GITHUB_ACTOR_ID": "2"}, 1),
        ({"GITHUB_TRIGGERING_ACTOR": "someone-else"}, 1),
        ({"GITHUB_REF_PROTECTED": "false"}, 1),
        ({"GITHUB_REF": "refs/heads/dev"}, 1),
        ({"GITHUB_REF": "refs/tags/other"}, 1),
        ({"CHECKOUT": "b" * 40}, 1),
        ({"TAG_SHA": "b" * 40}, 1),
        ({"PR_NUMBER": ""}, 1),
        ({"PR_NUMBER": "11\n12"}, 1),
        ({"MERGED": "false"}, 1),
        ({"MERGED_BY": "2"}, 1),
        ({"MERGE_SHA": "b" * 40}, 1),
        ({"HEAD_REPO": "fork/project"}, 1),
        ({"BASE": "dev"}, 1),
        ({"HEAD_REF": "other"}, 1),
        ({"API_STATUS": "23"}, 23),
    ],
)
def test_release_source_guard(tmp_path: Path, changes: dict[str, str], status: int) -> None:
    # Exercise the real workflow script, replacing only Git and the three read-only API replies.
    repo = "zwb2002-yjy/dramaforge-p0"
    sha = "a" * 40
    env = {
        "PATH": f"{tmp_path}:{os.defpath}",
        "GITHUB_REPOSITORY": repo,
        "GITHUB_ACTOR_ID": "184346684",
        "GITHUB_TRIGGERING_ACTOR": "zwb2002-yjy",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_REF": "refs/tags/v1.0.0",
        "GITHUB_SHA": sha,
        "TAG_SHA": sha,
        "CHECKOUT": sha,
        "PR_NUMBER": "11",
        "MERGED": "true",
        "MERGED_BY": "184346684",
        "MERGE_SHA": sha,
        "HEAD_REPO": repo,
        "BASE": "main",
        "HEAD_REF": "dev",
        "API_STATUS": "0",
        **changes,
    }
    (tmp_path / "git").write_text(
        '#!/bin/sh\n[ "$*" = "rev-parse --verify HEAD" ] && echo "$CHECKOUT"\n'
    )
    (tmp_path / "gh").write_text(r'''#!/bin/sh
set -eu
[ "$1" = api ] || exit 91
case "$2" in
  "repos/$GITHUB_REPOSITORY/commits/$GITHUB_REF") echo "$TAG_SHA" ;;
  "repos/$GITHUB_REPOSITORY/commits/$GITHUB_SHA/pulls") echo "$PR_NUMBER" ;;
  "repos/$GITHUB_REPOSITORY/pulls/11")
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$MERGED" "$MERGED_BY" "$MERGE_SHA" \
      "$GITHUB_REPOSITORY" "$BASE" "$HEAD_REPO" "$HEAD_REF"
    exit "$API_STATUS" ;;
  *) exit 92 ;;
esac
''')
    for executable in ("gh", "git"):
        (tmp_path / executable).chmod(0o755)
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/verify_release_source.sh")], cwd=tmp_path,
        env=env, text=True, capture_output=True, check=False,
    )
    assert result.returncode == status, result.stderr
    assert ("Verified release source" in result.stdout) == (status == 0)


def test_release_workflow_packages_installable_online_and_offline_bundles() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    for required in (
        "docker-compose.yml",
        "docker-compose.offline.yml",
        ".env.example",
        "install.ps1",
        "install.sh",
        "infra/litellm/config.yaml",
        "infra/postgres/init.sql",
        "release.env",
        "release-manifest.json",
        "images.tar.gz",
    ):
        assert required in workflow
    assert "docker compose config --images" in workflow
    assert "docker save" in workflow
    assert "docker save --output" not in workflow
    assert 'if [[ "${#runtime_images[@]}" -ne "${#expected_images[@]}" ]]' in workflow
    for image in (
        "pgvector/pgvector:0.8.7-pg15-bookworm",
        "redis:7-alpine",
        "quay.io/minio/minio:RELEASE.2024-12-18T13-15-44Z",
        '"$PROXY_IMAGE:$IMAGE_TAG"',
    ):
        assert image in workflow
    # Docker Hub removed `minio/minio`; the offline bundle must name the registry
    # that actually serves the pinned tag, or the release smoke test cannot pull it.
    assert "minio/minio:RELEASE" not in workflow.replace("quay.io/minio/minio:RELEASE", "")
    assert "dramaforge-online-v*.zip" in workflow
    assert "dramaforge-offline-linux-amd64-v*.tar.gz" in workflow


def test_offline_bundle_is_flat_and_carries_one_compressed_image_archive() -> None:
    """The offline bundle must be installable exactly as documented.

    `install.sh --offline` and `install.ps1 -Offline` read `release.env` and
    `images.tar.gz` from the directory they are invoked in, and the README
    tells the user to extract the archive and run the installer there. So the
    archive root has to hold the installer, `release.env` and the image archive,
    and the image archive has to be written compressed in one pass: saving an
    uncompressed `images.tar` and then gzipping it needs room for both copies at
    once, which is what exhausted the runner disk and failed the bundle step.
    """
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    pack = workflow[
        workflow.index("- name: Create online and offline release bundles") :
        workflow.index("- name: Create checksums")
    ]
    assert 'tar -czf "${offline_dir}.tar.gz" -C "$offline_dir" .' in pack
    assert 'docker save "${runtime_images[@]}" | gzip -c > "$offline_dir/images.tar.gz"' in pack
    assert 'gzip -t "$offline_dir/images.tar.gz"' in pack
    assert 'tar -czf "${offline_dir}.tar.gz" "$offline_dir"' not in pack
    assert 'images.tar"' not in pack
    assert 'rm -rf "$online_dir" "$offline_dir"' in pack

    # Tagged package inputs have no container references after smoke teardown.
    # Do not remove them before the archive is written.
    bundle_step = workflow.index("- name: Create online and offline release bundles")
    for line in workflow[:bundle_step].splitlines():
        if line.split()[:3] == ["docker", "image", "prune"]:
            command = shlex.split(line.strip(), comments=True)
            assert not any(
                option == "--all"
                or (option.startswith("-") and not option.startswith("--") and "a" in option)
                for option in command[3:]
            ), "image prune --all deletes unused tagged package inputs"

    for installer in (REPO_ROOT / "install.sh", REPO_ROOT / "install.ps1"):
        installer_text = installer.read_text(encoding="utf-8")
        assert "images.tar.gz" in installer_text
        assert "images.tar'" not in installer_text
        assert "images.tar " not in installer_text

    deployment = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "images.tar.gz" in deployment
    assert "images.tar`" not in deployment


def test_temporary_build_proxy_is_not_persisted_in_release_inputs() -> None:
    temporary_proxy_port = "78" + "97"
    forbidden_proxy_values = (
        f"127.0.0.1:{temporary_proxy_port}",
        f"host.docker.internal:{temporary_proxy_port}",
    )
    release_inputs = (
        REPO_ROOT / ".env.example",
        REPO_ROOT / "docker-compose.yml",
        REPO_ROOT / "docker-compose.build.yml",
        REPO_ROOT / "docker-compose.offline.yml",
        REPO_ROOT / "install.ps1",
        REPO_ROOT / "install.sh",
        REPO_ROOT / ".github" / "workflows" / "release.yml",
    )
    for path in release_inputs:
        text = path.read_text(encoding="utf-8")
        for value in forbidden_proxy_values:
            assert value not in text
