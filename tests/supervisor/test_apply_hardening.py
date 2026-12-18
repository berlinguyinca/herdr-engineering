"""Review-driven hardening of the apply paths: local-only, plan-only restart rungs, per-item gates, cooldowns, goal and
model validation, redaction, fail-closed limit files and the ssh argument boundary. Real files and real subprocesses."""

from __future__ import annotations

import argparse
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import (
    Services,
    _goal_text,
    _machine_list,
    _machine_name,
    execute,
    register,
)
from herdr_engineering.supervisor.control import Control, SendGate
from herdr_engineering.supervisor.dispatch import (
    DispatchError,
    LimitViolation,
    RoutingViolation,
    run_plan,
    validate_plan,
)
from herdr_engineering.supervisor.limits import ALL_PANES, LimitGuard
from herdr_engineering.supervisor.models import PromptKind
from herdr_engineering.supervisor.permsync import SshSource
from herdr_engineering.supervisor.placement import ShellProbeRunner
from herdr_engineering.supervisor.policy import Limits
from herdr_engineering.supervisor.restart import RestartPlan, run_restart_plan
from tests.supervisor.memory_fleet import MemoryFleet
from tests.supervisor.memory_launch import MemoryLaunchSink, MemoryWorktreeSink
from tests.supervisor.test_dispatch import POLICY, Gate, cap, plan, policy_with
from tests.supervisor.test_restart import apply as apply_restart
from tests.supervisor.test_restart import finding, plan_for
from tests.supervisor.test_restart import policy_with as restart_policy


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def run(p, tmp_path, *, gate=None, limits=None, apply=True, sink=None):
    sink = sink or MemoryLaunchSink()
    audit = AuditLog(tmp_path / "a.jsonl")
    out = run_plan(p, policy_with(True), sink, audit, apply=apply, worktrees=MemoryWorktreeSink(), gate=gate or Gate(),
                   limits=limits)
    return out, sink, audit


# --- restart: only SEND_RESUME runs, only on local panes, once per cooldown -----------------------------------------------

@pytest.mark.parametrize("kind", [PromptKind.STREAM_ENDED_LOOP, PromptKind.REDRAW_GARBLED])
def test_every_rung_but_send_resume_is_plan_only(tmp_path: Path, kind) -> None:
    out, sink, audit = apply_restart(plan_for(kind), tmp_path)
    assert sink.calls == [] and not out.actions and audit.read()[-1]["event"] == "restart_refused"


def test_a_remote_pane_is_never_restarted_under_apply(tmp_path: Path) -> None:
    good = plan_for(PromptKind.WORKING_STALLED)
    item = replace(good.panes[0], machine="beast", pane=f"beast/{good.panes[0].pane_id}")
    out, sink, audit = apply_restart(RestartPlan((item,)), tmp_path)
    assert sink.calls == [] and "local" in out.skipped[0][1] and audit.read()[-1]["event"] == "restart_refused"


def test_a_second_restart_inside_the_cooldown_is_skipped_and_the_first_is_recorded(tmp_path: Path) -> None:
    clock = Clock()
    limits = LimitGuard(tmp_path / "limits.json", Limits(), clock)
    plan = plan_for(PromptKind.WORKING_STALLED)
    kinds = {p.pane: PromptKind(p.kind) for p in plan.panes}

    def go():
        sink = MemoryLaunchSink()
        out = run_restart_plan(plan, restart_policy(True), sink, AuditLog(tmp_path / "a.jsonl"), apply=True, gate=Gate(),
                               human_check=lambda k: None, durability_now=lambda k: plan.panes[0].durable and None,
                               live_kind=lambda k: kinds.get(k), live_harness=lambda k: plan.panes[0].harness,
                               limits=limits)
        return out, sink

    first, sink1 = go()
    assert [c[0] for c in sink1.calls] == ["send_resume"] and first.actions
    clock.now += 60
    second, sink2 = go()
    assert sink2.calls == [] and "cooldown" in second.skipped[0][1]
    clock.now += restart_policy(True).restart.cooldown_s + 1
    _, sink3 = go()
    assert [c[0] for c in sink3.calls] == ["send_resume"]


