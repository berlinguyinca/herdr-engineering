"""Test that compose.yaml has env-driven mem_limit entries for web, worker and Postgres.

The design spec (docs/specs/2026-12-05-control-plane-memory-design.md, section 3 Budget)
requires safety-cap memory limits on the three main services. These use env variables
so they stay unlimited (0) until the operator sets them from measured peak + 30%.
"""
import yaml
from pathlib import Path


COMPOSE_PATH = Path(__file__).parents[2] / "deploy" / "control-plane" / "compose.yaml"

# The three services that need safety-cap mem_limits
SERVICES_AND_VARS = {
    "control-plane-web": "FABRIC_MEM_LIMIT_WEB",
    "control-plane-worker": "FABRIC_MEM_LIMIT_WORKER",
    "postgres": "FABRIC_MEM_LIMIT_POSTGRES",
}


def _load_compose():
    with open(COMPOSE_PATH) as f:
        return yaml.safe_load(f)


def test_limits_default_unlimited():
    """All three services have mem_limit referencing an env var with default 0 (unlimited)."""
    compose = _load_compose()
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


def test_limits_read_env():
    """The mem_limit values use the correct env variable names per the spec."""
    compose = _load_compose()
    services = compose["services"]

    # Verify the exact variable names from the acceptance criteria
    assert "control-plane-web" in services
    assert services["control-plane-web"]["mem_limit"] == "${FABRIC_MEM_LIMIT_WEB:-0}"

    assert "control-plane-worker" in services
    assert services["control-plane-worker"]["mem_limit"] == "${FABRIC_MEM_LIMIT_WORKER:-0}"

    assert "postgres" in services
    assert services["postgres"]["mem_limit"] == "${FABRIC_MEM_LIMIT_POSTGRES:-0}"


def test_existing_memory_services_unchanged():
    """The hindsight-db and hindsight-api services keep their hardcoded mem_limits."""
    compose = _load_compose()
    services = compose["services"]

    # hindsight-db has mem_limit: 4g
    if "hindsight-db" in services:
        assert services["hindsight-db"]["mem_limit"] == "4g"

    # hindsight-api has mem_limit: 6g
    if "hindsight-api" in services:
        assert services["hindsight-api"]["mem_limit"] == "6g"
