"""Packaged upgrade phase ordering and refusal behavior. All resources are synthetic."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def upgrade(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "scripts"))
    import upgrade_release

    return upgrade_release


def test_env_changes_only_the_explicit_settings(upgrade):
    original = "SESSION_SECRET=private\n# annotation\nCUSTOM=x=y\nDRAMAFORGE_VERSION=old\n"
    assert upgrade.replace_env(original, {"DRAMAFORGE_VERSION": "new", "MODE": "recovery"}) == (
        "SESSION_SECRET=private\n# annotation\nCUSTOM=x=y\nDRAMAFORGE_VERSION=new\nMODE=recovery\n"
    )
    with pytest.raises(ValueError, match="duplicate"):
        upgrade.env_values("MODE=normal\nexport MODE=maintenance")


def test_bundle_refuses_changed_script_before_loading_images(upgrade, tmp_path):
    names = [
        "release.env",
        "release-manifest.json",
        "docker-compose.yml",
        "docker-compose.offline.yml",
        "images.tar.gz",
        "infra/postgres/init.sql",
        "infra/litellm/config.yaml",
        "infra/litellm/proxy_policy.py",
        "infra/litellm/context_budget.py",
        "infra/litellm/transport_policy.py",
        "scripts/release_contract.py",
        "scripts/upgrade_release.py",
        "scripts/maintenance_cold_backup.py",
        "scripts/p0_backup_restore.py",
        "scripts/evidence_context.py",
    ]
    (tmp_path / "scripts").mkdir()
    checksum = hashlib.sha256(b"frozen").hexdigest()
    for name in names:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"frozen")
    (tmp_path / "BUNDLE_SHA256SUMS").write_text("".join(f"{checksum}  ./{n}\n" for n in names))
    (tmp_path / "scripts/upgrade_release.py").write_text("changed")
    with pytest.raises(ValueError, match="checksum failed"):
        upgrade.candidate(tmp_path, True)


def test_signal_is_selected_for_the_existing_container(upgrade, monkeypatch):
    sent = []
    monkeypatch.setattr(upgrade.cold, "_docker", lambda *args: sent.append(args))
    assert upgrade.cold._stop_writer({"service": "worker", "id": "old-live-id"}) == {0, 143}
    assert sent == [("stop", "--timeout", "75", "old-live-id")]
    assert 137 not in upgrade.cold._stop_writer({"service": "api", "id": "other-id"})


def test_existing_restore_aliases_are_projected_without_process_settings(
    upgrade, tmp_path, monkeypatch
):
    state = tmp_path / "state"
    state.mkdir()
    (state / "backup.json").write_text("{}")
    target = tmp_path / "target.json"
    target.write_text(
        json.dumps(
            {
                "runtime_credential_ref": "RESTORED_RUNTIME",
                "databases": [{"credential_ref": "DB_primary"}, {"credential_ref": "DB_primary"}],
                "buckets": [{"credential_ref": "TARGET_STORE"}],
            }
        )
    )
    env = tmp_path / "credentials"
    env.write_text(
        "DB_primary=db=value\nTARGET_STORE=object value  \nRESTORED_RUNTIME=runtime\nPATH=ignore\n"
    )
    previous = target.read_bytes(), env.read_bytes()
    key = tmp_path / "key"
    key.touch()
    cfg = {
        "project": "source",
        "restore_network": "target",
        "restore_env_file": str(env),
        "restore_target_config": str(target),
        "repository": str(tmp_path),
        "password_file": str(key),
    }

    def docker(*args):
        if args[0] == "network":
            return json.dumps({"Internal": True, "Driver": "bridge", "Id": "net", "Labels": {}})
        staged = Path(args[args.index("--env-file") + 1])
        values = staged.read_text()
        assert "PATH=" not in values and "DB_primary=" not in values
        assert "db=value\n" in values and "object value  \n" in values
        rewritten = json.loads((staged.parent / "target.json").read_text())
        assert (
            rewritten["databases"][0]["credential_ref"]
            == rewritten["databases"][1]["credential_ref"]
        )
        assert rewritten["runtime_credential_ref"].startswith("RESTORE_CREDENTIAL_")
        raise RuntimeError("synthetic verifier refused")

    monkeypatch.setattr(upgrade, "docker", docker)
    with pytest.raises(RuntimeError, match="verifier refused"):
        upgrade.restore(
            {"snapshot_id": "a" * 64}, state, cfg, "image", tmp_path, "isolated-verifier"
        )
    assert not list(state.glob(".env.verifier-*"))
    assert (target.read_bytes(), env.read_bytes()) == previous


@pytest.mark.parametrize(
    "failure",
    [
        "source-image",
        "candidate-image",
        "same-role-image",
        "backup",
        "migrate",
        "bundle-changed",
        "opening",
        "success",
    ],
)
def test_upgrade_applies_only_after_tested_snapshot(upgrade, monkeypatch, tmp_path, failure):
    for key in ("BYOK_FERNET_KEY", "SESSION_SECRET"):
        monkeypatch.setenv(key, "synthetic-shell-value")
    bundle = tmp_path / "release"
    bundle.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    src, dst = "a" * 40, "b" * 40
    source_image, source_gateway, image, gateway = ["sha256:" + value * 64 for value in "cdef"]
    old = dict(zip(upgrade.IDENTITY, ("old", src, "image-old", "ui-old", "proxy-old"), strict=True))
    target = dict(
        zip(upgrade.IDENTITY, ("new", dst, "image-new", "ui-new", "proxy-new"), strict=True)
    )
    (bundle / ".env").write_text(upgrade.replace_env("BYOK_FERNET_KEY=original\n", old))
    state = tmp_path / "state"
    state.mkdir()
    files = {}
    for name in ("restore_target_config", "restore_env_file", "password_file"):
        file = tmp_path / name
        file.touch()
        files[name] = str(file)
    compose_file = bundle / "docker-compose.yml"
    compose_file.touch()
    cfg = tmp_path / "owner.json"
    cfg.write_text(
        json.dumps(
            dict(
                project="qa",
                installed_compose_files=[str(compose_file)],
                state_dir=str(state),
                restore_network="isolated",
                repository=str(media),
                staging_parent=str(media),
                **files,
            )
        )
    )
    events = []
    monkeypatch.setattr(
        upgrade,
        "candidate",
        lambda *a: ({"source_commit": dst, "migration_head": "newhead", "version": "new"}, target),
    )
    images = {
        "image-old": source_image,
        "ui-old": source_gateway,
        "proxy-old": "sha256:" + "1" * 64,
        "proxy-new": "sha256:" + "2" * 64,
        "image-new": image,
        "ui-new": gateway,
    }
    if failure == "same-role-image":
        images["ui-new"] = image
    monkeypatch.setattr(
        upgrade, "image_identity", lambda reference, *a: images.get(reference, reference)
    )
    monkeypatch.setattr(upgrade, "require_running_image", lambda *a: None)
    monkeypatch.setattr(upgrade, "app_read_probe", lambda *a: {"checkpoint": True})
    monkeypatch.setattr(
        upgrade, "recovery_facts", lambda *a: {"pending": "same", "control_epochs": "same"}
    )
    monkeypatch.setattr(upgrade, "local_engine", lambda: None)
    monkeypatch.setattr(upgrade, "docker", lambda *a: "synthetic-guard")
    monkeypatch.setattr(upgrade, "storage_ids", lambda p: {"postgres": "stable-volume"})
    monkeypatch.setattr(upgrade, "check_deployment", lambda *a: None)
    monkeypatch.setattr(upgrade, "stop_for_switch", lambda p: events.append("stop"))

    def facts(project, sha, identity, mode, head=None):
        assert identity == (source_image if sha == src else image)
        events.append((sha, mode))
        if failure == "opening" and sha == dst and mode == "normal":
            raise RuntimeError("synthetic opening failed")
        return {"api": {"migration_head": head or "oldhead"}}

    def compose(project, paths, env_file, *args):
        current = upgrade.env_values(env_file.read_text())
        if args[:2] == ("config", "--hash"):
            return ""
        if args[:3] == ("config", "--format", "json"):
            services = {
                service: {"image": current[upgrade.IDENTITY[2]]}
                for service in upgrade.BACKEND_SERVICES
            }
            services["frontend"] = {"image": current[upgrade.IDENTITY[3]]}
            services["litellm"] = {"image": current[upgrade.IDENTITY[4]]}
            if failure == "source-image" and current[upgrade.IDENTITY[1]] == src:
                del services["worker"]
            if failure == "candidate-image" and current[upgrade.IDENTITY[1]] == dst:
                services["api"]["image"] = source_image
            return json.dumps({"services": {**services, "redis": {}}})
        if args[0] == "up":
            pinned = json.loads(paths[-1].read_text())["services"]
            requested = upgrade.app_services(*(current[key] for key in upgrade.IDENTITY[2:]))
            assert set(pinned) == requested.keys()
            assert pinned == {
                role: {"image": chosen, "pull_policy": "never"}
                for role, chosen in requested.items()
            }
            assert (
                "postgres" not in pinned
                and pinned["litellm"]["image"] == current[upgrade.IDENTITY[4]]
            )
        if args[-3:] == ("api", "-m", "app.prepare_database"):
            assert "verified" in events
            pinned = json.loads(paths[-1].read_text())["services"]["api"]
            assert pinned == {"image": image, "pull_policy": "never"}
            installed = upgrade.env_values((bundle / ".env").read_text())
            assert installed["DRAMAFORGE_SOURCE_COMMIT"] == src
            assert installed["RUNTIME_ADMISSION_MODE"] == "maintenance"
            events.append("migrating")
            if failure == "migrate":
                raise RuntimeError("synthetic migration failed")
        return ""

    def capture(args, *, verify_and_hold, expected_app_image):
        assert events[-1] == (src, "maintenance")
        assert expected_app_image == source_image
        if failure == "backup":
            raise RuntimeError("synthetic backup failed")
        receipt = {"deployment": {"app_image": source_image, "app_schema_version": "oldhead"}}
        args.report.write_text(json.dumps(receipt))
        verify_and_hold(receipt, "isolated-verifier")

    def verify(receipt, destination, *args):
        assert args[1] == image
        (destination / "restore.json").write_text("{}")
        events.append("verified")

    monkeypatch.setattr(upgrade, "daemon_facts", facts)
    monkeypatch.setattr(upgrade, "compose", compose)
    monkeypatch.setattr(upgrade.cold, "backup", capture)
    monkeypatch.setattr(upgrade, "restore", verify)
    if failure in ("source-image", "candidate-image", "same-role-image"):
        error = (
            "distinct images"
            if failure == "same-role-image"
            else "Compose application image missing or mismatched"
        )
        with pytest.raises(upgrade.UpgradeError, match=error):
            upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=False)
        assert "stop" not in events
        assert not (state / "upgrade.json").exists()
    elif failure in ("bundle-changed", "opening", "success"):
        upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=False)
        assert events[-1] == (dst, "recovery_only")
        journal = json.loads((state / "upgrade.json").read_text())
        assert journal["restore_hash"] == hashlib.sha256(b"{}").hexdigest()
        if failure == "bundle-changed":
            target[upgrade.IDENTITY[2]] = "other-image-new"
            count = events.count("stop")
            with pytest.raises(upgrade.UpgradeError, match="no verified recovery-only upgrade"):
                upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=True)
            assert events.count("stop") == count
        elif failure == "opening":
            with pytest.raises(RuntimeError, match="opening failed"):
                upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=True)
            assert events[-1] == (dst, "recovery_only")
        else:
            upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=True)
            assert events[-1] == (dst, "normal")
        installed = upgrade.env_values((bundle / ".env").read_text())
        assert installed[upgrade.IDENTITY[2]] == image and installed[upgrade.IDENTITY[3]] == gateway
    else:
        with pytest.raises(RuntimeError):
            upgrade.run_upgrade(bundle, cfg, offline=False, open_normal=False)
        journal = json.loads((state / "upgrade.json").read_text())
        if failure == "backup":
            assert journal["phase"] == "source_restored" and "migrating" not in events
            assert events[-1] == (src, "normal")
        else:
            assert journal["phase"] == "migration_interrupted" and events[-1] == "stop"
            installed = upgrade.env_values((bundle / ".env").read_text())
            assert installed["DRAMAFORGE_SOURCE_COMMIT"] == src
            assert installed["RUNTIME_ADMISSION_MODE"] == "maintenance"
    assert not list(state.glob(".env.candidate-*"))
    assert not list(state.glob("compose-images-*"))
    assert not (bundle / ".dramaforge-upgrade.lock").exists()


def test_retired_migration_chain_requires_separate_install(upgrade):
    with pytest.raises(upgrade.UpgradeError, match="separate empty instance"):
        upgrade.require_supported_migration("20261203_0145", "0004_director_personal_skill")
    upgrade.require_supported_migration(
        "0003_director_interjections", "0004_director_personal_skill",
    )
