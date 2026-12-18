"""Kill switch and dead-man heartbeat, on real files and real processes."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.act import ActResult, act
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.control import Control, SendGate, pid_alive
from herdr_engineering.supervisor.models import Finding, Verdict
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
PROMPT = (FIX / "synthetic_claude_bash_permission_git_status.txt").read_text()
IDLE = (FIX / "claude_idle.txt").read_text()


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def approve(pane):
    c = classify(PROMPT, pane.harness)
    return Finding(pane, c.kind, c.excerpt, c.proposed_keys, Verdict.APPROVE, "r1", "why", c.action)


def test_pid_alive_uses_real_processes(dead_pid):
    import os
    assert pid_alive(os.getpid()) and not pid_alive(dead_pid) and not pid_alive(0) and not pid_alive(-5)


def test_pause_survives_a_restart_and_resume_clears_it(tmp_path):
    Control(tmp_path, clock=Clock(5.0)).pause("maintenance window")
    again = Control(tmp_path)  # a new process
    info = again.pause_info()
    assert info is not None and info.reason == "maintenance window" and info.since == 5.0
    again.resume()
    assert Control(tmp_path).pause_info() is None
    again.resume()  # idempotent


def test_pause_without_reason_and_corrupt_file_fail_closed(tmp_path):
    control = Control(tmp_path)
    control.pause(None)
    assert control.pause_info() is not None
    (tmp_path / "pause.json").write_text("{not json")
    info = Control(tmp_path).pause_info()
    assert info is not None and "unreadable" in info.reason  # a damaged pause file still pauses


def test_gate_requires_a_fresh_heartbeat_from_a_live_pid(tmp_path, dead_pid):
    import os
    clock = Clock()
    control = Control(tmp_path, clock=clock)
    gate = SendGate(control, max_age_s=180)
    assert "no heartbeat" in gate.refusal()  # missing heartbeat fails closed
    control.beat(pid=os.getpid(), cycle=1, interval_s=60)
    assert gate.refusal() is None
    clock.now += 181
    assert "stale" in gate.refusal()
    control.beat(pid=os.getpid(), cycle=2, interval_s=60)
    assert gate.refusal() is None
    control.beat(pid=dead_pid, cycle=3, interval_s=60)
    assert "not alive" in gate.refusal()


def test_paused_gate_refuses_before_anything_else(tmp_path):
    import os
    control = Control(tmp_path)
    control.beat(pid=os.getpid(), cycle=1, interval_s=60)
    control.pause("because")
    assert "paused" in SendGate(control, max_age_s=180).refusal()


def run_act(tmp_path, gate, apply=True):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    out = act(approve(pane), apply=apply, screens=fleet, sink=fleet, audit=AuditLog(tmp_path / "audit.jsonl"),
              settle_s=0, attempts=1, gate=gate)
    return out, fleet


def test_act_sends_nothing_while_paused_and_says_so(tmp_path):
    import os
    control = Control(tmp_path / "s")
    control.beat(pid=os.getpid(), cycle=1, interval_s=60)
    control.pause("human is at the keyboard")
    out, fleet = run_act(tmp_path, SendGate(control, 180))
    assert out.result is ActResult.PAUSED and "human is at the keyboard" in out.detail and fleet.sent == []
    dry, _ = run_act(tmp_path, SendGate(control, 180), apply=False)
    assert dry.result is ActResult.PAUSED  # even the dry-run says it would not be allowed
    rows = AuditLog(tmp_path / "audit.jsonl").read()
    assert [r["result"] for r in rows] == ["paused", "paused"]


def test_act_fails_closed_on_a_stalled_or_dead_supervisor(tmp_path, dead_pid):
    import os
    clock = Clock()
    control = Control(tmp_path / "s", clock=clock)
    gate = SendGate(control, 180)
    out, fleet = run_act(tmp_path, gate)
    assert out.result is ActResult.SUPERVISOR_STALLED and fleet.sent == []  # no heartbeat yet
    control.beat(pid=os.getpid(), cycle=1, interval_s=60)
    out, fleet = run_act(tmp_path, gate)
    assert out.result is ActResult.SENT_VERIFIED and fleet.sent == [("local/w1:p1", ("enter",))]
    clock.now += 600
    out, fleet = run_act(tmp_path, gate)
    assert out.result is ActResult.SUPERVISOR_STALLED and fleet.sent == []
    control.beat(pid=dead_pid, cycle=2, interval_s=60)
    out, fleet = run_act(tmp_path, gate)
    assert out.result is ActResult.SUPERVISOR_STALLED and "not alive" in out.detail


def cli(argv, fleet, tmp_path, capsys, clock=None):
    args = _build_parser().parse_args(["supervisor", *argv])
    services = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None,
                        **({"clock": clock} if clock else {}))
    code = execute(args, services)
    return code, capsys.readouterr().out


@pytest.fixture
def fleet():
    f = MemoryFleet()
    f.add(make_pane("w1:p1"), PROMPT, PROMPT, after_keys=IDLE)
    return f


def test_pause_run_resume_cycle_through_the_cli(fleet, tmp_path, capsys):
    code, out = cli(["pause", "--reason", "demo"], fleet, tmp_path, capsys)
    assert code == 0 and "paused" in out
    code, out = cli(["status", "--json"], fleet, tmp_path, capsys)
    status = json.loads(out)
    assert status["paused"] is True and status["reason"] == "demo"
    code, out = cli(["scan", "--json"], fleet, tmp_path, capsys)  # scan and digest still work
    assert code == 0 and json.loads(out)["findings"]
    code, out = cli(["digest"], fleet, tmp_path, capsys)
    assert code == 0
    code, out = cli(["run", "--once", "--apply", "--json"], fleet, tmp_path, capsys)
    results = {a["pane"]: a for a in json.loads(out)["actions"]}
    assert fleet.sent == [] and results["local/w1:p1"]["result"] == "paused"
    assert "demo" in results["local/w1:p1"]["detail"]
    cli(["resume"], fleet, tmp_path, capsys)
    code, out = cli(["run", "--once", "--apply", "--json"], fleet, tmp_path, capsys)
    assert fleet.sent == [("local/w1:p1", ("enter",))]


def test_run_writes_a_heartbeat_every_cycle(fleet, tmp_path, capsys):
    import os
    cli(["run", "--once", "--json"], fleet, tmp_path, capsys)
    beat = json.loads((tmp_path / "state" / "heartbeat.json").read_text())
    assert beat["pid"] == os.getpid() and beat["cycle"] == 1
    _, out = cli(["status", "--json"], fleet, tmp_path, capsys)
    status = json.loads(out)
    assert status["loop_alive"] is True and status["heartbeat_age_s"] >= 0


def test_a_cycle_that_outlives_the_heartbeat_does_not_send(tmp_path, capsys):
    clock = Clock()

    class SlowFleet(MemoryFleet):
        def read_screen(self, pane):
            clock.now += 500  # the scan itself takes longer than three cycles
            return super().read_screen(pane)

    slow = SlowFleet()
    slow.add(make_pane("w1:p1"), PROMPT, PROMPT, after_keys=IDLE)
    _, out = cli(["run", "--once", "--apply", "--json", "--heartbeat-max-age", "180"], slow, tmp_path, capsys,
                 clock=clock)
    [action] = json.loads(out)["actions"]
    assert action["result"] == "supervisor_stalled" and slow.sent == []


def test_status_without_a_loop(fleet, tmp_path, capsys):
    _, out = cli(["status"], fleet, tmp_path, capsys)
    assert "not paused" in out and "no heartbeat" in out
