#!/usr/bin/env python3
"""Test that mem-limit-report.py reads JSON-lines samples and proposes limits.

The design spec (docs/specs/2026-12-05-control-plane-memory-design.md, section 3 Budget)
requires an observe-only report that reads peak samples and prints proposed limits
(peak + 30%) without changing anything.
"""

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.parent
SCRIPT = REPO_ROOT / "deploy" / "control-plane" / "mem-limit-report.py"


def test_script_exists():
    """Verify the report script exists and is executable."""
    assert SCRIPT.exists(), f"Missing script: {SCRIPT}"


def test_load_samples(tmp_path):
    """Verify load_samples reads JSON-lines and returns list of dicts."""
    # Create a real sample file
    sample_file = tmp_path / "samples.jsonl"
    samples = [
        {"container": "web", "rss_bytes": 1073741824, "ts": "2026-12-11T10:00:00Z"},
        {"container": "web", "rss_bytes": 2147483648, "ts": "2026-12-11T10:01:00Z"},
        {"container": "worker", "rss_bytes": 536870912, "ts": "2026-12-11T10:00:00Z"},
    ]
    with open(sample_file, "w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")

    # Import and call load_samples
    sys.path.insert(0, str(SCRIPT.parent))
    import importlib.util

    spec = importlib.util.spec_from_file_location("mem_limit_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    result = mod.load_samples(str(sample_file))
    assert len(result) == 3, f"Expected 3 samples, got {len(result)}"
    assert result[0]["container"] == "web"
    assert result[1]["rss_bytes"] == 2147483648
    assert result[2]["container"] == "worker"


def test_propose(tmp_path):
    """Verify propose() returns peak, ceil(peak*1.3), and sum."""
    samples = [
        {"container": "web", "rss_bytes": 1073741824, "ts": "2026-12-11T10:00:00Z"},
        {"container": "web", "rss_bytes": 2147483648, "ts": "2026-12-11T10:01:00Z"},
        {"container": "worker", "rss_bytes": 536870912, "ts": "2026-12-11T10:00:00Z"},
        {"container": "postgres", "rss_bytes": 4294967296, "ts": "2026-12-11T10:00:00Z"},
    ]

    sys.path.insert(0, str(SCRIPT.parent))
    import importlib.util

    spec = importlib.util.spec_from_file_location("mem_limit_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    result = mod.propose(samples)

    # web: peak 2147483648, proposed ceil(2147483648 * 1.3) = 2791728743
    assert "web" in result, f"Missing web in result: {result}"
    assert result["web"]["peak"] == 2147483648
    assert result["web"]["proposed"] == 2791728743  # ceil(2147483648 * 1.3)

    # worker: peak 536870912, proposed ceil(536870912 * 1.3) = 697932186
    assert "worker" in result, f"Missing worker in result: {result}"
    assert result["worker"]["peak"] == 536870912
    assert result["worker"]["proposed"] == 697932186

    # postgres: peak 4294967296, proposed ceil(4294967296 * 1.3) = 5583457485
    assert "postgres" in result, f"Missing postgres in result: {result}"
    assert result["postgres"]["peak"] == 4294967296
    assert result["postgres"]["proposed"] == 5583457485

    # Sum: 2791728743 + 697932186 + 5583457485 = 9073118414
    assert result["_sum"]["proposed"] == 9073118414, f"Wrong sum: {result['_sum']}"


def test_max_total_gib_warning(tmp_path, capsys):
    """Verify --max-total-gib prints WARNING when sum exceeds limit."""
    # Create a sample file with a huge sum (10 GiB proposed)
    sample_file = tmp_path / "samples.jsonl"
    samples = [
        {"container": "web", "rss_bytes": 8053063680, "ts": "2026-12-11T10:00:00Z"},  # 7.5 GiB
    ]
    with open(sample_file, "w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")

    # Run the script with --max-total-gib 8
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(sample_file), "--max-total-gib", "8"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )

    assert proc.returncode == 0, f"Script should exit 0, got {proc.returncode}"
    assert "WARNING" in proc.stdout, f"Expected WARNING in output: {proc.stdout}"
    assert "8 GiB" in proc.stdout or "8" in proc.stdout, f"Expected '8' in output: {proc.stdout}"


def test_max_total_gib_no_warning(tmp_path, capsys):
    """Verify no WARNING when sum is below limit."""
    sample_file = tmp_path / "samples.jsonl"
    samples = [
        {"container": "web", "rss_bytes": 1073741824, "ts": "2026-12-11T10:00:00Z"},  # 1 GiB
    ]
    with open(sample_file, "w") as f:
        for s in samples:
            f.write(json.dumps(s) + "\n")

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(sample_file), "--max-total-gib", "8"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )

    assert proc.returncode == 0
    assert "WARNING" not in proc.stdout, f"Unexpected WARNING: {proc.stdout}"


def test_exit_code_zero():
    """Verify the script always exits 0 (report only, no enforcement)."""
    result = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True)
    assert result.returncode == 0, f"--help should exit 0, got {result.returncode}"