def test_a_pause_after_the_first_pane_stops_the_restart_loop(tmp_path: Path) -> None:
    class PauseAfterOne:
        def __init__(self) -> None:
            self.calls = 0

        def refusal(self) -> str | None:
            self.calls += 1
            return None if self.calls <= 2 else "supervisor is paused: stop"

    base = plan_for(PromptKind.WORKING_STALLED).panes[0]
    second = replace(base, pane="local/w1:p2", pane_id="w1:p2")
    two = RestartPlan((base, second))
    kinds = {base.pane: PromptKind(base.kind), second.pane: PromptKind(second.kind)}
    sink = MemoryLaunchSink()
    out = run_restart_plan(two, restart_policy(True), sink, AuditLog(tmp_path / "a.jsonl"), apply=True,
                           gate=PauseAfterOne(), human_check=lambda k: None, durability_now=lambda k: None,
                           live_kind=lambda k: kinds.get(k), live_harness=lambda k: base.harness)
    assert len(sink.calls) == 1 and "paused" in (out.refusal or "")


# --- dispatch: local only, absolute repo, per-item gate, limits, idempotency ----------------------------------------------

def test_apply_refuses_a_plan_that_uses_a_remote_machine(tmp_path: Path) -> None:
    out, sink, _ = run(plan([cap("beast")]), tmp_path)
    assert out.applied is False and "local machine" in (out.refusal or "") and sink.calls == []


def test_apply_refuses_a_repo_that_is_not_an_absolute_path(tmp_path: Path) -> None:
    p = replace(plan([cap("local")]), repo="owner/name")
    out, sink, _ = run(p, tmp_path)
    assert "absolute path" in (out.refusal or "") and sink.calls == []


def test_a_pause_between_items_stops_the_launch_loop_and_is_reported(tmp_path: Path) -> None:
    class PauseAfterFirstItem:
        def __init__(self) -> None:
            self.calls = 0

        def refusal(self) -> str | None:
            self.calls += 1
            return None if self.calls <= 2 else "supervisor is paused: stop"

    out, sink, _ = run(plan([cap("local")]), tmp_path, gate=PauseAfterFirstItem())
    assert out.refusal is not None and "paused" in out.refusal
    assert len([c for c in sink.calls if c[0] == "create_tab"]) == 1 and len(out.launched) == 1


def test_each_launch_is_recorded_in_the_limit_guard_and_replaying_the_plan_is_refused(tmp_path: Path) -> None:
    limits = LimitGuard(tmp_path / "limits.json", Limits(), Clock())
    p = plan([cap("local")])
    first, sink, audit = run(p, tmp_path, limits=limits)
    assert first.applied and first.launched
    assert (tmp_path / "limits.json").is_file()
    again, sink2, _ = run(p, tmp_path, limits=limits)
    assert sink2.calls == [] and "already launched" in (again.refusal or "")
    assert any(r["event"] == "dispatch_launch" and "plan_hash" in r for r in audit.read())


def test_the_per_pane_hourly_cap_refuses_a_second_launch_on_the_same_machine(tmp_path: Path) -> None:
    limits = LimitGuard(tmp_path / "limits.json", Limits(per_pane_per_hour=1), Clock())
    p = plan([cap("local")])
    run(p, tmp_path, limits=limits)
    out, sink, _ = run(plan([cap("local")], goal="a different goal"), tmp_path, limits=limits)
    assert sink.calls == [] and out.refusal is not None


# --- goal and model validation ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("goal", ["", "two\nlines", "tick `id`", "sub $(id)", "x" * 501, "bell\x07", " padded "])
def test_a_bad_goal_is_refused_by_the_plan_validator(goal: str) -> None:
    with pytest.raises(LimitViolation):
        validate_plan(replace(plan(), goal=goal), POLICY)


@pytest.mark.parametrize("model", ["fable", "Opus-4", "claude-opus-5", "FABLE"])
def test_a_define_step_may_not_use_opus_or_fable_models(model: str) -> None:
    p = plan()
    steps = tuple(replace(s, model=model) if s.command.value == "/autospec-define" else s for s in p.steps)
    with pytest.raises(RoutingViolation):
        validate_plan(replace(p, steps=steps), POLICY)


def test_a_define_step_must_use_the_policy_define_model() -> None:
    p = plan()
    steps = tuple(replace(s, model="haiku") if s.command.value == "/autospec-define" else s for s in p.steps)
    with pytest.raises(LimitViolation, match="define_model"):
        validate_plan(replace(p, steps=steps), POLICY)


