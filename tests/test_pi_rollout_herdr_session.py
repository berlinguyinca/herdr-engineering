"""Pane executor (`restart_pane`, `run_restart`, `rollback_canary`) against a REAL herdr in an ISOLATED named session.

Each test starts its own headless `herdr --session pirt-test-<random> server`, one workspace/pane, and runs a stand-in
for pi (tests/fixtures/pi_rollout/pi_standin.sh, process argv0 "pi") in that pane. The stand-in reports to the real
herdr like pi does (agent state, session id, token pi_eng_rev) and prints the real "To resume this session:" block
on /quit. Nothing here talks to the user's default session: HERDR_* variables are removed from the environment, every
herdr call carries `--session <test name>`, and the pane id is asserted to come from the test session's own list before
anything is typed. The session is stopped and deleted in a finally.

Finding: herdr 0.9.5 accepted `pane report-agent-session` but never exposed `agent_session` in `agent get/list` for the
stand-in, so these tests exercise the pane-read resume-hint path (the session source `pane_read`).
"""
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from herdr_engineering import pi_rollout as pr

pytestmark = pytest.mark.skipif(shutil.which("herdr") is None, reason="herdr is not installed")
STANDIN = Path(__file__).parent / "fixtures" / "pi_rollout" / "pi_standin.sh"
T, OLD, BAD = "a" * 40, "b" * 40, "c" * 40
FAST = pr.Timing(quit_timeout=20, start_timeout=24, idle_timeout=3, poll=0.3)   # settle window = 6 s


def sh(*args, check=True, **kw):
    return subprocess.run(args, capture_output=True, text=True, check=check, timeout=60, **kw)


