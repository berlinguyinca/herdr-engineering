"""Test that memory budget limits sum to at most 8 GiB (issue #1071).

Parses the mem-budget.env.example file and asserts the total is within budget.
"""
from __future__ import annotations

import re
from pathlib import Path

BUDGET_PATH = Path(__file__).resolve().parents[2] / "deploy" / "control-plane" / "mem-budget.env.example"
MAX_BUDGET_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB


def parse_env_file(path: Path) -> dict[str, int]:
    """Parse a simple KEY=VALUE env file and return integer values."""
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        # Remove inline comments
        val = val.split("#", 1)[0].strip()
        try:
            values[key.strip()] = int(val)
        except ValueError:
            pass  # skip non-integer values
    return values


def test_mem_budget_example_exists():
    """The example budget file exists."""
    assert BUDGET_PATH.exists(), f"Missing {BUDGET_PATH}"


def test_mem_budget_has_four_variables():
    """The budget file defines four limit variables."""
    values = parse_env_file(BUDGET_PATH)
    required = {"WEB_MEM_LIMIT", "WORKER_MEM_LIMIT", "POSTGRES_MEM_LIMIT", "PREWARM_MEM_LIMIT"}
    assert required.issubset(values.keys()), f"Missing variables: {required - values.keys()}"


def test_mem_budget_sum_at_most_8gib():
    """The sum of all memory limits is at most 8 GiB."""
    values = parse_env_file(BUDGET_PATH)
    total = sum(values.values())
    assert total <= MAX_BUDGET_BYTES, (
        f"Memory budget {total} bytes ({total / (1024**3):.2f} GiB) "
        f"exceeds maximum {MAX_BUDGET_BYTES} bytes ({MAX_BUDGET_BYTES / (1024**3):.2f} GiB)"
    )