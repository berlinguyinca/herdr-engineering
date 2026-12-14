"""Follow-ups from the supervisor v2 review: policy-driven worktree root, fail-closed heartbeat, atomic limits file,
flow-style `rules: []`, replay and orchestrator-cwd handling. Real files, real git."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import _goal_text, execute
from herdr_engineering.supervisor.control import Control
from herdr_engineering.supervisor.dispatch import DispatchError, GitWorktreeSink, run_plan
from herdr_engineering.supervisor.learn import ProposalStore, apply_proposal, build_proposals
from herdr_engineering.supervisor.limits import LimitGuard
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE, Limits, load_policy
from tests.supervisor.memory_launch import MemoryLaunchSink, MemoryWorktreeSink
from tests.supervisor.test_apply_hardening import Clock
from tests.supervisor.test_dispatch import Gate, cap, parse, plan, policy_with, services
from tests.supervisor.test_learn import RUFF, _takeovers


def _policy_with_root(tmp_path: Path, root: Path) -> Path:
    file = tmp_path / "policy.yaml"
    file.write_text(DEFAULT_POLICY_FILE.read_text().replace(
        "dispatch:\n  allow_apply: false", f"dispatch:\n  allow_apply: false\n  worktree_root: {root}", 1))
    return file


def _symlinked_root(tmp_path: Path) -> tuple[Path, Path]:
    real = tmp_path / "real-root"
    real.mkdir()
    link = tmp_path / "linked-home"
    link.symlink_to(real)
    return real, link


# --- (1) worktree root comes from the policy and is resolved ------------------------------------------------------------

def test_plan_default_root_is_the_policy_root_resolved_and_the_plan_runs(tmp_path: Path, capsys) -> None:
    real, link = _symlinked_root(tmp_path)
    policy = _policy_with_root(tmp_path, link)
    svc = services(tmp_path, MemoryLaunchSink())
    args = parse("dispatch", "plan", "--goal", "g", "--repo", "/srv/acme-app", "--json", "--min-free-gb", "0.001",
                 "--policy", str(policy))
    assert execute(args, svc) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["orchestrators"][0]["cwd"] == str(real.resolve())
    assert all(s["worktree"].startswith(str(real.resolve())) for s in data["steps"])
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(data))
    assert execute(parse("dispatch", "run", str(plan_file), "--policy", str(policy)), svc) == 0


def test_an_explicit_symlinked_worktrees_root_is_resolved_too(tmp_path: Path, capsys) -> None:
    real, link = _symlinked_root(tmp_path)
    policy = _policy_with_root(tmp_path, real)
    args = parse("dispatch", "plan", "--goal", "g", "--repo", "/srv/acme-app", "--json", "--min-free-gb", "0.001",
                 "--policy", str(policy), "--worktrees-root", str(link))
    assert execute(args, services(tmp_path)) == 0
    assert json.loads(capsys.readouterr().out)["orchestrators"][0]["cwd"] == str(real.resolve())


def test_goal_files_may_live_under_the_policy_worktree_root(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    goal = root / "goal.txt"
    goal.write_text("ship it\n")
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    assert _goal_text(str(goal), str(root)) == "ship it"
    with pytest.raises(DispatchError, match="refusing to read"):
        _goal_text(str(goal), str(tmp_path / "other-root"))


# --- (2) a heartbeat without `apply` fails closed -------------------------------------------------------------------------

def test_a_heartbeat_file_without_the_apply_key_reads_as_a_dry_run(tmp_path: Path) -> None:
    control = Control(tmp_path, Clock())
    control.beat(pid=os.getpid(), cycle=1, interval_s=60.0)
    beat_file = next(p for p in tmp_path.iterdir() if "heartbeat" in p.name or "beat" in p.name)
    raw = json.loads(beat_file.read_text())
    del raw["apply"]
    beat_file.write_text(json.dumps(raw))
    beat = control.heartbeat()
    assert beat is not None and beat.apply is False


# --- (3) the limits file is written atomically -----------------------------------------------------------------------------

def test_the_limits_file_is_replaced_atomically_and_leaves_no_temp_files(tmp_path: Path) -> None:
    path = tmp_path / "limits.json"
    guard = LimitGuard(path, Limits(), Clock())
    guard.record_action("local/w1:p1", "dispatch")
    first = path.stat().st_ino
    guard.record_action("local/w1:p2", "dispatch")
    assert path.stat().st_ino != first  # a new file was renamed over the old one, never truncated in place
    assert sorted(p.name for p in tmp_path.iterdir()) == ["limits.json"]
    assert len(json.loads(path.read_text())["approvals"]) == 2


# --- (4) a flow-style `rules: []` policy ------------------------------------------------------------------------------------

def test_apply_proposal_handles_a_flow_style_empty_rules_list(tmp_path: Path) -> None:
    policy_file = tmp_path / "user-policy.yaml"
    policy_file.write_text("version: 1\nrules: []\n")
    [proposal] = build_proposals(_takeovers(tmp_path, 3, RUFF))
    store = ProposalStore(tmp_path / "state" / "proposals.json")
    store.write([proposal], [])
    apply_proposal(store, proposal.id, policy_file)
    assert [r.id for r in load_policy(policy_file).rules] == [proposal.rule["id"]]


# --- (5) replay message and the orchestrator cwd ---------------------------------------------------------------------------

def _run(p, tmp_path: Path, worktrees: MemoryWorktreeSink, sink: MemoryLaunchSink):
    return run_plan(p, policy_with(True), sink, AuditLog(tmp_path / "a.jsonl"), apply=True, worktrees=worktrees,
                    gate=Gate())


def test_the_replay_refusal_tells_the_operator_to_use_only_after_a_partial_failure(tmp_path: Path) -> None:
    p = plan([cap("local")])
    _run(p, tmp_path, MemoryWorktreeSink(), MemoryLaunchSink())
    again = _run(p, tmp_path, MemoryWorktreeSink(), MemoryLaunchSink())
    assert "--only" in (again.refusal or "") and "same hash" in (again.refusal or "")


def test_the_orchestrator_cwd_is_created_before_any_step_worktree(tmp_path: Path) -> None:
    worktrees = MemoryWorktreeSink()
    out = _run(plan([cap("local")]), tmp_path, worktrees, MemoryLaunchSink())
    assert out.applied and worktrees.ensured == [plan([cap("local")]).orchestrators[0].cwd]


def test_an_uncreatable_orchestrator_cwd_refuses_before_any_worktree_exists(tmp_path: Path) -> None:
    worktrees, sink = MemoryWorktreeSink(), MemoryLaunchSink()
    worktrees.fail_ensure = True
    out = _run(plan([cap("local")]), tmp_path, worktrees, sink)
    assert out.refusal and "orchestrator" in out.refusal and worktrees.created == {} and sink.calls == []


def test_the_git_worktree_sink_creates_a_missing_directory(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b"
    GitWorktreeSink().ensure_dir(str(target))
    assert target.is_dir()
    (tmp_path / "file").write_text("x")
    with pytest.raises(OSError):
        GitWorktreeSink().ensure_dir(str(tmp_path / "file" / "sub"))
