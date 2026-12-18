"""CI/Release selection contracts; shell behavior is tested by the native lifecycle suite."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
# Execution order, failures and resource ownership are exercised by the native shell suite.

_QUALITY_RUN_ID = "INSTITUTION_QUALITY_RUN_ID"
_QUALITY_PROJECT_EXPRESSION = "${COMPOSE_PROJECT_NAME:-}"
_QUALITY_RUN_ID_SERVICES = frozenset({
    "institution-api-quality", "institution-worker-quality",
    "institution-gateway-bootstrap-quality", "institution-upstream-quality",
})


def _assert_institution_environment(service: str, environment: dict[str, object]) -> None:
    # This is the project identity supplied by the runner's explicit Compose
    # -p, not a credential or transport setting. Only the synthetic peer and
    # the three consumers that authenticate it need to see it.
    assert isinstance(environment, dict), service
    if service in _QUALITY_RUN_ID_SERVICES:
        assert environment.get(_QUALITY_RUN_ID) == _QUALITY_PROJECT_EXPRESSION, service
    else:
        assert _QUALITY_RUN_ID not in environment, service
    for key, value in environment.items():
        if key == _QUALITY_RUN_ID:
            continue
        assert value is not None and "${" not in key and "${" not in str(value), (service, key)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        assert not environment.get(key), (service, key)


@pytest.mark.parametrize(("service", "overrides"), [
    ("institution-browser-quality", {_QUALITY_RUN_ID: _QUALITY_PROJECT_EXPRESSION}),
    ("institution-bootstrap-quality", {_QUALITY_RUN_ID: _QUALITY_PROJECT_EXPRESSION}),
    ("institution-gateway-bootstrap-quality", {_QUALITY_RUN_ID: "${CALLER_RUN_ID:-}"}),
    ("institution-worker-quality", {_QUALITY_RUN_ID: "${COMPOSE_PROJECT_NAME:-other}"}),
    ("institution-upstream-quality", {_QUALITY_RUN_ID: ""}),
    ("institution-api-quality", {"LITELLM_API_KEY": _QUALITY_PROJECT_EXPRESSION}),
    ("institution-api-quality", {"LITELLM_GATEWAY_URL": "${LITELLM_GATEWAY_URL}"}),
    ("institution-worker-quality", {"HTTPS_PROXY": "${HTTPS_PROXY}"}),
    ("institution-api-quality", {"LITELLM_API_KEY": None}),
])
def test_quality_run_identity_does_not_allow_other_environment_inheritance(
    service: str, overrides: dict[str, object],
) -> None:
    environment: dict[str, object] = (
        {_QUALITY_RUN_ID: _QUALITY_PROJECT_EXPRESSION}
        if service in _QUALITY_RUN_ID_SERVICES else {}
    )
    environment.update(overrides)
    with pytest.raises(AssertionError):
        _assert_institution_environment(service, environment)


def _assert_run_id_consumers(services: dict[str, dict[str, object]]) -> None:
    consumers = set()
    for name, service in services.items():
        environment = service.get("environment", {})
        if isinstance(environment, dict):
            keys = set(environment)
        elif isinstance(environment, list):
            keys = {item.partition("=")[0] for item in environment if isinstance(item, str)}
        else:
            continue
        if _QUALITY_RUN_ID in keys:
            consumers.add(name)
    assert consumers == _QUALITY_RUN_ID_SERVICES


@pytest.mark.parametrize("unexpected", [
    {_QUALITY_RUN_ID: _QUALITY_PROJECT_EXPRESSION},
    [_QUALITY_RUN_ID],
    [f"{_QUALITY_RUN_ID}={_QUALITY_PROJECT_EXPRESSION}"],
])
def test_only_named_isolated_roles_can_consume_the_quality_run_identity(unexpected: object) -> None:
    services = {
        name: {"environment": {_QUALITY_RUN_ID: _QUALITY_PROJECT_EXPRESSION}}
        for name in _QUALITY_RUN_ID_SERVICES
    }
    services["backend-quality"] = {"environment": unexpected}
    with pytest.raises(AssertionError):
        _assert_run_id_consumers(services)


def test_ci_and_release_invoke_unfiltered_full_gate() -> None:
    import yaml

    for filename, job in (("ci.yml", "container-gates"), ("release.yml", "verify-release-source")):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
        )
        job_config = workflow["jobs"][job]
        project = job_config["env"]["COMPOSE_PROJECT_NAME"]
        assert project.startswith("df-quality-")
        assert "github.run_id" in project and "github.run_attempt" in project
        steps = job_config["steps"]
        assert any(
            step.get("shell") == "pwsh"
            and step.get("run") == "./backend/tests/unit/test_quality_output_lifecycle.ps1"
            for step in steps
        )
        gates = [step for step in steps if "run_quality_in_docker.ps1" in step.get("run", "")]
        assert len(gates) == 1
        assert gates[0]["id"] == "quality"
        assert gates[0]["shell"] == "pwsh"
        expected = "./scripts/run_quality_in_docker.ps1 -Stage Full"
        if filename == "release.yml":
            expected += " -KeepArtifacts"
        assert gates[0]["run"] == expected
        assert "continue-on-error" not in gates[0]
        # CI cancellation can bypass script finally; retain a runner cleanup fallback.
        cleanup = next(
            step for step in steps
            if step.get("if") == "always() && steps.quality.outputs.cleanup_owned == 'true'"
        )
        assert cleanup["env"] == {
            "INSTITUTION_PROJECT_1": "${{ steps.quality.outputs.institution_project_1 }}",
            "INSTITUTION_PROJECT_2": "${{ steps.quality.outputs.institution_project_2 }}",
        }
        assert (
            '"$COMPOSE_PROJECT_NAME"-institution-1|"$COMPOSE_PROJECT_NAME"-institution-2)'
            in cleanup["run"]
        )
        script = cleanup["run"]
        down = "down --volumes --remove-orphans"
        assert f'docker compose -p "$project" -f docker-compose.quality.yml {down}' in script
        assert f"docker compose -f docker-compose.quality.yml {down}" in script
        evidence = next(
            step for step in steps if step.get("name") == "Preserve failed browser evidence"
        )
        assert "steps.quality.outputs.browser_environment_retry == 'true'" in evidence["if"]


def test_institution_business_processes_use_only_the_isolated_proxy() -> None:
    """Real-API fixtures may reach only the isolated proxy and same-run synthetic peer."""
    import yaml

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.quality.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    _assert_run_id_consumers(services)
    assert compose["networks"]["institution-quality"]["internal"] is True
    institution = {
        name: value for name, value in services.items() if name.startswith("institution-")
    }
    assert set(institution) >= {
        *_QUALITY_RUN_ID_SERVICES, "institution-browser-quality",
    }
    proxy_name = "institution-litellm-quality"
    gateway_seed = "institution-gateway-bootstrap-quality"
    data_services = {"postgres-quality", "redis-quality", "minio-quality"}
    dependencies = set(institution) | data_services
    policy_mount = "./infra/litellm:/etc/dramaforge-litellm:ro"
    allowed_mounts = {
        proxy_name: [policy_mount],
        "institution-browser-quality": [
            "${QUALITY_CONTRACT_DIR:-./tmp/quality-contract}/playwright-results:"
            "/workspace/frontend/test-results",
        ],
    }
    for name, service in institution.items():
        assert service["networks"] == ["institution-quality"], name
        for forbidden in (
            "ports", "network_mode", "extra_hosts", "env_file", "privileged", "dns",
            "external_links",
        ):
            assert not service.get(forbidden), (name, forbidden)
        assert service.get("volumes", []) == allowed_mounts.get(name, []), name
        assert set(service.get("depends_on", {})) <= dependencies, name
        _assert_institution_environment(name, service.get("environment", {}))
    for name in data_services:
        assert set(services[name]["networks"]) == {"default", "institution-quality"}
        assert not services[name].get("ports"), name

    proxy = institution[proxy_name]
    assert proxy["image"] == services["litellm-policy-quality"]["image"]
    assert "@sha256:" in (REPO_ROOT / "infra/litellm/Dockerfile").read_text()
    assert proxy["environment"]["LITELLM_EGRESS_ALLOWED_ORIGINS"] == (
        '["http://institution-upstream-quality:9000"]'
    )
    assert "/etc/dramaforge-litellm/policy-quality-config.yaml" in proxy["command"]
    assert proxy["environment"]["DATABASE_URL"].endswith(
        "@postgres-quality:5432/litellm_institution"
    )
    assert proxy["depends_on"] == {
        "institution-bootstrap-quality": {"condition": "service_completed_successfully"},
        "institution-upstream-quality": {"condition": "service_healthy"},
    }
    seed = institution[gateway_seed]
    assert seed["depends_on"] == {proxy_name: {"condition": "service_healthy"}}
    quality_python = "/workspace/backend/.venv/bin/python"
    assert institution["institution-bootstrap-quality"]["command"] == [
        quality_python, "tests/fixtures/institution_bootstrap.py",
    ]
    for name, role in (
        (gateway_seed, "gateway"), ("institution-api-quality", "api"),
        ("institution-worker-quality", "worker"),
    ):
        assert institution[name]["command"] == [
            quality_python, "tests/fixtures/institution_runtime.py", role,
        ]
        assert institution[name]["environment"]["INSTITUTION_QUALITY_FIXTURE"] == "1"
    upstream = institution["institution-upstream-quality"]
    assert upstream["command"] == [quality_python, "backend/tests/fixtures/mock_llm_server.py"]
    assert upstream["environment"]["INSTITUTION_QUALITY_FIXTURE"] == "1"
    master = proxy["environment"]["LITELLM_MASTER_KEY"]
    assert "LITELLM_MASTER_KEY" not in seed["environment"]
    data_key = proxy["environment"]["LITELLM_API_KEY"]
    admin_key = proxy["environment"]["LITELLM_MODEL_ADMIN_KEY"]
    assert seed["environment"]["LITELLM_API_KEY"] == data_key
    assert seed["environment"]["LITELLM_MODEL_ADMIN_KEY"] == admin_key
    assert len({data_key, admin_key, master}) == 3
    assert all(key.startswith("sk-quality-institution-") for key in (data_key, admin_key, master))
    for name in (
        "institution-api-quality", "institution-worker-quality",
    ):
        environment = services[name]["environment"]
        assert "dramaforge_app:" in environment["DATABASE_URL"]
        assert environment["DATABASE_URL"].endswith("/dramaforge_institution")
        assert environment["REDIS_URL"].endswith("/14")
        assert environment["MINIO_BUCKET"] == "quality-institution"
        assert environment["APP_ENV"] != "test"  # Exercise the real SSE bridge.
        assert environment["LITELLM_GATEWAY_URL"] == f"http://{proxy_name}:4000"
        assert environment["LITELLM_API_KEY"] == data_key
        assert "LITELLM_MASTER_KEY" not in environment
        assert "LITELLM_MODEL_ADMIN_KEY" not in environment
        assert all(environment[key] == "false" for key in (
            "AGNES_ENABLED", "MINIMAX_ENABLED", "VOLCENGINE_ENABLED",
        ))
        assert services[name]["depends_on"] == {
            "institution-bootstrap-quality": {"condition": "service_completed_successfully"},
            gateway_seed: {"condition": "service_completed_successfully"},
            "redis-quality": {"condition": "service_healthy"},
            "minio-quality": {"condition": "service_healthy"},
        }
