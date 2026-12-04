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


def test_compose_defines_seven_healthy_services_and_one_public_gateway() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert set(services) == {"postgres", "redis", "minio", "litellm", "api", "worker", "frontend"}
    assert all(service["restart"] == "unless-stopped" for service in services.values())
    assert all(service["healthcheck"] for service in services.values())
    assert {name for name, service in services.items() if service.get("ports")} == {"frontend"}
    assert services["frontend"]["ports"] == [
        "${DRAMAFORGE_BIND_ADDRESS:-127.0.0.1}:${DRAMAFORGE_PORT:-8080}:8080"
    ]
    for name in ("api", "worker", "frontend"):
        assert services[name]["cap_drop"] == ["ALL"]
        assert services[name]["security_opt"] == ["no-new-privileges:true"]
    assert services["frontend"]["read_only"] is True
    assert services["frontend"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert services["worker"]["depends_on"]["api"]["condition"] == "service_healthy"
    assert "app.prepare_database && exec uvicorn" in services["api"]["command"][-1]
    assert services["worker"]["command"] == ["python", "-m", "app.workers.supervisor"]
    for service in ("api", "worker"):
        assert "litellm" not in services[service]["depends_on"]
        env = services[service]["environment"]
        for key in (
            "AGNES_ENABLED", "AGNES_API_KEY", "AGNES_BASE_URL", "AGNES_IMAGE_MODEL",
            "AGNES_VIDEO_MODEL", "AGNES_IMAGE_REQUEST_TIMEOUT_SECONDS",
            "AGNES_MAX_CONCURRENT_SUBMISSIONS", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
            "PROVIDER_BASE_URL_ALLOW_PRIVATE", "PROVIDER_TRUSTED_HTTP_NETWORKS",
            "DATABASE_SSL", "DRAMAFORGE_SOURCE_COMMIT", "BYOK_KEYRING", "BYOK_PRIMARY_KEY_VERSION",
        ):
            assert key in env
    assert "ARQ_HEAVY_MAX_JOBS" in services["worker"]["environment"]


def test_release_compose_never_builds_on_the_user_machine() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    assert all("build" not in service for service in services.values())
    for name, service in services.items():
        assert "image" in service, f"release service has no pinned image input: {name}"
        assert ":latest" not in service["image"]


def test_director_queue_preserves_its_own_priority_and_cron_schedule() -> None:
    from app.workers.default import WorkerSettings as ProductionWorker
    from app.workers.director import WorkerSettings as DirectorWorker

    assert DirectorWorker.queue_name != ProductionWorker.queue_name
    assert not any("director" in function.__name__ for function in ProductionWorker.functions)
    assert ProductionWorker.on_startup is not DirectorWorker.on_startup
    assert not getattr(ProductionWorker, "cron_jobs", ())


def test_source_build_is_explicit_and_offline_mode_never_pulls() -> None:
    build_services = yaml.safe_load(BUILD_COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("api", "worker", "litellm", "frontend"):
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
    assert services["litellm"]["ports"] == ["127.0.0.1:4000:4000"]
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
    for service_name in ("api", "worker"):
        env = services[service_name]["environment"]
        assert env["BYOK_FERNET_KEY"].startswith("${BYOK_FERNET_KEY:?")
        assert env["WORKER_TOKEN"].startswith("${WORKER_TOKEN:?")
        assert "POSTGRES_APP_PASSWORD" in env["DATABASE_URL"]
        assert "POSTGRES_PASSWORD" not in env["DATABASE_URL"]
    for name in ("POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD", "LITELLM_DB_PASSWORD"):
        assert services["postgres"]["environment"][name].startswith("${" + name + ":?")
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
    assert "network_mode" not in proxy
    # Docker's root init lacks CAP_KILL after the entrypoint switches user.
    assert not proxy.get("init")
    assert proxy["cap_drop"] == ["ALL"]
    assert set(proxy["cap_add"]) == {"NET_ADMIN", "SETPCAP", "SETUID", "SETGID"}
    assert proxy["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert proxy["environment"]["DATABASE_URL"].endswith("@postgres:5432/litellm")
    assert proxy["environment"]["LITELLM_EGRESS_ALLOWED_ORIGINS"].endswith(":-[]}")
    assert proxy["environment"]["LITELLM_SALT_KEY"].startswith("${LITELLM_SALT_KEY:?")
    assert proxy["environment"]["STORE_MODEL_IN_DB"] == "True"
    assert "@sha256:" in (REPO_ROOT / "infra/litellm/Dockerfile").read_text()
    assert "HTTP_PROXY" not in proxy["environment"]
    for name in ("api", "worker"):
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
    director = runtime["worker"]["environment"]
    assert "LITELLM_MODEL_ADMIN_KEY" not in director
    for key in ("BYOK_FERNET_KEY", "BYOK_KEYRING", "BYOK_PRIMARY_KEY_VERSION"):
        assert director[key] == runtime["api"]["environment"][key]
    for name in ("api", "worker"):
        env = runtime[name]["environment"]
        assert env["LITELLM_GATEWAY_URL"] == "${LITELLM_GATEWAY_URL:-http://litellm:4000}"
        assert env["LITELLM_API_KEY"] == "${LITELLM_API_KEY:-}"
