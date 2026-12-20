"""Local pane controller checks. Live round trips require an explicitly selected parent."""

import json
import os
import subprocess
import sys

import pytest

from herdr_engineering.agent_pane import command


@pytest.mark.parametrize("kind", ["pi", "codex"])
def test_command_never_contains_prompt(kind, tmp_path):
    argv = command(kind, tmp_path / "answer")
    assert argv[0] == kind
    assert "-p" in argv if kind == "pi" else argv[-1] == "-"


def test_empty_prompt_refused_before_split():
    result = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "agent-pane", "pi", "--parent", "w0:p0"],
        input=" ",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert json.loads(result.stdout)["state"] == "invalid_prompt"


@pytest.mark.skipif(not os.getenv("HERDR_TEST_PARENT"), reason="requires a live local Herdr pane")
@pytest.mark.parametrize("kind", ["pi", "codex"])
def test_real_pane_round_trip(kind):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "herdr_engineering.cli",
            "agent-pane",
            kind,
            "--parent",
            os.environ["HERDR_TEST_PARENT"],
            "--timeout",
            "120",
        ],
        input="Reply with only the single word PANE_OK. Do not use tools.",
        text=True,
        capture_output=True,
        timeout=180,
    )
    row = json.loads(result.stdout)
    assert result.returncode == 0, row
    assert row["state"] == "completed"
    assert row["pane_id"] != os.environ["HERDR_TEST_PARENT"]
    assert row["session_id"] and row["exit_code"] == 0
    assert "PANE_OK" in row["result"]
    assert row["closed"]


def test_pi_uses_fabric_route(tmp_path):
    argv = command("pi", tmp_path / "answer")
    assert argv[1:5] == ["--provider", "metabolomics", "--model", "qwen4"]
    assert "--no-tools" in argv


@pytest.mark.parametrize(
    "parent,seconds", [("", "30"), ("w1:p1", "0"), ("w1:p1", "3601"), ("w1:p1", "1.5")]
)
def test_bad_request_never_splits(parent, seconds):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "herdr_engineering.cli",
            "agent-pane",
            "pi",
            "--parent",
            parent,
            "--timeout",
            seconds,
        ],
        input="no split",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert json.loads(result.stdout)["state"] == "invalid_request"


@pytest.mark.parametrize("parent,expected", [("w2:p2", "wrong_pane"), ("w1:p1", "launch_failed")])
def test_worker_publishes_failure_before_start(tmp_path, parent, expected):
    from herdr_engineering import agent_pane

    (tmp_path / "request").write_text(
        json.dumps(
            {
                "pane_id": "w1:p1",
                "kind": "pi",
                "timeout": 1,
                "cwd": str(tmp_path),
            }
        )
    )
    (tmp_path / "prompt").write_text("hello")
    subprocess.run(
        [sys.executable, "-I", agent_pane.__file__],
        env={"HERDR_JOB_DIR": str(tmp_path), "HERDR_PANE_ID": parent, "PATH": str(tmp_path)},
        check=True,
        timeout=5,
    )
    assert json.loads((tmp_path / "done").read_text()) == {"state": expected, "exit_code": None}
    assert not (tmp_path / "pending").exists()


def test_missing_local_server_fails_cleanly(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "herdr_engineering.cli", "agent-pane", "codex", "--parent", "w2:p2"],
        env={**os.environ, "PATH": str(tmp_path), "HERDR_ENGINEERING_STATE": str(tmp_path)},
        input="hello",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["state"] == "split_failed"
    assert list((tmp_path / "agent-pane").iterdir()) == []
