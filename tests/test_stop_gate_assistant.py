"""Emergency STOP and the assistant runtime runner: no claim and no worker without a released STOP.

The activation is prepared and launched for real; only `systemctl` is a program on PATH that says no scope exists."""

from __future__ import annotations

import os
import time

import pytest

from herdr_engineering import assistant_pi_runner as runner
from herdr_engineering.stop_gate import StopGate
from tests.stop_plane import REFUSING, stop_plane
from tests.test_assistant_pi_runner import LIMITS, claim, fake_runtime


class Client:
    def __init__(self):
        self.claimed, self.reports = [], []

    def claim(self, runtime_id, host_id, nonce):
        self.claimed.append(runtime_id)
        return {"runtime": runtime_id}

    def report(self, runtime_id, body):
        self.reports.append(body)


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "systemctl").write_text("#!/bin/sh\n[ \"$2\" = show ] && echo LoadState=not-found\nexit 0\n")
    (tools / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    return path


@pytest.mark.parametrize("mode", REFUSING)
def test_a_queued_runtime_is_not_claimed(home, mode):
    client = Client()
    with stop_plane(home, mode):
        claimed, held = runner.claim_if_released(client, StopGate("assistant-runtime"), "runtime_1", "test-host", "n")
    assert claimed is None and "STOP gate" in held and client.claimed == []


def test_with_the_gate_off_the_claim_is_made_without_a_request(home):
    client = Client()
    with stop_plane(home, "stopped", setting="off") as plane:
        claimed, held = runner.claim_if_released(client, StopGate("assistant-runtime"), "runtime_1", "test-host", "n")
    assert (claimed, held) == ({"runtime": "runtime_1"}, None) and plane.requests == []


def activate(tmp_path, gate):
    source = fake_runtime(tmp_path)
    runtime_dir, digest = runner.stage_runtime(source, tmp_path / "runtimes")
    sandbox, worker = tmp_path / "sandbox", tmp_path / "worker.sh"
    sandbox.write_text("#!/bin/sh\n")
    worker.write_text(f"#!/bin/sh\ntouch {tmp_path / 'started'}\nexit 0\n"
                      "  call tasks_wait '{\"seconds\":20}' > \"$TMP/r.json\" || { sleep 5; continue; }\n")
    value = claim(digest)
    value["runtime"]["host_id"] = "test-host"
    value["lease_expires_at"] = time.time() + 60
    client = Client()
    with pytest.raises(runner.RunnerError) as error:
        runner.run_activation(client, "runtime_1", "test-host", "nonce-1", value, tmp_path / "activations",
                              runtime_dir, sandbox, worker, "https://collab.example", tmp_path / "sock", {},
                              runner.profile_digest(sandbox, LIMITS), gate=gate)
    return client, str(error.value)


@pytest.mark.parametrize("mode", REFUSING)
def test_a_claimed_runtime_starts_no_worker(tmp_path, home, mode):
    with stop_plane(home, mode):
        client, error = activate(tmp_path, StopGate("assistant-runtime"))
    assert "STOP gate" in error and not (tmp_path / "started").exists()
    assert [body["status"] for body in client.reports] == ["starting", "failed"]