def test_goal_files_are_read_only_inside_cwd_and_never_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    ok = tmp_path / "goal.txt"
    ok.write_text("ship\nthe   thing\n")
    assert _goal_text(str(ok)) == "ship the thing"
    outside = Path(__file__)  # a real file outside the cwd tree
    with pytest.raises(DispatchError, match="refusing to read"):
        _goal_text(str(outside))
    secret = tmp_path / ".ssh" / "id_rsa"
    secret.parent.mkdir()
    secret.write_text("PRIVATE")
    with pytest.raises(DispatchError, match="refusing to read"):
        _goal_text(str(secret))
    big = tmp_path / "big.txt"
    big.write_text("a " * 10_000)
    with pytest.raises(DispatchError, match="larger"):
        _goal_text(str(big))
    assert _goal_text("just text") == "just text"


# --- audit redaction -----------------------------------------------------------------------------------------------------

def test_audit_events_are_redacted_before_they_are_written(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "a.jsonl")
    audit.record_event("dispatch_plan", goal="use token ghp_" + "a" * 36 + " please", plan={"x": ["sk-" + "b" * 40]})
    text = (tmp_path / "a.jsonl").read_text()
    assert "ghp_" + "a" * 36 not in text and "sk-" + "b" * 40 not in text


# --- limits and heartbeat fail closed --------------------------------------------------------------------------------------

def test_a_corrupt_limits_file_reads_as_an_open_breaker_and_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "limits.json"
    path.write_text("{not json")
    guard = LimitGuard(path, Limits(), Clock())
    assert [b.pane for b in guard.open_breakers()] == [ALL_PANES]
    assert guard.check(finding(PromptKind.WORKING_STALLED)) is not None
    guard.record_action("local/w1:p1", "dispatch")
    assert path.read_text() == "{not json"


def test_a_missing_limits_file_is_empty_not_corrupt(tmp_path: Path) -> None:
    assert LimitGuard(tmp_path / "none.json", Limits(), Clock()).open_breakers() == []


def test_a_heartbeat_from_a_dry_run_does_not_open_the_send_gate(tmp_path: Path) -> None:
    clock = Clock()
    control = Control(tmp_path, clock)
    control.beat(pid=os.getpid(), cycle=1, interval_s=60.0, apply=False)
    assert "dry run" in (SendGate(control, 180.0).refusal() or "")
    control.beat(pid=os.getpid(), cycle=2, interval_s=60.0, apply=True)
    assert SendGate(control, 180.0).refusal() is None


# --- the ssh boundary ----------------------------------------------------------------------------------------------------

def _recording_ssh(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "ssh-args.txt"
    script = tmp_path / "bin" / "ssh"
    script.parent.mkdir()
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\nprintf "##end\\n"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def test_the_probe_runner_puts_double_dash_before_the_host(tmp_path: Path) -> None:
    script, log = _recording_ssh(tmp_path)
    ShellProbeRunner({}, ssh_bin=str(script)).run("-oProxyCommand=evil")
    args = log.read_text().split()
    assert args[args.index("--") + 1] == "-oProxyCommand=evil"


def test_permsync_ssh_puts_double_dash_before_the_host(tmp_path: Path, monkeypatch) -> None:
    script, log = _recording_ssh(tmp_path)
    monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
    SshSource("-oProxyCommand=evil").read(".claude/settings.json")
    args = log.read_text().split()
    assert args[args.index("--") + 1] == "-oProxyCommand=evil"


@pytest.mark.parametrize("bad", ["-oProxyCommand=x", "a b", "a;b", "", "a\nb"])
def test_machine_names_are_validated_at_the_cli_boundary(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        _machine_name(bad)


def test_the_machines_list_validates_each_name_and_accepts_plain_ones() -> None:
    assert _machine_list("beast,bender.lab") == "beast,bender.lab"
    with pytest.raises(argparse.ArgumentTypeError):
        _machine_list("beast,-oX")


def test_the_parser_rejects_a_dash_machine(tmp_path: Path, capsys) -> None:
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    with pytest.raises(SystemExit):
        parser.parse_args(["supervisor", "scan", "--machine=-oX"])
    assert Services is not None and execute is not None and MemoryFleet is not None
