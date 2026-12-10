"""Test that compose.yaml has env-driven mem_limit entries for web, worker and Postgres.

The design spec (docs/specs/2026-12-05-control-plane-memory-design.md, section 3 Budget)
requires safety-cap memory limits on the three main services. These use env variables
so they stay unlimited (0) until the operator sets them from measured peak + 30%.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from herdr_engineering import fleet_config_cli as fcc
from herdr_engineering.fleet_config import load_fleet_config


COMPOSE_PATH = Path(__file__).parents[2] / "deploy" / "control-plane" / "compose.yaml"
REAL_DOCKER_CONFIG = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")

# The three services that need safety-cap mem_limits
SERVICES_AND_VARS = {
    "control-plane-web": "FABRIC_MEM_LIMIT_WEB",
    "control-plane-worker": "FABRIC_MEM_LIMIT_WORKER",
    "postgres": "FABRIC_MEM_LIMIT_POSTGRES",
}


def _compose_ok():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


docker_required = pytest.mark.skipif(not _compose_ok(), reason="docker compose not available")


ANSWERS = {
    "public_url": "https://cp.example.test", "llm_upstream_url": "https://llm.example.test",
    "llm_upstream_key": "placeholder-llm-value", "ci_url": "https://ci.example.test",
    "ci_token": "placeholder-ci-value", "web_bind": "127.0.0.1", "web_port": "8080",
    "gateway_tailnet_ip": "100.64.0.7", "hosts": {"bender": ["builder"]},
}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    home = tmp_path / "h"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


def _setup(tmp_path):
    central = tmp_path / "fleet" / "fleet-config.yaml"
    fcc.init_config(central, dict(ANSWERS))
    envdir = tmp_path / "env"
    envdir.mkdir(mode=0o700)
    envfile = envdir / "compose.env"
    fcc.render_compose(load_fleet_config(central), envfile)
    return central, envfile


def _config(central, envfile, extra_env=None):
    cmd = ["docker", "compose", "-p", "t", "-f", str(COMPOSE_PATH), "--env-file", str(envfile), "config", "--format", "json"]
    d = central.parent
    env = {**os.environ, "DOCKER_CONFIG": REAL_DOCKER_CONFIG,
           "HERDR_CP_FLEET_DIR": str(d), "HERDR_LLM_SLICE_DIR": str(d), "HERDR_CP_IMAGE_TAG": "t",
           "HERDR_CP_GIT_COMMIT": "t", "HERDR_CP_GITHUB_APP_DIR": str(d), "HERDR_CP_APPS_DIR": str(d),
           "HERDR_CP_PIPELINES_DIR": str(d), "HERDR_SHARES_DIR": str(d), "HERDR_SHARE_EVENTS_DIR": str(d),
           "HERDR_COLLAB_MIRROR_DIR": str(d), "HERDR_COLLAB_OUTBOX_DIR": str(d), "HERDR_COLLAB_SPOOL_DIR": str(d)}
    # Remove any existing FABRIC_MEM_LIMIT_* from the ambient environment
    for k in list(env):
        if k.startswith("FABRIC_MEM_LIMIT_"):
            del env[k]
    if extra_env:
        env.update(extra_env)
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)


@docker_required
def test_limits_default_unlimited(tmp_path):
    """All three services have mem_limit that resolves to no limit (absent) by default.

    Docker Compose drops mem_limit=0 from the resolved config (0 = no limit).
    """
    central, envfile = _setup(tmp_path)
    result = _config(central, envfile)
    assert result.returncode == 0, f"docker compose config failed: {result.stderr}"

    cfg = json.loads(result.stdout)
    services = cfg["services"]

    for service_name in SERVICES_AND_VARS:
        assert service_name in services, f"Service {service_name} not found in compose config"
        svc = services[service_name]
        # mem_limit=0 is dropped from Docker Compose's resolved config
        # The key should be absent (None from .get())
        assert svc.get("mem_limit") is None, (
            f"Service {service_name} should have no mem_limit by default, got {svc.get('mem_limit')}"
        )


@docker_required
def test_limits_read_env(tmp_path):
    """The mem_limit values respect env var overrides."""
    central, envfile = _setup(tmp_path)

    # Set custom limits via env
    extra_env = {
        "FABRIC_MEM_LIMIT_WEB": "1g",
        "FABRIC_MEM_LIMIT_WORKER": "2g",
        "FABRIC_MEM_LIMIT_POSTGRES": "512m",
    }
    result = _config(central, envfile, extra_env)
    assert result.returncode == 0, f"docker compose config failed: {result.stderr}"

    cfg = json.loads(result.stdout)
    services = cfg["services"]

    # Docker Compose normalizes memory strings to byte counts (as strings)
    # 1g = 1073741824, 2g = 2147483648, 512m = 536870912
    expected = {
        "control-plane-web": "1073741824",
        "control-plane-worker": "2147483648",
        "postgres": "536870912",
    }
    for service_name, expected_bytes in expected.items():
        assert service_name in services
        svc = services[service_name]
        assert svc.get("mem_limit") == expected_bytes, (
            f"Service {service_name} mem_limit should be {expected_bytes}, got {svc.get('mem_limit')}"
        )


def test_yaml_structure():
    """Verify the raw YAML has the correct ${ENV_VAR:-0} template syntax."""
    with open(COMPOSE_PATH) as f:
        compose = yaml.safe_load(f)

    services = compose["services"]

    for service_name, env_var in SERVICES_AND_VARS.items():
        assert service_name in services, f"Service {service_name} not found in compose.yaml"
        svc = services[service_name]
        assert "mem_limit" in svc, f"Service {service_name} missing mem_limit"
        mem_limit = svc["mem_limit"]
        # Should be in the form ${ENV_VAR:-0} where 0 means unlimited
        expected = f"${{{env_var}:-0}}"
        assert mem_limit == expected, (
            f"Service {service_name} mem_limit should be '{expected}', got '{mem_limit}'"
        )
