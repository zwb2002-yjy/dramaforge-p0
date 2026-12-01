"""Exercise the shipped shell installer against Compose lifecycle outcomes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BACKEND_ID = "sha256:" + "b" * 64
FRONTEND_ID = "sha256:" + "f" * 64


@pytest.fixture
def installer_bundle(tmp_path: Path) -> tuple[Path, Path]:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "install.sh").write_bytes((REPO / "install.sh").read_bytes())
    (bundle / "release.env").write_text(
        "DRAMAFORGE_VERSION=0.1.0\nDRAMAFORGE_SOURCE_COMMIT="
        + "a" * 40
        + "\nDRAMAFORGE_BACKEND_IMAGE=backend@sha256:"
        + "e" * 64
        + "\nDRAMAFORGE_FRONTEND_IMAGE=frontend@sha256:"
        + "d" * 64
        + "\n",
        encoding="utf-8",
    )
    (bundle / ".env").write_text(
        (bundle / "release.env").read_text()
        + "DRAMAFORGE_PORT=8096\nSESSION_SECRET=retained-local-test-secret\n",
        encoding="utf-8",
    )
    (bundle / "scripts").mkdir()
    (bundle / "infra/litellm").mkdir(parents=True)
    for name in (
        "release-manifest.json",
        ".env.example",
        "docker-compose.yml",
        "scripts/release_contract.py",
        "scripts/maintenance_cold_backup.py",
        "scripts/p0_backup_restore.py",
        "scripts/upgrade_release.py",
        "scripts/evidence_context.py",
        "infra/litellm/config.yaml",
        "infra/litellm/proxy_policy.py",
        "infra/litellm/context_budget.py",
        "infra/litellm/transport_policy.py",
        "infra/litellm/bootstrap_keys.py",
    ):
        (bundle / name).write_text(
            "name: fixture\n" if name == "docker-compose.yml" else "fixture\n"
        )
    files = [path for path in bundle.rglob("*") if path.is_file() and path.name != ".env"]
    (bundle / "BUNDLE_SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
            f"./{path.relative_to(bundle).as_posix()}\n"
            for path in sorted(files)
        )
    )
    tools = tmp_path / "bin"
    tools.mkdir()
    docker = tools / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys\n"
        "args=sys.argv[1:]\n"
        "with open(os.environ['DOCKER_CALLS'],'a') as f: f.write(json.dumps(args)+'\\n')\n"
        "backend_id='sha256:'+'b'*64\n"
        "frontend_id='sha256:'+'f'*64\n"
        "if args[:2]==['image','inspect']:\n"
        " ref=args[-1]\n"
        " if os.getenv('IMAGE_MISSING'): sys.exit(8)\n"
        " image=backend_id if ref.startswith('backend') or ref==backend_id else frontend_id\n"
        " print(image+' '+os.getenv('IMAGE_SOURCE','a'*40)+' 0.1.0')\n"
        "if args[:2]==['volume','ls'] and os.getenv('EXISTING_VOLUME'): print('existing')\n"
        "if 'config' in args and '--services' in args:\n"
        " print('postgres\\napi\\nfrontend\\nmigrate\\ndatabase-bootstrap\\n"
        "litellm-bootstrap')\n"
        "if 'config' in args and '--format' in args:\n"
        " assert '--profile' in args and 'maintenance' in args\n"
        " print('{}')\n"
        "if args and args[0]=='run' and 'check-bundle' in args:\n"
        " assert backend_id in args and '--offline' not in args\n"
        " sys.exit(int(os.getenv('BUNDLE_EXIT','0')))\n"
        "if args and args[0]=='run' and 'app.install_env' in args:\n"
        " assert args[:8]==['run','--rm','-i','--network','none','--pull','never',backend_id]\n"
        " assert args[-4:]==['--backend-image',backend_id,'--frontend-image',frontend_id]\n"
        " if '--check-compose' in args:\n"
        "  assert sys.stdin.read().strip()=='{}'\n"
        "  sys.exit(int(os.getenv('CONFIG_EXIT','0')))\n"
        " print('DRAMAFORGE_VERSION=0.1.0\\nDRAMAFORGE_SOURCE_COMMIT='+'a'*40)\n"
        " print('DRAMAFORGE_BACKEND_IMAGE='+backend_id)\n"
        " print('DRAMAFORGE_FRONTEND_IMAGE='+frontend_id)\n"
        "if 'wait' in args: sys.exit(42)  # Compose cannot find already-exited jobs\n"
        "if 'ps' in args and '-q' in args:\n"
        " service=args[-1]\n"
        " if service!=os.environ.get('MISSING_INIT'): print('init-'+service)\n"
        "if args and args[0]=='inspect':\n"
        " service=args[-1].removeprefix('init-')\n"
        " calls=[json.loads(x) for x in open(os.environ['DOCKER_CALLS'])]\n"
        " n=sum(x and x[0]=='inspect' and x[-1]==args[-1] for x in calls)\n"
        " if service==os.environ.get('FAILED_INIT'): print('exited:7')\n"
        " elif os.environ.get('PENDING_ONCE')=='1' and n==1: print('running:0')\n"
        " else: print('exited:0')\n"
        "if 'up' in args:\n"
        " assert args[args.index('--pull')+1]=='never'\n"
        " assert os.environ['DRAMAFORGE_BACKEND_IMAGE']==backend_id\n"
        " assert os.environ['DRAMAFORGE_FRONTEND_IMAGE']==frontend_id\n"
        " if '--wait' in args:\n"
        "  if '--no-deps' not in args: sys.exit(42)\n"
        "  sys.exit(int(os.environ.get('HEALTH_EXIT','0')))\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    sleep = tools / "sleep"
    sleep.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    sleep.chmod(0o755)
    return bundle, tools


@pytest.mark.parametrize(
    "condition",
    ["corrupt_release", "changed_release", "pending_restore", "wrong_image", "missing_image"],
)
def test_installer_stops_before_changing_images_or_existing_identity(
    installer_bundle: tuple[Path, Path], tmp_path: Path, condition: str
) -> None:
    bundle, binaries = installer_bundle
    if condition == "corrupt_release":
        (bundle / "docker-compose.yml").write_text("changed after packaging\n")
    elif condition == "changed_release":
        env = bundle / ".env"
        env.write_text(env.read_text().replace("a" * 40, "b" * 40))
    elif condition == "pending_restore":
        (bundle / ".dramaforge-upgrade.json").write_text('{"phase":"recovery_only"}')
    previous = (bundle / ".env").read_bytes()
    calls = tmp_path / "docker-calls.jsonl"
    result = subprocess.run(
        ["sh", str(bundle / "install.sh")],
        cwd=bundle,
        capture_output=True,
        timeout=10,
        env={
            **os.environ,
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "DOCKER_CALLS": str(calls),
            "IMAGE_SOURCE": ("b" if condition == "wrong_image" else "a") * 40,
            "IMAGE_MISSING": "1" if condition == "missing_image" else "",
        },
    )
    assert result.returncode != 0
    assert (bundle / ".env").read_bytes() == previous
    commands = [json.loads(line) for line in calls.read_text().splitlines()]
    if condition in {"wrong_image", "missing_image"}:
        assert [cmd[0] for cmd in commands] == ["compose", "pull", "image"]
    else:
        assert commands == [["compose", "version"]]


@pytest.mark.parametrize("configured", [False, True])
def test_installer_uses_verified_ids_on_first_start_and_same_release_restart(
    installer_bundle: tuple[Path, Path], tmp_path: Path, configured: bool
) -> None:
    bundle, tools = installer_bundle
    env_path = bundle / ".env"
    if not configured:
        env_path.unlink()
    calls_file = tmp_path / "docker-calls.jsonl"
    env = {
        **os.environ,
        "PATH": str(tools) + os.pathsep + os.environ["PATH"],
        "DOCKER_CALLS": str(calls_file),
        "DRAMAFORGE_BACKEND_IMAGE": "wrong:backend",
        "DRAMAFORGE_FRONTEND_IMAGE": "wrong:frontend",
    }
    command = ["sh", str(bundle / "install.sh")]
    first = subprocess.run(command, cwd=bundle, env=env, capture_output=True, text=True, timeout=10)
    assert first.returncode == 0, first.stderr
    installed = env_path.read_text()
    assert f"DRAMAFORGE_BACKEND_IMAGE={BACKEND_ID}" in installed
    assert f"DRAMAFORGE_FRONTEND_IMAGE={FRONTEND_ID}" in installed
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    assert len([cmd for cmd in calls if cmd[0] == "pull"]) == 2
    assert any(cmd[0] == "run" and "--version" in cmd for cmd in calls) is not configured
    calls_file.write_text("")
    restart = subprocess.run(
        command, cwd=bundle, env=env, capture_output=True, text=True, timeout=10
    )
    assert restart.returncode == 0, restart.stderr
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    assert not any(cmd[0] == "pull" for cmd in calls)

    calls_file.write_text("")
    rejected_bundle = subprocess.run(
        command, cwd=bundle, env={**env, "BUNDLE_EXIT": "24"}, capture_output=True, timeout=10
    )
    assert rejected_bundle.returncode == 24
    assert env_path.read_text() == installed
    assert not any("up" in json.loads(line) for line in calls_file.read_text().splitlines())

    calls_file.write_text("")
    rejected = subprocess.run(
        command, cwd=bundle, env={**env, "CONFIG_EXIT": "23"}, capture_output=True, timeout=10
    )
    assert rejected.returncode == 23
    assert not any("up" in json.loads(line) for line in calls_file.read_text().splitlines())


@pytest.mark.parametrize("preconfigured", [False, True])
def test_installer_keeps_existing_volumes_when_identity_is_missing(
    installer_bundle, tmp_path, preconfigured
):
    bundle, binaries = installer_bundle
    settings = bundle / ".env"
    if preconfigured:
        settings.write_text("DRAMAFORGE_PORT=8096\n")
    else:
        settings.unlink()
    calls = tmp_path / "docker-calls.jsonl"
    result = subprocess.run(
        ["sh", str(bundle / "install.sh")],
        cwd=bundle,
        capture_output=True,
        timeout=10,
        env={
            **os.environ,
            "DOCKER_CALLS": str(calls),
            "EXISTING_VOLUME": "1",
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
        },
    )
    assert result.returncode != 0
    assert (settings.read_text() if settings.exists() else None) == (
        "DRAMAFORGE_PORT=8096\n" if preconfigured else None
    )
    assert [json.loads(line)[0] for line in calls.read_text().splitlines()] == [
        "compose",
        "ps",
        "volume",
    ]


@pytest.mark.parametrize(
    ("failed_init", "missing_init", "pending_once", "health_exit"),
    [
        ("", "", False, 0),
        ("", "", True, 0),
        ("migrate", "", False, 0),
        ("database-bootstrap", "", False, 0),
        ("litellm-bootstrap", "", False, 0),
        ("", "litellm-bootstrap", False, 0),
        ("", "", False, 9),
    ],
)
def test_installer_separates_successful_init_from_daemon_health(
    installer_bundle: tuple[Path, Path],
    tmp_path: Path,
    failed_init: str,
    missing_init: str,
    pending_once: bool,
    health_exit: int,
) -> None:
    bundle, tools = installer_bundle
    if pending_once:
        (bundle / ".env").write_text(
            "DRAMAFORGE_PORT=8096\nSESSION_SECRET=retained-local-test-secret\n"
        )
    calls_file = tmp_path / "docker-calls.jsonl"
    result = subprocess.run(
        ["sh", str(bundle / "install.sh")],
        cwd=bundle,
        env={
            **os.environ,
            "PATH": str(tools) + os.pathsep + os.environ["PATH"],
            "DOCKER_CALLS": str(calls_file),
            "FAILED_INIT": failed_init,
            "MISSING_INIT": missing_init,
            "PENDING_ONCE": "1" if pending_once else "0",
            "HEALTH_EXIT": str(health_exit),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    assert not any("wait" in args for args in calls)
    inspected = [args[-1].removeprefix("init-") for args in calls if args[0] == "inspect"]
    health_waits = [args for args in calls if "up" in args and "--wait" in args]
    if failed_init or missing_init:
        assert result.returncode != 0
        assert health_waits == []
        if failed_init:
            assert failed_init in inspected
        if missing_init:
            assert missing_init not in inspected
            assert any("ps" in args and args[-1] == missing_init for args in calls)
    else:
        assert set(inspected) == {"migrate", "database-bootstrap", "litellm-bootstrap"}
        assert len(inspected) == (6 if pending_once else 3)
        assert (result.returncode == 0) == (health_exit == 0)
        assert len(health_waits) == 1
        assert "--no-deps" in health_waits[0]
        assert "--no-recreate" in health_waits[0]
        assert health_waits[0][-3:] == ["postgres", "api", "frontend"]
    assert "SESSION_SECRET=retained-local-test-secret" in (bundle / ".env").read_text()
