"""Test that Postgres memory settings in compose.yaml match the design spec.

Validates shared_buffers=1GB and maintenance_work_mem=256MB are set correctly,
and that effective_cache_size is unchanged.
"""
from pathlib import Path

import yaml


def test_postgres_memory_flags():
    """Parse compose.yaml and verify Postgres memory settings."""
    compose_path = Path(__file__).parents[2] / "deploy" / "control-plane" / "compose.yaml"

    with open(compose_path) as f:
        compose = yaml.safe_load(f)

    postgres_service = compose["services"]["postgres"]
    command = postgres_service["command"]

    # Convert command list to a dict for easier checking
    # Command format: ["postgres", "-c", "key=value", "-c", "key=value", ...]
    flags = {}
    i = 0
    while i < len(command):
        if command[i] == "-c" and i + 1 < len(command):
            flag = command[i + 1]
            if "=" in flag:
                key, value = flag.split("=", 1)
                # Assert no duplicate keys
                assert key not in flags, f"Duplicate flag: {key}"
                flags[key] = value
            i += 2
        else:
            i += 1

    # Verify required settings
    assert "shared_buffers" in flags, "shared_buffers not set"
    assert flags["shared_buffers"] == "1GB", f"shared_buffers should be 1GB, got {flags['shared_buffers']}"

    assert "maintenance_work_mem" in flags, "maintenance_work_mem not set"
    assert flags["maintenance_work_mem"] == "256MB", f"maintenance_work_mem should be 256MB, got {flags['maintenance_work_mem']}"

    # Verify effective_cache_size is unchanged per the spec
    assert "effective_cache_size" in flags, "effective_cache_size not set"
    assert flags["effective_cache_size"] == "96GB", f"effective_cache_size should be 96GB, got {flags['effective_cache_size']}"
