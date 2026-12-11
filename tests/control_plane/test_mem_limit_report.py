"""Test that mem-limit-report.py exists, is executable, and follows the W4a observe-only contract.

The script reads container peak samples and prints proposed limits (peak + 30%)
without changing anything. This is the observe-only tool for the W4a memory caps.
"""

import importlib.util
import math
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parent.parent.parent / "deploy/control-plane/mem-limit-report.py"


def _module():
    spec = importlib.util.spec_from_file_location("mem_limit_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_exists():
    """The report script exists and is executable (CI invokes it directly)."""
    assert SCRIPT.exists(), f"Script not found at {SCRIPT}"
    assert os.access(SCRIPT, os.X_OK), "Script should be executable"


def test_load_samples(tmp_path):
    """Verify load_samples reads JSON-lines and keeps every sample row."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text(
        '{"container": "web", "rss_bytes": 100, "ts": "2026-01-01T00:00:00Z"}\n'
        '{"container": "web", "rss_bytes": 200, "ts": "2026-01-01T00:01:00Z"}\n'
        '{"container": "worker", "rss_bytes": 50, "ts": "2026-01-01T00:00:00Z"}\n'
    )

    samples = _module().load_samples(str(samples_file))

    assert len(samples) == 3, "Every sample line is kept"
    by_name = {}
    for s in samples:
        by_name.setdefault(s["container"], []).append(s["rss_bytes"])
    assert by_name == {"web": [100, 200], "worker": [50]}


def test_propose():
    """Verify propose applies ceil(peak * 1.30) and sorts by container name."""
    samples = [
        {"container": "web", "rss_bytes": 1000, "ts": "2026-01-01T00:00:00Z"},
        {"container": "web", "rss_bytes": 900, "ts": "2026-01-01T00:00:00Z"},
        {"container": "worker", "rss_bytes": 500, "ts": "2026-01-01T00:00:00Z"},
        {"container": "postgres", "rss_bytes": 2000, "ts": "2026-01-01T00:00:00Z"},
    ]

    proposals = _module().propose(samples)

    # Sorted by container name; peak is max sample; proposed is ceil(peak * 1.3)
    assert [p["container"] for p in proposals] == ["postgres", "web", "worker"]
    assert proposals[0]["peak"] == 2000
    assert proposals[0]["proposed"] == math.ceil(2000 * 1.3)
    assert proposals[1]["peak"] == 1000, "web peak is the max of its samples"
    assert proposals[1]["proposed"] == math.ceil(1000 * 1.3)
    assert proposals[2]["peak"] == 500
    assert proposals[2]["proposed"] == math.ceil(500 * 1.3)


def test_propose_ceil_rounds_up():
    """ceil() must round fractional limits up, not truncate."""
    # 1001 * 1.3 = 1301.3 -> ceil = 1302
    proposals = _module().propose(
        [{"container": "web", "rss_bytes": 1001, "ts": "2026-01-01T00:00:00Z"}]
    )
    assert proposals[0]["proposed"] == 1302


def test_max_total_gib_warning(tmp_path):
    """Verify the script warns when proposed sum exceeds --max-total-gib."""
    samples_file = tmp_path / "samples.jsonl"
    # 3 x 1 GiB peak -> proposed sum ~3.9 GiB
    samples_file.write_text(
        '{"container": "web", "rss_bytes": 1073741824, "ts": "2026-01-01T00:00:00Z"}\n'
        '{"container": "worker", "rss_bytes": 1073741824, "ts": "2026-01-01T00:00:00Z"}\n'
        '{"container": "postgres", "rss_bytes": 1073741824, "ts": "2026-01-01T00:00:00Z"}\n'
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file), "--max-total-gib", "3"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, "Script should always exit 0"
    assert "WARNING" in result.stdout, "Should warn when sum exceeds budget"


def test_max_total_gib_no_warning(tmp_path):
    """Verify no warning when sum is below --max-total-gib."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text(
        '{"container": "web", "rss_bytes": 1073741824, "ts": "2026-01-01T00:00:00Z"}\n'
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file), "--max-total-gib", "10"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, "Script should always exit 0"
    assert "WARNING" not in result.stdout, "Should not warn when under budget"


def test_missing_file_error_and_exit_zero(tmp_path):
    """A missing samples file prints ERROR on stderr and still exits 0."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(tmp_path / "does-not-exist.jsonl")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a missing file"
    assert "ERROR" in result.stderr


def test_bad_json_line_error_and_exit_zero(tmp_path):
    """A malformed line prints ERROR on stderr and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text("not json at all\n")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on malformed input"
    assert "ERROR" in result.stderr


def test_missing_key_error_and_exit_zero(tmp_path):
    """A sample line missing a required key prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text('{"container": "web", "ts": "2026-01-01T00:00:00Z"}\n')

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a bad sample"
    assert "ERROR" in result.stderr


def test_non_object_line_error_and_exit_zero(tmp_path):
    """A JSON line that is not an object (e.g. 123) prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text("123\n")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a non-object line"
    assert "ERROR" in result.stderr


def test_non_numeric_rss_bytes_error_and_exit_zero(tmp_path):
    """A sample whose rss_bytes is a string prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text(
        '{"container": "web", "rss_bytes": "many", "ts": "2026-01-01T00:00:00Z"}\n'
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a non-numeric rss_bytes"
    assert "ERROR" in result.stderr


def test_negative_rss_bytes_error_and_exit_zero(tmp_path):
    """A sample with negative rss_bytes prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text('{"container": "web", "rss_bytes": -1, "ts": "2026-01-01T00:00:00Z"}\n')

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a negative rss_bytes"
    assert "ERROR" in result.stderr


def test_non_string_container_error_and_exit_zero(tmp_path):
    """A sample whose container is not a string prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text('{"container": 123, "rss_bytes": 100, "ts": "2026-01-01T00:00:00Z"}\n')

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on a non-string container"
    assert "ERROR" in result.stderr


def test_infinity_rss_bytes_error_and_exit_zero(tmp_path):
    """A sample with Infinity rss_bytes prints ERROR and still exits 0."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text(
        '{"container": "web", "rss_bytes": Infinity, "ts": "2026-01-01T00:00:00Z"}\n'
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(samples_file)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "Observe-only: exit 0 even on Infinity rss_bytes"
    assert "ERROR" in result.stderr


def test_exit_code_zero(tmp_path):
    """Verify the script always exits 0 (report only, no enforcement)."""
    samples_file = tmp_path / "samples.jsonl"
    samples_file.write_text(
        '{"container": "web", "rss_bytes": 100, "ts": "2026-01-01T00:00:00Z"}\n'
    )

    result = subprocess.run([sys.executable, str(SCRIPT), str(samples_file)], capture_output=True)
    assert result.returncode == 0, f"Report should exit 0, got {result.returncode}"

    result = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True)
    assert result.returncode == 0, f"--help should exit 0, got {result.returncode}"