class Rig:
    def __init__(self, tmp_path):
        self.name = f"pirt-test-{uuid.uuid4().hex[:8]}"
        self.dir = tmp_path
        self.ctl, self.log = tmp_path / "ctl", tmp_path / "log"
        self.log.write_text("")
        self.server = None
        self.h = pr.Herdr(session=self.name)

    def herdr(self, *args):
        return sh("herdr", "--session", self.name, *args).stdout

    def start(self):
        bindir = self.dir / "bin"
        bindir.mkdir()
        (bindir / "pi").write_text(f'#!/bin/bash\nexec -a pi bash {STANDIN} "$@"\n')
        (bindir / "pi").chmod(0o755)
        self.server = subprocess.Popen(["herdr", "--session", self.name, "server"], stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(50):
            if self.name in sh("herdr", "session", "list", check=False).stdout:
                try:
                    self.herdr("workspace", "list")
                    break
                except subprocess.CalledProcessError:
                    pass
            time.sleep(0.2)
        else:   # never ready: say so instead of erroring later in `workspace create`
            raise RuntimeError(f"isolated herdr server for session {self.name} did not come up within 10 s")
        import json
        ws = json.loads(self.herdr("workspace", "create"))["result"]
        self.pane = ws["root_pane"]["pane_id"]
        self.assert_isolated()
        self.herdr("pane", "run", self.pane, f"export PATH={bindir}:$PATH PI_STANDIN_CONTROL={self.ctl} PI_STANDIN_LOG={self.log}")

    def assert_isolated(self):
        """The pane belongs to the test session's own server, not to the user's default session."""
        import json
        sessions = sh("herdr", "session", "list").stdout
        line = next(ln for ln in sessions.splitlines() if ln.startswith(self.name))
        assert f"sessions/{self.name}/" in line and "running" in line
        panes = json.loads(self.herdr("pane", "list"))["result"]["panes"]
        assert [p["pane_id"] for p in panes] == [self.pane]
        assert "HERDR_SOCKET_PATH" not in os.environ and "HERDR_PANE_ID" not in os.environ

    def launch(self, session_id, lines):
        """Write the stand-in's per-start script and start pi in the pane; wait until herdr sees it report."""
        self.ctl.write_text("".join(f"{ln}\n" for ln in lines))
        self.assert_isolated()
        self.herdr("pane", "run", self.pane, f"pi --session {session_id}")
        self.wait(lambda p: p is not None and p.pi_eng_rev is not None and p.status in ("idle", "working"))
        return self.h.pane(self.pane)

    def wait(self, ok, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            p = self.h.pane(self.pane)
            if ok(p):
                return p
            time.sleep(0.3)
        raise AssertionError("timed out waiting for the pane state")

    def starts(self):
        return [ln.split() for ln in self.log.read_text().splitlines()]

    def stop(self):
        sh("herdr", "session", "stop", self.name, check=False)
        for _ in range(30):
            if "stopped" in next((ln for ln in sh("herdr", "session", "list").stdout.splitlines()
                                  if ln.startswith(self.name)), "stopped"):
                break
            time.sleep(0.3)
        sh("herdr", "session", "delete", self.name, check=False)
        if self.server:
            try:
                self.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.server.terminate()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for var in ("HERDR_SOCKET_PATH", "HERDR_PANE_ID", "HERDR_ENV", "HERDR_TAB_ID", "HERDR_WORKSPACE_ID"):
        monkeypatch.delenv(var, raising=False)       # nothing can fall through to the user's default session
    r = Rig(tmp_path)
    try:
        r.start()
        yield r
    finally:
        r.stop()
        assert r.name not in sh("herdr", "session", "list").stdout


def test_happy_restart_resumes_same_session_on_target(rig):
    before = rig.launch("sess-happy", [f"{OLD} - idle 0 0", f"{T} - idle 0 0"])
    old_pid = rig.h.foreground_pid(rig.pane)
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "restarted", res
    assert res["session_source"] == "pane_read" and res["session_id"] == "sess-happy"
    assert res["new_pid"] != old_pid and res["verify"].startswith(f"pi_eng_rev={T[:12]}")
    assert rig.h.pane(rig.pane).pi_eng_rev == T
    assert [s[1] for s in rig.starts()] == ["sess-happy", "sess-happy"]       # same session resumed


def test_wrapped_two_row_hint_is_read_too(rig):
    """A narrow pane soft-wraps pi's one-line hint over two rows; the default stand-in prints the real one-line form."""
    before = rig.launch("sess-wrap", [f"{OLD} - idle 0 0 - wrap", f"{T} - idle 0 0"])
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "restarted", res
    assert res["session_source"] == "pane_read" and res["session_id"] == "sess-wrap"


def test_busy_pane_is_never_sent_quit(rig):
    before = rig.launch("sess-busy", [f"{OLD} - working 0 0"])
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "skipped" and "not idle" in res["reason"]
    assert len(rig.starts()) == 1 and "/quit" not in rig.herdr("pane", "read", rig.pane, "--lines", "40").split("pi --session", 1)[-1]
    assert rig.h.foreground(rig.pane)["argv0"] == "pi"                       # still running, untouched


def test_session_mismatch_after_resume_fails(rig):
    before = rig.launch("sess-one", [f"{OLD} - idle 0 0", f"{T} sess-other idle 0 0"])
    if before.session_id is None:
        pytest.skip("herdr 0.9.5 never exposed agent_session for a reported pi session (report-agent-session and "
                    "report-agent --agent-session-id both returned ok), so a session mismatch is not observable here")
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "failed", res
    assert "session" in res["reason"]


def test_canary_failure_rolls_back_to_previous(rig):
    before = rig.launch("sess-canary", [f"{OLD} - idle 0 0", f"{BAD} - idle 0 0", f"{OLD} - idle 0 0"])
    restaged = []
    out = pr.run_restart([None], T, OLD, time.time(), FAST, canary=rig.pane, restage=restaged.append,
                         herdrs={None: rig.h}, log=lambda s: None)
    assert out["stopped"] and "canary" in out["stopped"]
    assert restaged == [OLD]                                                  # previous revision restaged
    assert out["rollback"]["result"] == "restarted" and out["rollback"]["revision"] == OLD, out
    assert rig.h.pane(rig.pane).pi_eng_rev == OLD
    assert [s[1] for s in rig.starts()] == ["sess-canary"] * 3               # same session through all three starts
    assert before.pane_id == rig.pane


def test_shell_wait_and_settle_window_follow_the_pid(rig):
    # old pi takes 3 s to exit after /quit (the executor must wait for the shell); the new pi reports its token
    # 3 s after it starts (the settle window must wait for it instead of certifying on the pid alone).
    before = rig.launch("sess-slow", [f"{OLD} - idle 0 3", f"{T} - idle 3 0"])
    old_pid = rig.h.foreground_pid(rig.pane)
    t0 = time.monotonic()
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "restarted", res
    assert time.monotonic() - t0 >= 5.5
    assert res["new_pid"] != old_pid and res["verify"].startswith(f"pi_eng_rev={T[:12]}")   # token, not the pid fallback


def test_restage_that_times_out_does_not_escape_the_rollout(rig):
    rig.launch("sess-timeout", [f"{OLD} - idle 0 0", f"{BAD} - idle 0 0"])

    def restage(rev):
        raise subprocess.TimeoutExpired(["stage-release.py"], 1800)       # what stage() raises on a hung staging

    out = pr.run_restart([None], T, OLD, time.time(), FAST, canary=rig.pane, restage=restage,
                         herdrs={None: rig.h}, log=lambda s: None)          # returns, so the record can be written
    assert out["stopped"] and out["rollback"]["result"] == "failed" and "TimeoutExpired" in out["rollback"]["reason"]


def test_unexpected_error_keeps_the_pane_results_recorded_so_far(rig):
    """An error that escapes run_restart (here an interrupt during the rollback restage) still leaves the canary's
    result in the caller's `out`, which is what the CLI writes to the record."""
    rig.launch("sess-abort", [f"{OLD} - idle 0 0", f"{BAD} - idle 0 0"])

    def restage(rev):
        raise KeyboardInterrupt                                            # not caught by the rollout's handlers

    out: dict = {}
    with pytest.raises(KeyboardInterrupt):
        pr.run_restart([None], T, OLD, time.time(), FAST, canary=rig.pane, restage=restage,
                       herdrs={None: rig.h}, log=lambda s: None, out=out)
    assert [p["pane"] for p in out["panes"]] == [rig.pane], out
    assert out["panes"][0]["result"] == "failed" and out["stopped"] and "canary" in out["stopped"]


FILE_UUID = "01a1a796-bdf0-7080-a699-18503e9d4f21"      # uuid A: in the session file NAME (what herdr's path session yields)
HEADER_ID = "01a1ae51-6a05-719f-85e1-a59e62a8f99a"      # id B: in the file header, printed by pi in the resume hint


class PathSessionHerdr(pr.Herdr):
    """Real herdr for everything (panes, process-info, read, type, tokens). Only `pane()` overlays the planned id A as
    herdr's real pi integration reports it (agent_session kind "path"): herdr 0.9.5 never exposes a session reported
    through `pane report-agent-session` / `--agent-session-path` in `agent get` (probed: both ids and paths, sources
    `standin` and `herdr:pi`), so the stand-in cannot make a real herdr say it. The overlay is dropped once the stand-in releases the agent (real herdr pane() then returns None)."""

    def pane(self, pane_id):
        p = super().pane(pane_id)
        return None if p is None else pr.PiPane(**{**p.__dict__, "session_id": FILE_UUID, "session_source": "agent_session"})


def _path_rig(rig, lines):
    rig.h = PathSessionHerdr(session=rig.name)
    return rig.launch(FILE_UUID, lines)


def test_hint_at_tail_beats_file_name_id_with_an_old_hint_far_up(rig):
    """The pane's agent_session says A, pi prints B in its /quit hint, and an older hint sits far up the screen: the
    restart types `pi --session B`, records resume_hint with planned A."""
    ctl = f"{OLD} - idle 0 0 {HEADER_ID}"
    rig.herdr("pane", "run", rig.pane,
              "printf 'To resume this session:\\n  pi --session 01a00000-0000-7000-8000-00000000000a\\n'; seq 1 120")
    before = _path_rig(rig, [ctl, f"{T} - idle 0 0 {HEADER_ID}"])
    res = pr.restart_pane(rig.h, before, T, time.time(), FAST)
    assert res["result"] == "restarted", res
    assert res["session_source"] == "resume_hint" and res["session_id"] == HEADER_ID
    assert res["planned_session_id"] == FILE_UUID
    assert [s[1] for s in rig.starts()] == [FILE_UUID, HEADER_ID]            # what was typed: pi --session B
    assert HEADER_ID in rig.herdr("pane", "read", rig.pane, "--lines", "60")


def test_rollback_accepts_live_pane_reporting_file_name_id_after_hint_resume(rig):
    _path_rig(rig, [f"{OLD} - idle 0 0 {HEADER_ID}", f"{BAD} - idle 0 0 {HEADER_ID}",
                             f"{OLD} - idle 0 0 {HEADER_ID}"])
    restaged = []
    out = pr.run_restart([None], T, OLD, time.time(), FAST, canary=rig.pane, restage=restaged.append,
                         herdrs={None: rig.h}, log=lambda s: None)
    assert out["panes"][0]["session_source"] == "resume_hint" and out["panes"][0]["planned_session_id"] == FILE_UUID
    assert restaged == [OLD]
    assert out["rollback"]["result"] == "restarted", out                    # live pane reports A, session B accepted
    assert [s[1] for s in rig.starts()] == [FILE_UUID, HEADER_ID, HEADER_ID]
