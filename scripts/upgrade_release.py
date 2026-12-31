#!/usr/bin/env python3
"""Coordinate a packaged, single-host upgrade and its separately authorized reopening."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import maintenance_cold_backup as cold
from release_contract import RELEASE_IDENTITY as IDENTITY
from release_contract import ReleaseContractError, bundle_identity

ROLES = ("api", "dispatcher", "worker-default", "worker-heavy", "worker-encode", "worker-director")
BACKEND_SERVICES = ("api", "worker")
REQUIRED = {
    "project",
    "installed_compose_files",
    "repository",
    "password_file",
    "staging_parent",
    "state_dir",
    "restore_target_config",
    "restore_env_file",
    "restore_network",
}
DAEMONS = ("redis", "litellm", *BACKEND_SERVICES, "frontend")
STORAGE = ("postgres", "minio")
CHECKS = {
    "alembic_head",
    "objects",
    "pending_operations",
    "runtime_db_access",
    "queue_idempotency",
    "running_lease",
    "unknown_submission_identity",
}
docker = cold._docker


class UpgradeError(ValueError):
    """An operator-safe explanation; never include settings or arguments."""


def safe_reason(error: BaseException) -> str:
    if isinstance(error, (UpgradeError, cold.ColdBackupError)) or re.fullmatch(
        r"(?:(?:restore|capture) refused: [A-Z0-9_]+|Docker [a-z]+ failed \([0-9]+\))", str(error)
    ):
        return str(error)
    return type(error).__name__


def need(ok: object, message: str) -> None:
    if not ok:
        raise UpgradeError(message)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def private_write(path: Path, content: str) -> None:
    temp = path.with_name(path.name + ".updating." + secrets.token_hex(8))
    try:
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
            "w",
            encoding="utf-8",
            newline="\n",
        ) as writer:
            writer.write(content)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def env_values(body: str) -> dict[str, str]:
    result = {}
    for line in body.splitlines():
        if match := re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=(.*)$", line):
            k, v = match.groups()
            need(k not in result, "duplicate dotenv key")
            result[k] = v.strip()
    return result


def replace_env(body: str, values: dict[str, str]) -> str:
    remaining = dict(values)
    output = []
    for line in body.splitlines():
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=", line)
        if match and match[1] in remaining:
            line = match[1] + "=" + remaining.pop(match[1])
        output.append(line)
    return "\n".join([*output, *(k + "=" + v for k, v in remaining.items())]) + "\n"


def absolute(value: str, *, directory: bool = False) -> Path:
    path = Path(value)
    need(path.is_absolute(), "upgrade paths must be absolute")
    resolved = path.resolve(strict=True)
    need(resolved.is_dir() if directory else resolved.is_file(), "invalid upgrade path")
    return resolved


def compose(project: str, files: list[Path], env: Path, *args: str) -> str:
    command = ["compose", "--project-name", project, "--env-file", str(env)]
    for file in files:
        command.extend(("-f", str(file)))
    return docker(*command, *args)


def require_supported_migration(source_head: str, target_head: str) -> None:
    """Reject a retired database lineage before any backup or maintenance switch."""
    target_uses_initial_schema = re.fullmatch(r"\d{4}_\w+", target_head) is not None
    source_uses_retired_chain = re.fullmatch(r"\d{8}_\d{4}", source_head) is not None
    need(
        not (target_uses_initial_schema and source_uses_retired_chain),
        "This database uses the retired migration chain. Install into a separate empty instance "
        "and retain the existing database and volumes.",
    )


def run_migration(project: str, files: list[Path], env: Path, state: Path, image_id: str) -> None:
    # Offline tags may be retagged after import. The irreversible job always uses
    # the image ID matched to the verified release bundle at preflight.
    with cold._pinned_images({"api": image_id}, state) as pin:
        compose(project, [*files, pin], env, "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "api", "-m", "app.prepare_database")


def app_services(backend: str, frontend: str, proxy: str) -> dict[str, str]:
    need(len({backend, frontend, proxy}) == 3, "release components must use distinct images")
    return {**dict.fromkeys(BACKEND_SERVICES, backend), "frontend": frontend, "litellm": proxy}


def check_app_services(services: dict, images: dict[str, str]) -> None:
    for name, expected in images.items():
        need(
            services.get(name, {}).get("image") == expected,
            "Compose application image missing or mismatched: " + name,
        )


def image_identity(image: str, sha: str, version: str) -> str:
    raw = docker(
        "image",
        "inspect",
        "--format",
        '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} '
        '{{index .Config.Labels "org.opencontainers.image.version"}}',
        image,
    )
    parts = raw.split()
    need(
        len(parts) == 3
        and cold.LOCAL_IMAGE_ID.fullmatch(parts[0])
        and (not cold.LOCAL_IMAGE_ID.fullmatch(image) or parts[0] == image)
        and parts[1:] == [sha, version],
        "image ID or OCI source revision mismatch",
    )
    return parts[0]


def storage_ids(project: str) -> dict[str, str]:
    rows = cold._containers()
    return {service: cold._service(rows, project, service)["id"] for service in STORAGE}


def require_running_image(project: str, service: str, image: str) -> None:
    row = cold._service(cold._containers(), project, service)
    need(
        row["image"] == image and row["state"] == "running", f"{service} image disagrees with release"
    )


def _inspect_recovery_database() -> None:
    """Execute inside the selected release image."""
    import json
    import os

    import psycopg
    from app.maintenance.postgres_inventory import PENDING_IDENTITIES, fingerprint

    with psycopg.connect(
        os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        pending = fingerprint(db.execute(PENDING_IDENTITIES))
        epochs = fingerprint(
            db.execute(
                "SELECT 'control',turn_id::text,project_id::text,lease_epoch "
                "FROM director_runtime_controls UNION ALL SELECT 'turn',id::text,"
                "project_id::text,agent_control_epoch FROM director_turns ORDER BY 1,2"
            )
        )
        print(json.dumps({"pending": pending, "control_epochs": epochs}))


def recovery_facts(command: Any) -> dict[str, str]:
    data = json.loads(
        command(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "python",
            "api",
            "-c",
            inspect.getsource(_inspect_recovery_database) + "\n_inspect_recovery_database()",
        )
    )
    need(
        set(data) == {"pending", "control_epochs"}
        and all(re.fullmatch("[a-f0-9]{64}", v) for v in data.values()),
        "unavailable durable recovery identity evidence",
    )
    return data


def _check_application_reads() -> None:
    """Execute inside the selected release image."""
    import asyncio
    import json
    from urllib.parse import urlsplit

    import psycopg
    import redis
    from app.config import get_settings
    from app.director.runtime.checkpoint import verify_checkpoint_store
    from minio import Minio

    s = get_settings()
    asyncio.run(verify_checkpoint_store(s))
    with psycopg.connect(s.database_url.replace("postgresql+asyncpg://", "postgresql://")) as db:
        db.execute("SET TRANSACTION READ ONLY")
        flags = db.execute(
            "SELECT bool_or(rolsuper OR rolbypassrls) FROM pg_roles "
            "WHERE pg_has_role(current_user,oid,'MEMBER')"
        ).fetchone()
        if flags != (False,):
            raise RuntimeError("APP_ROLE_PRIVILEGED")
        db.execute("SELECT id FROM projects LIMIT 1").fetchall()
        db.execute("SELECT id FROM node_runs WHERE status = 'queued' LIMIT 1").fetchall()
    with redis.Redis.from_url(s.redis_url, socket_timeout=5) as connection:
        if not connection.ping():
            raise RuntimeError("QUEUE_UNAVAILABLE")
    url = urlsplit(s.minio_endpoint)
    store = Minio(
        url.netloc,
        secure=url.scheme == "https",
        access_key=s.minio_access_key,
        secret_key=s.minio_secret_key,
    )
    if not store.bucket_exists(s.minio_bucket):
        raise RuntimeError("MEDIA_BUCKET_UNAVAILABLE")
    sample = next(
        (obj for obj in store.list_objects(s.minio_bucket, recursive=True) if obj.size), None
    )
    if sample:
        response = store.get_object(s.minio_bucket, sample.object_name, length=1)
        try:
            if len(response.read(1)) != 1:
                raise RuntimeError("MEDIA_BYTES_UNAVAILABLE")
        finally:
            response.close()
            response.release_conn()
    print(
        json.dumps(
            {
                "restricted_role": True,
                "checkpoint": True,
                "queued_runs": True,
                "redis": True,
                "media": "byte_read" if sample else "empty_bucket",
            }
        )
    )


def app_read_probe(project: str) -> dict:
    api = cold._service(cold._containers(), project, "api")
    facts = json.loads(
        docker(
            "exec",
            api["id"],
            "python",
            "-c",
            inspect.getsource(_check_application_reads) + "\n_check_application_reads()",
        )
    )
    need(
        all(
            facts.get(key) is True
            for key in ("restricted_role", "checkpoint", "queued_runs", "redis")
        )
        and facts.get("media") in ("empty_bucket", "byte_read"),
        "live recovery read checks failed",
    )
    return facts


def daemon_facts(project: str, sha: str, image: str, mode: str, head: str | None = None) -> dict:
    rows = cold._containers()
    facts = {}
    for role in ROLES:
        row = cold._service(rows, project, "api" if role == "api" else "worker")
        need(
            row["state"] == "running" and row["image"] == image and not any(row["ports"].values()),
            "unexpected or unavailable runtime: " + role,
        )
        cmd = (
            [
                "python",
                "-c",
                (
                    "import urllib.request as u;print(u.build_opener(u.ProxyHandler({})).open("
                    "'http://localhost:8000/health',timeout=8).read().decode())"
                ),
            ]
            if role == "api"
            else ["python", "-m", "app.workers.process_readiness", role]
        )
        result = json.loads(docker("exec", row["id"], *cmd))
        profile = {"runtime_admission_mode": mode, "source_commit": sha, "service": role}
        expected = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
        need(
            all(result.get(k) == v for k, v in profile.items())
            and result.get("mode_config_hash") == expected
            and re.fullmatch(r"[^:]+:[1-9][0-9]*:[0-9]+", result.get("process_id", "")),
            "runtime admission identity mismatch: " + role,
        )
        if role == "api":
            need(
                result.get("db") == "up"
                and result.get("migration_head")
                and (not head or result["migration_head"] == head),
                "unexpected database head",
            )
        facts[role] = {
            **profile,
            "container": row["id"],
            "image": image,
            "process_id": result["process_id"],
            "mode_config_hash": expected,
        }
        if role == "api":
            facts[role]["migration_head"] = result["migration_head"]
    return facts


def stop_for_switch(project: str) -> None:
    rows = cold._containers()
    unclean = []
    for service in ("frontend", *BACKEND_SERVICES):
        for row in rows.values():
            if (
                row["project"] == project
                and row["service"] == service
                and row["state"] == "running"
            ):
                codes = cold._stop_writer(row)
                outcome = docker(
                    "inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", row["id"]
                )
                if outcome not in {f"exited:{code}" for code in codes}:
                    unclean.append(service)
    need(not unclean, "runtime did not stop cleanly: " + ", ".join(unclean))


def endpoint(value: str) -> tuple[str, int | None, str]:
    url = urlsplit(value)
    need(url.hostname and url.scheme, "incomplete deployed storage endpoint")
    return url.hostname, url.port, unquote(url.path)


def check_deployment(
    old: dict, new: dict, project: str, expected_hashes: dict[str, str], state: Path
) -> None:
    # Ensure that the old, already backed-up storage will be the candidate's storage.
    for name in STORAGE:
        need(
            old[name]["image"] == new[name]["image"]
            and old[name]["volumes"] == new[name]["volumes"]
            and old[name].get("networks") == new[name].get("networks"),
            "storage replacement requires a separately assessed migration: " + name,
        )
    need(not new["redis"].get("volumes"), "explicit Redis storage needs separate migration")
    for role in BACKEND_SERVICES:
        for key in ("DATABASE_URL", "MINIO_ENDPOINT"):
            before, after = old[role]["environment"].get(key), new[role]["environment"].get(key)
            if before or after:
                need(
                    before and after and endpoint(before) == endpoint(after),
                    "candidate runtime storage endpoint changed",
                )
    need(
        endpoint(old["litellm"]["environment"]["DATABASE_URL"])
        == endpoint(new["litellm"]["environment"]["DATABASE_URL"]),
        "proxy storage target mismatch",
    )
    rows = cold._containers()
    for service in (*STORAGE, *DAEMONS):
        row = cold._service(rows, project, service)
        if service in STORAGE:
            need(
                not any(cold._overlap(state.as_posix(), m["Source"]) for m in row["mounts"]),
                "upgrade state directory overlaps protected storage",
            )
        need(
            row["state"] == "running", "upgrade requires the existing steady deployment: " + service
        )
        actual = docker(
            "inspect",
            "--format",
            '{{index .Config.Labels "com.docker.compose.config-hash"}}',
            row["id"],
        )
        need(
            actual == expected_hashes.get(service),
            "installed Compose specification differs: " + service,
        )
    extra = [
        r["service"]
        for r in rows.values()
        if r["project"] == project
        and r["state"] == "running"
        and r["service"] not in (*STORAGE, *DAEMONS)
    ]
    need(not extra, "unexpected active services in source deployment")


def verifier_files(directory: Path, cfg: dict, state: Path) -> tuple[Path, Path, Path]:
    """Use only explicit supplied credentials. Process environment names are never forwarded."""
    config = json.loads(absolute(cfg["restore_target_config"]).read_text(encoding="utf-8-sig"))
    need(config.get("runtime_credential_ref"), "restricted restore runtime credential required")
    items = [(config, "runtime_credential_ref")]
    items.extend((member, "credential_ref") for member in config["databases"] + config["buckets"])
    aliases: dict[str, str] = {}
    for member, key in items:
        original = member.get(key)
        need(
            isinstance(original, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", original),
            "target credential_ref must name an explicit environment variable",
        )
        member[key] = aliases.setdefault(original, f"RESTORE_CREDENTIAL_{len(aliases)}")
    values: dict[str, str] = {}
    for line in absolute(cfg["restore_env_file"]).read_text(encoding="utf-8-sig").splitlines():
        name, equals, value = line.lstrip().removeprefix("export ").partition("=")
        if name in aliases:
            mapped = aliases[name]
            need(
                equals and value and mapped not in values, "missing or duplicate restore credential"
            )
            values[mapped] = value
    need(len(values) == len(aliases), "required restore credentials are missing")
    credentials = directory / ".env.credentials"
    private_write(credentials, "".join(k + "=" + v + "\n" for k, v in values.items()))
    targets, receipt = directory / "target.json", directory / "receipt.json"
    private_write(targets, json.dumps(config))
    private_write(receipt, (state / "backup.json").read_text(encoding="utf-8"))
    # A non-root verifier reads these two directly mounted non-secret documents.
    # Only the host Docker client reads the 0600 environment file.
    targets.chmod(0o644)
    receipt.chmod(0o644)
    return credentials, targets, receipt


def restore(snapshot: dict, state: Path, cfg: dict, image: str, root: Path, verifier: str) -> dict:
    network = cfg["restore_network"]
    inspected = json.loads(docker("network", "inspect", "--format", "{{json .}}", network))
    need(
        inspected["Internal"]
        and inspected["Driver"] == "bridge"
        and (inspected.get("Labels") or {}).get("com.docker.compose.project") != cfg["project"],
        "restore network must be isolated from the source stack",
    )
    with tempfile.TemporaryDirectory(prefix=".env.verifier-", dir=state) as scratch:
        credentials, targets, receipt = verifier_files(Path(scratch), cfg, state)
        report = json.loads(
            docker(
                "run",
                "--rm",
                "--pull",
                "never",
                "--name",
                verifier,
                "--network",
                inspected["Id"],
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--env-file",
                str(credentials),
                "-v",
                str(absolute(cfg["repository"], directory=True)) + ":/repo",
                "-v",
                str(absolute(cfg["password_file"])) + ":/key:ro",
                "-v",
                str(targets) + ":/target.json:ro",
                "-v",
                str(receipt) + ":/receipt.json:ro",
                "-v",
                str(root / "scripts") + ":/workspace/scripts:ro",
                "--entrypoint",
                "python",
                image,
                "/workspace/scripts/p0_backup_restore.py",
                "restore-verify",
                "--repository",
                "/repo",
                "--password-file",
                "/key",
                "--snapshot",
                snapshot["snapshot_id"],
                "--receipt",
                "/receipt.json",
                "--target-config",
                "/target.json",
                "--staging",
                "/tmp/df-restore-stage",
            )
        )
    need(
        report.get("stage") == "resources_restored"
        and report.get("snapshot_id") == snapshot["snapshot_id"]
        and report.get("manifest_hash") == snapshot["manifest_hash"]
        and set(report.get("runtime_database_checks", [])) >= CHECKS
        and report.get("database_members_restored") == snapshot["database_count"]
        and report.get("buckets_restored") == snapshot["bucket_count"]
        and report.get("objects_verified") == snapshot["object_count"],
        "incomplete restore evidence",
    )
    private_write(state / "restore.json", json.dumps(report, sort_keys=True))
    return report


def local_engine() -> None:
    engine = os.environ.get("DOCKER_HOST") or docker(
        "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
    )
    need(engine.startswith(("npipe://", "unix://")), "upgrade requires the local Docker engine")


def candidate(root: Path, offline: bool) -> tuple[dict, dict[str, str]]:
    required = {
        "release.env",
        "release-manifest.json",
        "infra/postgres/init.sql",
        "infra/litellm/config.yaml",
        "infra/litellm/proxy_policy.py",
        "infra/litellm/transport_policy.py",
        "infra/litellm/context_budget.py",
        "docker-compose.yml",
        "scripts/release_contract.py",
        "scripts/upgrade_release.py",
        "scripts/maintenance_cold_backup.py",
        "scripts/evidence_context.py",
        "scripts/p0_backup_restore.py",
    }
    if offline:
        required.update(("docker-compose.offline.yml", "images.tar.gz"))
    entries: dict[str, str] = {}
    for entry in (root / "BUNDLE_SHA256SUMS").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  \./([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)", entry)
        need(match and ".." not in match[2].split("/"), "invalid release checksum entry")
        assert match
        need(match[2] not in entries, "duplicate release checksum")
        entries[match[2]] = match[1]
    need(required <= entries.keys(), "release bundle lacks required upgrade checksums")
    for name, expected in entries.items():
        file = (root / name).resolve(strict=True)
        need(
            file.is_relative_to(root) and digest(file) == expected, "release bundle checksum failed"
        )
    try:
        return bundle_identity(root, offline=offline)
    except ReleaseContractError as exc:
        raise UpgradeError(str(exc)) from exc


def run_upgrade(root: Path, config_path: Path, *, offline: bool, open_normal: bool) -> None:
    cfg = json.loads(config_path.read_text(encoding="utf-8-sig"))
    need(set(cfg) == REQUIRED, "upgrade config fields differ from the documented schema")
    project = cfg["project"]
    need(re.fullmatch("[a-z0-9][a-z0-9_-]*", project), "invalid Compose project")
    src_files = [absolute(p) for p in cfg["installed_compose_files"]]
    need(src_files and len(set(src_files)) == len(src_files), "original Compose file set required")
    dst_files = [root / "docker-compose.yml"]
    if offline:
        dst_files.append(root / "docker-compose.offline.yml")
    state = absolute(cfg["state_dir"], directory=True)
    need(
        not state.is_relative_to(root) and not root.is_relative_to(state),
        "state_dir must be a dedicated directory outside the release tree",
    )
    for key in (
        "repository",
        "staging_parent",
        "password_file",
        "restore_env_file",
        "restore_target_config",
    ):
        other = Path(cfg[key]).resolve(strict=True)
        need(
            not state.is_relative_to(other) and not other.is_relative_to(state),
            "upgrade state must be separate from backup paths and credential files",
        )
    manifest, release = candidate(root, offline)
    release_image_refs = {name: release[name] for name in IDENTITY[2:]}
    env = root / ".env"
    old_body = env.read_text(encoding="utf-8-sig")
    old = env_values(old_body)
    need(all(old.get(name) for name in IDENTITY), "existing release identity required")
    # The caller's shell must never override either file during Compose interpolation.
    # Compose control and Docker client connection variables are considered separately.
    local_engine()
    declared = set(old)
    for path in (*src_files, *dst_files):
        declared.update(
            re.findall(
                r"(?<!\$)\$\{?([A-Za-z_][A-Za-z0-9_]*)", path.read_text(encoding="utf-8-sig")
            )
        )
    for key in [
        key
        for key in os.environ
        if key in declared
        or key in IDENTITY
        or key.startswith("COMPOSE_")
        or key in {"RUNTIME_ADMISSION_MODE", "SESSION_SECRET"}
    ]:
        os.environ.pop(key)
    journal_path = root / ".dramaforge-upgrade.json"
    journal = json.loads(journal_path.read_text()) if journal_path.exists() else {}
    lock = root / ".dramaforge-upgrade.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as writer:
        writer.write(str(os.getpid()))
    source_sha, target_sha = old[IDENTITY[1]], manifest["source_commit"]
    pending = state / (".env.candidate-" + secrets.token_hex(12))
    guard = None
    pins = ExitStack()
    target_pin: Path | None = None

    def record(phase: str, **details: Any) -> None:
        journal.update(phase=phase, **details)
        private_write(journal_path, json.dumps(journal, sort_keys=True))
        private_write(state / "upgrade.json", json.dumps(journal, sort_keys=True))

    def old_cmd(*args: str) -> str:
        return compose(project, src_files, env, *args)

    def new_cmd(*args: str) -> str:
        files = [*dst_files, target_pin] if target_pin else dst_files
        return compose(project, files, pending, *args)

    def services(command: Any) -> dict:
        return json.loads(command("config", "--format", "json"))[
            "services"
        ]

    def up(command: Any, *services: str) -> None:
        command(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--wait",
            "--wait-timeout",
            "180",
            *services,
        )

    try:
        source_image = image_identity(old[IDENTITY[2]], source_sha, old[IDENTITY[0]])
        source_gateway = image_identity(old[IDENTITY[3]], source_sha, old[IDENTITY[0]])
        source_proxy = image_identity(old[IDENTITY[4]], source_sha, old[IDENTITY[0]])
        source_images = app_services(source_image, source_gateway, source_proxy)
        require_running_image(project, "litellm", source_proxy)
        require_running_image(project, "frontend", source_gateway)
        guard = docker(
            "create",
            "--name",
            project + "-release-upgrade-lock",
            "--network",
            "none",
            "--pull",
            "never",
            "--read-only",
            "--label",
            "org.dramaforge.maintenance.project=" + project,
            "--entrypoint",
            "true",
            source_image,
        )
        expected_sha = journal.get("candidate") == target_sha
        if open_normal:
            need(
                expected_sha
                and journal.get("phase") == "recovery_only"
                and journal.get("project") == project
                and journal.get("config_hash") == digest(config_path)
                and journal.get("backup_hash") == digest(state / "backup.json")
                and journal.get("restore_hash") == digest(state / "restore.json")
                and journal.get("env_hash") == digest(env)
                and journal.get("storage") == storage_ids(project)
                and journal.get("compose_hashes") == [digest(p) for p in dst_files]
                and journal.get("release_image_refs") == release_image_refs
                and old.get("RUNTIME_ADMISSION_MODE") == "recovery_only"
                and old[IDENTITY[0]] == release[IDENTITY[0]]
                and source_sha == target_sha
                and old[IDENTITY[2]] == journal.get("image")
                and old[IDENTITY[3]] == journal.get("gateway_image"),
                "no verified recovery-only upgrade matches this opening request",
            )
            need(
                journal["image"] == source_image and journal["gateway_image"] == source_gateway
                and journal["proxy_image"] == source_proxy,
                "candidate image changed",
            )
            if offline:
                need(
                    source_image == manifest["images"]["backend"]["offline_id"]
                    and source_gateway == manifest["images"]["frontend"]["offline_id"]
                    and source_proxy == manifest["images"]["proxy"]["offline_id"],
                    "candidate does not match the offline image IDs",
                )
            private_write(pending, old_body)
            check_app_services(services(new_cmd), source_images)
            target_pin = pins.enter_context(cold._pinned_images(source_images, state))
            daemon_facts(
                project, target_sha, source_image, "recovery_only", manifest["migration_head"]
            )
            app_read_probe(project)
            recovery = old_body
            normal = replace_env(recovery, {"RUNTIME_ADMISSION_MODE": "normal"})
            record("opening")
            try:
                stop_for_switch(project)
                private_write(pending, normal)
                up(new_cmd, *BACKEND_SERVICES)
                normal_facts = daemon_facts(
                    project, target_sha, source_image, "normal", manifest["migration_head"]
                )
                private_write(env, normal)
                up(new_cmd, "frontend")
                require_running_image(project, "frontend", source_gateway)
                record("normal", normal_processes=normal_facts)
            except BaseException:
                # Never leave the normal writer set active after a failed opening.
                stop_for_switch(project)
                private_write(env, recovery)
                private_write(pending, recovery)
                up(new_cmd, *BACKEND_SERVICES)
                daemon_facts(
                    project, target_sha, source_image, "recovery_only", manifest["migration_head"]
                )
                up(new_cmd, "frontend")
                require_running_image(project, "frontend", source_gateway)
                record("recovery_only")
                raise
            return

        need(
            journal.get("phase") in (None, "normal", "source_restored")
            and source_sha != target_sha
            and re.fullmatch("[a-f0-9]{40}", source_sha)
            and old.get("RUNTIME_ADMISSION_MODE", "normal") == "normal",
            "another upgrade or recovery decision is pending",
        )
        need(not any(state.iterdir()), "a fresh, empty state_dir is required for a new upgrade")
        for key in ("password_file", "restore_target_config", "restore_env_file"):
            absolute(cfg[key])
        for key in ("repository", "staging_parent"):
            absolute(cfg[key], directory=True)
        facts = daemon_facts(project, source_sha, source_image, "normal")
        require_supported_migration(facts["api"]["migration_head"], manifest["migration_head"])
        if offline:
            need(
                not {old[k] for k in IDENTITY[2:]} & {release[k] for k in IDENTITY[2:]},
                "an offline upgrade requires distinct release image tags",
            )
            archive = (root / "images.tar.gz").resolve(strict=True)
            docker("load", "--input", str(archive))
        else:
            for key in IDENTITY[2:]:
                docker("pull", release[key])
        need(
            image_identity(old[IDENTITY[2]], source_sha, old[IDENTITY[0]]) == source_image
            and image_identity(old[IDENTITY[3]], source_sha, old[IDENTITY[0]]) == source_gateway
            and image_identity(old[IDENTITY[4]], source_sha, old[IDENTITY[0]]) == source_proxy,
            "candidate import changed an existing release image",
        )
        new_image = image_identity(release[IDENTITY[2]], target_sha, manifest["version"])
        new_gateway = image_identity(release[IDENTITY[3]], target_sha, manifest["version"])
        new_proxy = image_identity(release[IDENTITY[4]], target_sha, manifest["version"])
        target_images = app_services(new_image, new_gateway, new_proxy)
        if offline:
            need(
                new_image == manifest["images"]["backend"]["offline_id"]
                and new_gateway == manifest["images"]["frontend"]["offline_id"]
                and new_proxy == manifest["images"]["proxy"]["offline_id"],
                "loaded images do not match the offline image IDs",
            )
        # A target session key is generated privately. BYOK and proxy secrets are retained.
        recovery_body = replace_env(
            old_body,
            {
                **release,
                IDENTITY[2]: new_image,
                IDENTITY[3]: new_gateway,
                IDENTITY[4]: new_proxy,
                "SESSION_SECRET": secrets.token_urlsafe(48),
                "RUNTIME_ADMISSION_MODE": "recovery_only",
            },
        )
        private_write(pending, recovery_body)
        old_services = services(old_cmd)
        new_services = services(new_cmd)
        check_app_services(old_services, app_services(*(old[k] for k in IDENTITY[2:])))
        check_app_services(new_services, target_images)
        claimed = dict(line.split() for line in old_cmd("config", "--hash", "*").splitlines())
        check_deployment(old_services, new_services, project, claimed, state)
        source_pin = pins.enter_context(cold._pinned_images(source_images, state))
        target_pin = pins.enter_context(cold._pinned_images(target_images, state))
        pinned_source = replace_env(old_body, {IDENTITY[2]: source_image, IDENTITY[3]: source_gateway, IDENTITY[4]: source_proxy})

        def maintenance_cmd(*args: str) -> str:
            return compose(project, [*src_files, source_pin], env, *args)

        journal = {}
        record(
            "preparing",
            project=project,
            candidate=target_sha,
            old_source=source_sha,
            old_processes=facts,
            source_gateway_image=source_gateway,
            config_hash=digest(config_path),
            image=new_image,
            gateway_image=new_gateway,
            proxy_image=new_proxy,
            release_image_refs=release_image_refs,
            storage=storage_ids(project),
            compose_hashes=[digest(p) for p in dst_files],
        )
        migration_started = False
        changed_mode = False
        try:
            stop_for_switch(project)
            private_write(
                env, replace_env(pinned_source, {"RUNTIME_ADMISSION_MODE": "maintenance"})
            )
            changed_mode = True
            up(maintenance_cmd, *BACKEND_SERVICES)
            held_processes = daemon_facts(
                project, source_sha, source_image, "maintenance", facts["api"]["migration_head"]
            )
            durable = recovery_facts(maintenance_cmd)
            record(
                "maintenance", maintenance_processes=held_processes, original_recovery_facts=durable
            )
            backup_args = argparse.Namespace(
                project=project,
                compose_file=src_files,
                env_file=env,
                repository=Path(cfg["repository"]),
                staging_parent=Path(cfg["staging_parent"]),
                password_file=Path(cfg["password_file"]),
                report=state / "backup.json",
                postgres="postgres",
                proxy_db="postgres",
                minio="minio",
                api="api",
                proxy="litellm",
                checkpoint_db=None,
                maintenance="api",
            )

            def verify(receipt: dict, verifier: str) -> None:
                need(
                    receipt["deployment"]["app_image"] == source_image
                    and receipt["deployment"]["app_schema_version"]
                    == facts["api"]["migration_head"],
                    "backup source image or head changed",
                )
                restore(receipt, state, cfg, new_image, root, verifier)

            cold.backup(backup_args, verify_and_hold=verify, expected_app_image=source_image)
            record(
                "migration_pending",
                backup_hash=digest(state / "backup.json"),
                restore_hash=digest(state / "restore.json"),
            )
            migration_started = True
            record("migrating")
            run_migration(project, dst_files, pending, state, new_image)
            need(
                recovery_facts(new_cmd) == durable,
                "migration changed unresolved identities or control epochs",
            )
            # Redis contains transient notifications only. Provision a fresh anonymous
            # Redis data volume; persisted PG/Outbox identities drive reconstruction.
            need(
                not new_services["redis"].get("volumes"),
                "explicit Redis storage needs separate migration",
            )
            new_cmd(
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                "--force-recreate",
                "--renew-anon-volumes",
                "--wait",
                "redis",
            )

            up(new_cmd, "litellm")
            require_running_image(project, "litellm", new_proxy)
            up(new_cmd, *BACKEND_SERVICES)
            recovered = daemon_facts(
                project, target_sha, new_image, "recovery_only", manifest["migration_head"]
            )
            checks = app_read_probe(project)
            private_write(env, recovery_body)
            up(new_cmd, "frontend")
            require_running_image(project, "frontend", new_gateway)
            record(
                "recovery_only",
                recovery_processes=recovered,
                env_hash=digest(env),
                runtime_checks=checks,
            )
        except BaseException as error:
            if migration_started:
                record("migration_interrupted", failure=safe_reason(error))
                stop_for_switch(project)
            else:
                record("source_resuming", failure=safe_reason(error))
                if changed_mode:
                    stop_for_switch(project)
                private_write(pending, pinned_source)

                def prior_cmd(*args: str) -> str:
                    return compose(project, [*src_files, source_pin], pending, *args)

                # Only the original deployment, already verified above, is reopened.
                up(prior_cmd, "redis")

                up(prior_cmd, "litellm")
                up(prior_cmd, *BACKEND_SERVICES)
                restored = daemon_facts(
                    project, source_sha, source_image, "normal", facts["api"]["migration_head"]
                )
                private_write(env, pinned_source)
                up(prior_cmd, "frontend")
                require_running_image(project, "frontend", source_gateway)
                record("source_restored", resumed_processes=restored)
            raise
    finally:
        pending.unlink(missing_ok=True)
        pins.close()
        if guard:
            docker("rm", guard)
        lock.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--open-normal", action="store_true")
    args = parser.parse_args()
    try:
        run_upgrade(
            args.root.resolve(strict=True),
            args.config.resolve(strict=True),
            offline=args.offline,
            open_normal=args.open_normal,
        )
    except UpgradeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        # Tool errors and JSON input can include credential values. Use only stable phase
        # data for the user; the journal remains available after interrupted migrations.
        print(
            "Upgrade stopped. Check the upgrade journal and service health. " + safe_reason(exc),
            file=sys.stderr,
        )
        return 2
    print("Verified upgrade phase: " + ("normal" if args.open_normal else "recovery_only"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
