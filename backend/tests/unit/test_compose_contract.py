"""Structural contract for docker-compose.yml without requiring Docker CLI."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.yml"
DEV_COMPOSE = REPO_ROOT / "docker-compose.dev.yml"
BUILD_COMPOSE = REPO_ROOT / "docker-compose.build.yml"
OFFLINE_COMPOSE = REPO_ROOT / "docker-compose.offline.yml"


def test_quality_builds_reuse_image_names_across_compose_projects() -> None:
    services = yaml.safe_load(
        (REPO_ROOT / "docker-compose.quality.yml").read_text(encoding="utf-8")
    )["services"]
    built_images = {
        name: service.get("image")
        for name, service in services.items()
        if "build" in service
    }
    assert built_images == {
        "backend-quality": "${QUALITY_BACKEND_IMAGE:-dramaforge-backend-quality:local}",
        "frontend-quality": "${QUALITY_FRONTEND_IMAGE:-dramaforge-frontend-quality:local}",
    }
    for service in services.values():
        if "backend-quality:local" in service.get("image", ""):
            assert service["image"] == built_images["backend-quality"]


def test_quality_minio_copy_is_immutable_without_changing_runtime_distribution() -> None:
    quality = yaml.safe_load(
        (REPO_ROOT / "docker-compose.quality.yml").read_text(encoding="utf-8")
    )
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    upstream = "quay.io/minio/minio:RELEASE.2024-12-18T13-15-44Z"
    gate = workflow["jobs"]["container-gates"]
    image = quality["services"]["minio-quality"]["image"]
    assert re.fullmatch(
        r"ghcr\.io/zwb2002-yjy/dramaforge-minio@sha256:[0-9a-f]{64}", image
    )
    # The quality copy has only the tested amd64 platform. The hosted gate runs
    # on x64; packaged runtime retains the upstream multi-platform reference.
    assert gate["runs-on"] == "ubuntu-latest"
    assert yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["minio"][
        "image"
    ] == upstream


def test_auth_gateway_gate_uses_deployed_config_and_remains_private() -> None:
    services = yaml.safe_load(
        (REPO_ROOT / "docker-compose.quality.yml").read_text(encoding="utf-8")
    )["services"]
    gateway = services["auth-gateway-quality"]
    assert gateway["image"] in (REPO_ROOT / "frontend/Dockerfile").read_text()
    assert gateway["volumes"] == ["./frontend/nginx.conf:/etc/nginx/conf.d/default.conf:ro"]
    assert not gateway.get("ports")
    command = services["auth-gateway-integration-quality"]["command"][-1]
    assert "--offline --no-sync" in command
    assert "tests/gateway" in command and "--fail-on-skip" in command
    # Stage ordering and CI/Release delegation are owned by test_run_quality_script.
    # This contract owns the deployed gateway config and private test topology.


def test_compose_defines_required_boot0_services() -> None:
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = data["services"]
    for name in (
        "postgres",
        "redis",
        "minio",
        "migrate",
        "api",
        "dispatcher",
        "worker-default",
        "worker-heavy",
        "worker-director",
        "frontend",
        "database-bootstrap",
        "maintenance",
    ):
        assert name in services, f"missing service: {name}"
    assert "healthcheck" in services["postgres"]
    assert "healthcheck" in services["redis"]
    assert "healthcheck" in services["minio"]
    for name in ("postgres", "redis", "minio", "litellm-db", "litellm"):
        assert services[name]["restart"] == "unless-stopped"
    for name in ("postgres", "redis", "minio", "litellm-db"):
        assert services[name]["healthcheck"]["start_period"]
    provider_env = {
        "AGNES_ENABLED",
        "AGNES_API_KEY",
        "AGNES_BASE_URL",
        "AGNES_IMAGE_MODEL",
        "AGNES_VIDEO_MODEL",
        "AGNES_IMAGE_REQUEST_TIMEOUT_SECONDS",
        "AGNES_MAX_CONCURRENT_SUBMISSIONS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "LITELLM_GATEWAY_URL",
        "LITELLM_API_KEY",
        "LITELLM_LOGICAL_MODELS",
    }
    for name in ("api", "worker-default", "worker-heavy"):
        env = services[name]["environment"]
        assert provider_env <= set(env), f"missing runtime provider config in {name}"
        assert "DRAMAFORGE_SOURCE_COMMIT" in env
        assert "DATABASE_SSL" in env
    assert "ARQ_HEAVY_MAX_JOBS" in services["worker-heavy"]["environment"]
    assert services["dispatcher"]["command"] == ["python", "-m", "app.workers.dispatcher"]
    for kind in ("default", "heavy"):
        # Keep startup validation before the queue and hand PID 1 to Arq for stop signals.
        assert services[f"worker-{kind}"]["command"] == [
            "sh",
            "-c",
            f"python -m app.workers.main {kind} && exec arq app.workers.{kind}.WorkerSettings",
        ]
    externally_published = {
        name: service.get("ports", []) for name, service in services.items()
    }
    assert externally_published["frontend"] == [
        "${DRAMAFORGE_BIND_ADDRESS:-127.0.0.1}:${DRAMAFORGE_PORT:-8080}:8080"
    ]
    assert all(
        not ports for name, ports in externally_published.items() if name != "frontend"
    )
    assert services["frontend"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert data["name"] == "dramaforge-dev"
    assert services["frontend"]["image"] == "${DRAMAFORGE_FRONTEND_IMAGE:-dramaforge-frontend:dev}"
    assert services["frontend"]["read_only"] is True
    assert services["frontend"]["cap_drop"] == ["ALL"]
    for name in ("api", "dispatcher", "worker-default", "worker-heavy", "worker-director"):
        env = services[name]["environment"]
        assert env["PROVIDER_BASE_URL_ALLOW_PRIVATE"] == "${PROVIDER_BASE_URL_ALLOW_PRIVATE:-false}"
        assert env["PROVIDER_TRUSTED_HTTP_NETWORKS"] == "${PROVIDER_TRUSTED_HTTP_NETWORKS:-}"
        condition = services[name]["depends_on"]["database-bootstrap"]["condition"]
        assert condition == "service_completed_successfully"
        assert services[name]["depends_on"]["postgres"]["condition"] == "service_healthy"
        assert services[name]["restart"] == "unless-stopped"
        assert services[name]["security_opt"] == ["no-new-privileges:true"]
        assert services[name]["cap_drop"] == ["ALL"]
        assert "healthcheck" in services[name]
        assert services[name]["image"] == "${DRAMAFORGE_BACKEND_IMAGE:-dramaforge-backend:dev}"
    # Every service that imports app.config in production must receive the
    # generated secrets that settings validation checks. worker-director builds
    # full Settings at import (RedisSettings.from_dsn(get_settings())), so a
    # missing WORKER_TOKEN makes it restart-loop on a fresh install.
    for name in ("api", "worker-default", "worker-heavy", "worker-director"):
        env = services[name]["environment"]
        assert "WORKER_TOKEN" in env, f"{name} cannot validate production settings"
        assert "SESSION_SECRET" in env, f"{name} cannot validate production settings"
    maintenance = services["maintenance"]
    assert maintenance["profiles"] == ["maintenance"]
    assert maintenance["entrypoint"] == [
        "python",
        "/workspace/scripts/p0_backup_restore.py",
    ]
    assert maintenance["environment"]["DATABASE_URL"].startswith(
        "postgresql+asyncpg://${POSTGRES_USER"
    )
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "postgresql-client" in dockerfile
    # Maintenance mounts the repository read-only and must prove the actual
    # mounted source identity instead of trusting an environment override.
    assert "git" in dockerfile
    # GPU/ComfyUI must not be in the default compose file.
    assert "comfyui" not in services


def test_release_compose_never_builds_on_the_user_machine() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert all("build" not in service for service in services.values())
    for name, service in services.items():
        assert "image" in service, f"release service has no pinned image input: {name}"
        assert ":latest" not in service["image"]


def test_director_worker_has_independent_queue_and_no_api_dependency() -> None:
    from app.workers.default import WorkerSettings as ProductionWorker
    from app.workers.director import WorkerSettings as DirectorWorker

    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    director = services["worker-director"]
    assert director["command"] == ["arq", "app.workers.director.WorkerSettings"]
    assert "DIRECTOR_QUEUE_NAME" in director["environment"]
    assert "DIRECTOR_RUNTIME_ENGINE" in director["environment"]
    checkpoint_dsn = director["environment"]["DIRECTOR_CHECKPOINT_DATABASE_URL"]
    assert "DIRECTOR_CHECKPOINT_USER" in checkpoint_dsn
    assert "DIRECTOR_CHECKPOINT_PASSWORD" in checkpoint_dsn
    assert "POSTGRES_APP_PASSWORD" not in checkpoint_dsn
    assert "worker-director" not in services["api"]["depends_on"]
    assert "worker-director" not in services["worker-default"]["depends_on"]
    api_checkpoint_dsn = services["api"]["environment"][
        "DIRECTOR_CHECKPOINT_DATABASE_URL"
    ]
    assert "DIRECTOR_CHECKPOINT_USER" in api_checkpoint_dsn
    assert "DIRECTOR_CHECKPOINT_PASSWORD" in api_checkpoint_dsn
    assert "POSTGRES_APP_PASSWORD" not in api_checkpoint_dsn
    assert "WORKER_KIND" not in services["worker-default"]["environment"]
    assert "WORKER_KIND" not in services["worker-heavy"]["environment"]
    assert DirectorWorker.queue_name != ProductionWorker.queue_name
    assert not any("director" in function.__name__ for function in ProductionWorker.functions)
    assert ProductionWorker.on_startup is not DirectorWorker.on_startup
    assert not getattr(ProductionWorker, "cron_jobs", ())
    assert "build" in yaml.safe_load(BUILD_COMPOSE.read_text(encoding="utf-8"))[
        "services"
    ]["worker-director"]


def test_source_build_is_explicit_and_offline_mode_never_pulls() -> None:
    build_services = yaml.safe_load(BUILD_COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in (
        "migrate",
        "api",
        "dispatcher",
        "worker-default",
        "worker-heavy",
        "maintenance",
        "frontend",
    ):
        assert "build" in build_services[name]

    release_services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    offline_services = yaml.safe_load(OFFLINE_COMPOSE.read_text(encoding="utf-8"))["services"]
    assert set(offline_services) == set(release_services)
    assert all(service["pull_policy"] == "never" for service in offline_services.values())


def test_installers_use_images_without_host_package_installers() -> None:
    scripts = [
        (REPO_ROOT / "install.ps1").read_text(encoding="utf-8").lower(),
        (REPO_ROOT / "install.sh").read_text(encoding="utf-8").lower(),
    ]
    for script in scripts:
        assert "--no-build" in script
        assert "app.install_env" in script
        for forbidden in ("apt-get", "pip install", "npm install", "npm ci"):
            assert forbidden not in script
    assert "docker load --input" in scripts[0]
    assert "docker load --input" in scripts[1]


def test_development_override_exposes_infrastructure_debug_ports_only() -> None:
    services = yaml.safe_load(DEV_COMPOSE.read_text(encoding="utf-8"))["services"]
    assert "api" not in services or not services["api"].get("ports")
    # Debug ports bind loopback only: the opt-in override must not publish an
    # unauthenticated PostgreSQL/Redis/MinIO/LiteLLM to the LAN.
    assert services["postgres"]["ports"] == ["127.0.0.1:5432:5432"]
    assert services["redis"]["ports"] == ["127.0.0.1:6379:6379"]
    assert services["minio"]["ports"] == ["127.0.0.1:9000:9000", "127.0.0.1:9001:9001"]
    assert services["litellm-network"]["ports"] == ["127.0.0.1:4000:4000"]
    assert "frontend" not in services


def test_backend_image_declares_formal_media_runtime_without_biometrics() -> None:
    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    pyproject = (REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    lockfile = (REPO_ROOT / "backend" / "uv.lock").read_text(encoding="utf-8")
    for required in ("espeak-ng", "ffmpeg"):
        assert required in (dockerfile + pyproject)
    assert "postgresql-client" in dockerfile
    forbidden = (
        "insightface",
        "onnx",
        "onnxruntime",
        "scikit-image",
        "scikit-learn",
        "albumentations",
        "matplotlib",
        "prettytable",
        "easydict",
    )
    dependency_contract = (dockerfile + pyproject + lockfile).lower()
    assert all(name not in dependency_contract for name in forbidden)
    assert "opencv-python-headless" in pyproject
    assert "USER 10001:10001" in dockerfile


def test_frontend_image_is_static_unprivileged_gateway() -> None:
    dockerfile = (REPO_ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")
    nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "npm run build" in dockerfile
    assert "nginx-unprivileged" in dockerfile
    assert "EXPOSE 8080" in dockerfile
    assert "resolver 127.0.0.11" in nginx
    assert "set $api_upstream http://api:8000" in nginx
    assert "proxy_pass $api_upstream" in nginx
    assert "location = /openapi.json" in nginx
    assert "proxy_pass $api_upstream/openapi.json" in nginx
    assert "location = /docs" in nginx
    assert "proxy_pass $api_upstream/docs" in nginx
    assert "location = /docs/oauth2-redirect" in nginx
    assert "try_files $uri $uri/ /index.html" in nginx


def test_compose_requires_unique_runtime_secrets_and_disables_public_registration() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert services["litellm"]["environment"]["LITELLM_MASTER_KEY"].startswith(
        "${LITELLM_MASTER_KEY:?"
    )
    api_env = services["api"]["environment"]
    for name in ("SESSION_SECRET", "WORKER_TOKEN", "BYOK_FERNET_KEY"):
        assert api_env[name].startswith(f"${{{name}:?")
    assert api_env["PUBLIC_REGISTRATION_ENABLED"] == "${PUBLIC_REGISTRATION_ENABLED:-false}"
    assert api_env["SESSION_COOKIE_SECURE"] == "${SESSION_COOKIE_SECURE:-false}"
    for service_name in ("migrate", "api", "dispatcher", "worker-default", "worker-heavy"):
        service_env = services[service_name]["environment"]
        assert service_env["BYOK_FERNET_KEY"].startswith("${BYOK_FERNET_KEY:?")
        assert service_env["WORKER_TOKEN"].startswith("${WORKER_TOKEN:?")
        assert service_env["APP_ENV"] == "${APP_ENV:-development}"
    assert services["postgres"]["environment"]["POSTGRES_PASSWORD"].startswith(
        "${POSTGRES_PASSWORD:?"
    )
    bootstrap = services["database-bootstrap"]
    assert bootstrap["depends_on"]["migrate"]["condition"] == (
        "service_completed_successfully"
    )
    assert bootstrap["environment"]["POSTGRES_APP_PASSWORD"].startswith(
        "${POSTGRES_APP_PASSWORD:?"
    )
    assert "DIRECTOR_CHECKPOINT_PASSWORD" in bootstrap["environment"]
    for name in ("api", "dispatcher", "worker-default", "worker-heavy"):
        dsn = services[name]["environment"]["DATABASE_URL"]
        assert "POSTGRES_APP_USER" in dsn
        assert "POSTGRES_APP_PASSWORD" in dsn
        assert "POSTGRES_PASSWORD" not in dsn
    assert services["minio"]["environment"]["MINIO_ROOT_PASSWORD"].startswith(
        "${MINIO_ROOT_PASSWORD:?"
    )
    compose_text = COMPOSE.read_text(encoding="utf-8")
    for forbidden in (
        "dev-only-change-me-to-a-long-random-string",
        "dev-only-fernet-key-replace-in-prod==",
        "sk-dev-change-me",
    ):
        assert forbidden not in compose_text


def test_frontend_html_cannot_cache_old_chunk_entrypoints() -> None:
    nginx = (REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert 'map $uri $frontend_cache_control' in nginx
    assert '/index.html "no-store";' in nginx
    assert 'add_header Cache-Control $frontend_cache_control;' in nginx
    assert 'location ^~ /assets/' in nginx
    assert 'try_files $uri =404;' in nginx
    assert 'add_header X-Content-Type-Options "nosniff" always;' in nginx


def test_retired_text_settings_are_not_deployment_inputs() -> None:
    for filename in ("docker-compose.yml", "docker-compose.quality.yml", ".env.example"):
        assert "TEXT_LLM_" not in (REPO_ROOT / filename).read_text(encoding="utf-8")


def test_proxy_owns_a_restricted_network_namespace_and_persistent_salt() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    proxy = services["litellm"]
    guard = services["litellm-network"]
    assert proxy["network_mode"] == "service:litellm-network"
    assert proxy["cap_drop"] == ["ALL"]
    assert guard["cap_add"] == ["NET_ADMIN"]
    assert guard["read_only"] is True
    assert guard["environment"]["LITELLM_PINNED_HOSTS_FILE"] == "/run/litellm-pins/hosts"
    assert "litellm_pinned_hosts:/run/litellm-pins" in guard["volumes"]
    assert {
        "type": "volume",
        "source": "litellm_pinned_hosts",
        "target": "/etc/hosts",
        "read_only": True,
        "volume": {"subpath": "hosts"},
    } in proxy["volumes"]
    assert proxy["depends_on"]["litellm-network"]["condition"] == "service_healthy"
    assert proxy["environment"]["LITELLM_SALT_KEY"].startswith("${LITELLM_SALT_KEY:?")
    assert proxy["environment"]["STORE_MODEL_IN_DB"] == "True"
    assert "@sha256:" in proxy["image"]
    assert "HTTP_PROXY" not in proxy["environment"]
    for name in ("api", "worker-default", "worker-heavy", "worker-director"):
        assert "LITELLM_MASTER_KEY" not in services[name]["environment"]
        assert "LITELLM_SALT_KEY" not in services[name]["environment"]


def test_text_dispatchers_get_the_internal_data_plane_and_quality_tests_stay_offline() -> None:
    runtime = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    quality = yaml.safe_load(
        (REPO_ROOT / "docker-compose.quality.yml").read_text(encoding="utf-8")
    )["services"]
    offline = quality["backend-quality"]["environment"]
    assert offline["AGNES_ENABLED"] == "false"
    assert offline["LITELLM_GATEWAY_URL"] == "" and offline["LITELLM_API_KEY"] == ""
    director = runtime["worker-director"]["environment"]
    assert director["AGNES_ENABLED"] == "false" and "LITELLM_MODEL_ADMIN_KEY" not in director
    for key in ("BYOK_FERNET_KEY", "BYOK_KEYRING", "BYOK_PRIMARY_KEY_VERSION"):
        assert director[key] == runtime["api"]["environment"][key]
    for name in ("api", "worker-default", "worker-heavy", "worker-director"):
        env = runtime[name]["environment"]
        assert env["LITELLM_GATEWAY_URL"] == "${LITELLM_GATEWAY_URL:-http://litellm:4000}"
        assert env["LITELLM_API_KEY"] == "${LITELLM_API_KEY:-}"
