"""Emergency STOP and the supervisor: dispatch, restart and run --apply start nothing without a released STOP."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_engineering.stop_gate import StopGate
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.control import Control
from herdr_engineering.supervisor.models import PromptKind
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE
from herdr_engineering.supervisor.restart import run_restart_plan
from tests.stop_plane import REFUSING, stop_plane
from tests.supervisor.memory_fleet import MemoryFleet, make_pane
from tests.supervisor.memory_launch import MemoryLaunchSink, MemoryWorktreeSink
from tests.supervisor.test_dispatch import parse
from tests.supervisor.test_restart import SAFE, Gate, plan_for, policy_with

GIT_STATUS = "synthetic_claude_bash_permission_git_status.txt"
FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    return path


def services(tmp_path: Path, fleet=None) -> Services:
    from herdr_engineering.supervisor.placement import ShellProbeRunner
    return Services(fleet=fleet or MemoryFleet(), state=tmp_path / "state", load_context=lambda p: None,
                    probe_runner=ShellProbeRunner({}), launch_sink=MemoryLaunchSink(),
                    worktree_sink=MemoryWorktreeSink())


def allowing(tmp_path: Path, section: str) -> str:
    path = tmp_path / "policy.yaml"
    old = f"{section}:\n  allow_apply: false"
    text = DEFAULT_POLICY_FILE.read_text()
    assert old in text
    path.write_text(text.replace(old, f"{section}:\n  allow_apply: true", 1))
    return str(path)


def dispatch(tmp_path: Path, capsys):
    svc = services(tmp_path)
    assert execute(parse("dispatch", "plan", "--goal", "g", "--repo", str(tmp_path), "--json",
                         "--min-free-gb", "0.001"), svc) == 0
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(capsys.readouterr().out)
    Control(svc.state).beat(pid=os.getpid(), cycle=1, interval_s=60)
    code = execute(parse("dispatch", "run", str(plan_file), "--apply",
                         "--policy", allowing(tmp_path, "dispatch")), svc)
    return code, svc, capsys.readouterr()


def started(svc) -> list[str]:
    return [c[0] for c in svc.launch_sink.calls]


@pytest.mark.parametrize("mode", REFUSING)
def test_dispatch_starts_nothing(tmp_path, home, capsys, mode):
    with stop_plane(home, mode):
        code, svc, shown = dispatch(tmp_path, capsys)
    assert code != 0 and "STOP gate" in shown.err
    assert started(svc) == [] and svc.worktree_sink.created == {}


def test_dispatch_with_the_gate_off_launches_without_asking(tmp_path, home, capsys):
    with stop_plane(home, "stopped", setting="off") as plane:
        code, svc, shown = dispatch(tmp_path, capsys)
    assert code == 0, shown.err
    assert started(svc) == ["create_tab", "start_agent", "send_prompt"] * 2 and plane.requests == []


def test_dispatch_stops_after_the_current_agent(tmp_path, home, capsys):
    with stop_plane(home) as plane:
        plane.after = (2, "stopped")  # the plan check and the first agent see STOP released
        code, svc, shown = dispatch(tmp_path, capsys)
    assert code != 0 and "engaged" in shown.err
    assert "launched: " in shown.err and "--only" in shown.err
    assert started(svc) == ["create_tab", "start_agent", "send_prompt"]


def run_apply(tmp_path: Path, capsys, panes=("w1:p1",)):
    fleet = MemoryFleet()
    screen, idle = (FIX / GIT_STATUS).read_text(), (FIX / "claude_idle.txt").read_text()
    for pane in panes:
        fleet.add(make_pane(pane), screen, screen, after_keys=idle)
    svc = services(tmp_path, fleet)
    code = execute(parse("run", "--once", "--apply", "--json", "--human-probe", "0"), svc)
    return code, fleet, capsys.readouterr()


@pytest.mark.parametrize("mode", REFUSING)
def test_run_apply_sends_no_keys(tmp_path, home, capsys, mode):
    with stop_plane(home, mode):
        code, fleet, shown = run_apply(tmp_path, capsys)
    assert fleet.sent == [] and code != 0
    assert '"result": "stopped"' in shown.out and "STOP gate" in shown.err


def test_run_apply_with_the_gate_off_is_unchanged(tmp_path, home, capsys):
    with stop_plane(home, "stopped", setting="off") as plane:
        code, fleet, _ = run_apply(tmp_path, capsys)
    assert code == 0 and fleet.sent == [("local/w1:p1", ("enter",))] and plane.requests == []


def test_run_apply_stops_before_the_next_pane(tmp_path, home, capsys):
    with stop_plane(home) as plane:
        plane.after = (1, "stopped")
        code, fleet, _ = run_apply(tmp_path, capsys, panes=("w1:p1", "w1:p2"))
    assert code != 0 and fleet.sent == [("local/w1:p1", ("enter",))]


def restart(tmp_path: Path, home: Path):
    one = plan_for(PromptKind.WORKING_STALLED)
    two = plan_for(PromptKind.WORKING_STALLED)
    second = replace(two.panes[0], pane="local/w1:p2", pane_id="w1:p2")
    plan = replace(one, panes=(one.panes[0], second))
    sink = MemoryLaunchSink()
    out = run_restart_plan(plan, policy_with(True), sink, AuditLog(tmp_path / "a.jsonl"), apply=True, gate=Gate(),
                           human_check=lambda key: None, durability_now=lambda key: SAFE,
                           live_kind=lambda key: PromptKind.WORKING_STALLED, live_harness=lambda key: "pi",
                           stop=StopGate("supervisor-restart", home))
    return out, sink


@pytest.mark.parametrize("mode", REFUSING)
def test_restart_sends_nothing(tmp_path, home, mode):
    with stop_plane(home, mode):
        out, sink = restart(tmp_path, home)
    assert not out.applied and "STOP gate" in out.refusal and sink.calls == []


def test_restart_stops_after_the_current_pane(tmp_path, home):
    with stop_plane(home) as plane:
        plane.after = (2, "stopped")
        out, sink = restart(tmp_path, home)
    assert "STOP gate" in out.refusal and [c[2] for c in sink.calls] == ["w1:p1"]


@pytest.mark.parametrize("mode", REFUSING)
def test_restart_run_command_refuses(tmp_path, home, capsys, mode):
    svc = services(tmp_path)
    plan_file = tmp_path / "plan.json"
    import json
    plan_file.write_text(json.dumps(plan_for(PromptKind.WORKING_STALLED).to_dict()))
    Control(svc.state).beat(pid=os.getpid(), cycle=1, interval_s=60)
    with stop_plane(home, mode):
        code = execute(parse("restart", "run", str(plan_file), "--apply", "--human-probe", "0",
                             "--policy", allowing(tmp_path, "restart")), svc)
    assert code != 0 and "STOP gate" in capsys.readouterr().err and svc.launch_sink.calls == []


def test_a_dry_run_asks_nothing(tmp_path, home, capsys):
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1"), (FIX / GIT_STATUS).read_text())
    with stop_plane(home, "stopped") as plane:
        assert execute(parse("run", "--once", "--human-probe", "0"), services(tmp_path, fleet)) == 0
    assert plane.requests == []
