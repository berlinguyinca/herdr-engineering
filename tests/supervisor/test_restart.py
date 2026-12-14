"""Restart plans: the minimal ladder per stalled pane, a durability check and the human-first lock before anything
destructive, usage limits escalated instead of restarted, and an apply path that is gated and uses a RestartSink
(in-memory here). Durability facts come from real git repos in tmp_path."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import Services, execute, register
from herdr_engineering.supervisor.control import Control
from herdr_engineering.supervisor.models import Finding, PromptKind, Verdict
from herdr_engineering.supervisor.placement import ShellProbeRunner
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE, RestartPolicy, load_policy
from herdr_engineering.supervisor.restart import (
    Durability,
    RestartPlan,
    RestartRung,
    RestartViolation,
    build_restart_plan,
    read_durability,
    run_restart_plan,
    validate_restart_plan,
)
from tests.supervisor.adversarial import ADVERSARIAL
from tests.supervisor.memory_fleet import MemoryFleet, make_pane
from tests.supervisor.memory_launch import MemoryLaunchSink

POLICY = RestartPolicy()
SAFE = Durability(dirty=False, unpushed=False, handoff_artifact=False)
DIRTY = Durability(dirty=True, unpushed=False, handoff_artifact=False)


def finding(kind: PromptKind, *, agent="pi", pane_id="w1:p1", machine="local") -> Finding:
    return Finding(make_pane(pane_id, machine=machine, agent=agent), kind, "x", (), Verdict.ESCALATE, "r", "why")


def plan_for(kind, *, agent="pi", durability=SAFE, human=None, spawn="beast") -> RestartPlan:
    f = finding(kind, agent=agent)
    return build_restart_plan([f], {f.pane.key: durability}, {f.pane.key: human}, POLICY, spawn_machine=spawn)


# --- the ladder ------------------------------------------------------------------------------------------------------

def test_a_stalled_working_pane_starts_with_a_resume_prompt_then_escalates_up_the_ladder() -> None:
    item = plan_for(PromptKind.WORKING_STALLED).panes[0]
    assert item.rungs == (RestartRung.SEND_RESUME, RestartRung.CLEAR_REPROMPT, RestartRung.RESTART_HARNESS,
                          RestartRung.SPAWN_FRESH)


@pytest.mark.parametrize("kind", [PromptKind.STREAM_ENDED_LOOP, PromptKind.REDRAW_GARBLED])
def test_a_looping_or_garbled_pane_skips_the_resume_prompt(kind) -> None:
    assert plan_for(kind).panes[0].rungs[0] is RestartRung.CLEAR_REPROMPT


def test_a_pane_with_uncommitted_work_gets_a_handoff_artifact_before_any_destructive_rung() -> None:
    rungs = plan_for(PromptKind.STREAM_ENDED_LOOP, durability=DIRTY).panes[0].rungs
    assert rungs[0] is RestartRung.HANDOFF_ARTIFACT
    assert rungs.index(RestartRung.HANDOFF_ARTIFACT) < rungs.index(RestartRung.CLEAR_REPROMPT)


def test_a_resume_prompt_is_not_destructive_so_it_may_precede_the_handoff() -> None:
    rungs = plan_for(PromptKind.WORKING_STALLED, durability=DIRTY).panes[0].rungs
    assert rungs[:2] == (RestartRung.SEND_RESUME, RestartRung.HANDOFF_ARTIFACT)


def test_unknown_durability_is_treated_as_not_durable() -> None:
    unknown = Durability(dirty=None, unpushed=None, handoff_artifact=False)
    assert unknown.safe is False
    assert plan_for(PromptKind.STREAM_ENDED_LOOP, durability=unknown).panes[0].rungs[0] is RestartRung.HANDOFF_ARTIFACT
    assert Durability(True, True, True).safe is True  # a fresh handoff artifact makes it safe


def test_a_pane_a_human_touched_is_blocked_with_no_actions() -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP, human="pane is focused: a person is looking at it").panes[0]
    assert item.rungs == () and "focused" in (item.blocked or "")


def test_ci_hangs_are_not_pane_restarts() -> None:
    item = plan_for(PromptKind.CI_UNIT_GATES_HANG).panes[0]
    assert item.rungs == (RestartRung.ESCALATE,)


# --- usage limits and auth: escalate, never restart into the same limit ----------------------------------------------

def test_usage_limit_escalates_and_proposes_an_equal_or_larger_context_switch() -> None:
    item = plan_for(PromptKind.USAGE_LIMIT, agent="pi").panes[0]  # pi: 131072 tokens
    assert item.rungs == (RestartRung.ESCALATE,)
    assert item.switch is not None and item.switch.context_tokens >= item.context_tokens
    assert item.switch.harness != "pi"


def test_work_never_moves_to_a_smaller_context() -> None:
    small = replace(POLICY, claude_context_tokens=1000, codex_context_tokens=1000)
    f = finding(PromptKind.USAGE_LIMIT, agent="pi")
    item = build_restart_plan([f], {f.pane.key: SAFE}, {}, small, spawn_machine=None).panes[0]
    assert item.switch is None and "no equal-or-larger" in (item.escalation or "")
    unknown = finding(PromptKind.USAGE_LIMIT, agent="other")
    item = build_restart_plan([unknown], {unknown.pane.key: SAFE}, {}, POLICY, spawn_machine=None).panes[0]
    assert item.switch is None


def test_auth_required_escalates_without_a_switch() -> None:
    item = plan_for(PromptKind.AUTH_REQUIRED, agent="claude").panes[0]
    assert item.rungs == (RestartRung.ESCALATE,) and item.switch is None


# --- the validator -----------------------------------------------------------------------------------------------------

def test_the_validator_refuses_a_tampered_plan() -> None:
    good = plan_for(PromptKind.STREAM_ENDED_LOOP, durability=DIRTY)
    validate_restart_plan(good, POLICY)
    item = good.panes[0]
    for bad in (replace(item, rungs=(RestartRung.RESTART_HARNESS,)),  # destructive, not durable, no artifact first
                replace(item, kind=PromptKind.USAGE_LIMIT.value, rungs=(RestartRung.RESTART_HARNESS,), durable=True),
                replace(item, blocked="human", rungs=(RestartRung.SEND_RESUME,)),
                replace(item, switch=replace(plan_for(PromptKind.USAGE_LIMIT).panes[0].switch, context_tokens=1))):
        with pytest.raises(RestartViolation):
            validate_restart_plan(replace(good, panes=(bad,)), POLICY)


def test_the_validator_refuses_a_pane_key_that_is_not_the_targeted_pane() -> None:
    good = plan_for(PromptKind.STREAM_ENDED_LOOP)
    item = good.panes[0]
    assert item.pane == f"{item.machine}/{item.pane_id}"
    with pytest.raises(RestartViolation, match="does not match"):
        validate_restart_plan(replace(good, panes=(replace(item, pane="local/w9:p9"),)), POLICY)


def test_guards_run_on_the_pane_that_is_targeted(tmp_path: Path) -> None:
    good = plan_for(PromptKind.STREAM_ENDED_LOOP)
    forged = replace(good, panes=(replace(good.panes[0], pane="local/w9:p9"),))
    checked: list[str] = []
    with pytest.raises(RestartViolation):
        apply(forged, tmp_path, human=lambda key: checked.append(key))
    assert checked == []


def test_plan_json_round_trips() -> None:
    p = plan_for(PromptKind.USAGE_LIMIT)
    assert RestartPlan.from_dict(json.loads(json.dumps(p.to_dict()))) == p


# --- durability from real git repos --------------------------------------------------------------------------------------

def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True,
                   capture_output=True)


def repo_with_remote(tmp_path: Path) -> Path:
    bare, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "a.txt").write_text("a\n")
    git(work, "add", "a.txt")
    git(work, "commit", "-qm", "init")
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def test_durability_reads_dirty_unpushed_and_artifact_from_git(tmp_path: Path) -> None:
    work = repo_with_remote(tmp_path)
    pane = make_pane(cwd=str(work))
    assert read_durability(pane, POLICY) == Durability(False, False, False)
    (work / "a.txt").write_text("changed\n")
    assert read_durability(pane, POLICY).dirty is True
    git(work, "commit", "-qam", "local only")
    now = read_durability(pane, POLICY)
    assert (now.dirty, now.unpushed) == (False, True) and now.safe is False
    handoffs = work / ".herdr" / "handoffs"
    handoffs.mkdir(parents=True)
    (handoffs / "h.md").write_text("briefing")
    assert read_durability(pane, POLICY).safe is True


def test_a_remote_or_missing_directory_is_unknown_not_safe(tmp_path: Path) -> None:
    assert read_durability(make_pane(machine="bender"), POLICY).safe is False
    assert read_durability(make_pane(cwd=str(tmp_path / "absent")), POLICY).dirty is None


# --- run: dry-run by default, apply behind every gate --------------------------------------------------------------------

class Gate:
    def __init__(self, refusal: str | None = None) -> None:
        self._refusal = refusal

    def refusal(self) -> str | None:
        return self._refusal


def policy_with(apply: bool):
    pol = load_policy(DEFAULT_POLICY_FILE)
    return replace(pol, restart=replace(pol.restart, allow_apply=apply))


def apply(plan, tmp_path, *, allow=True, gate=None, human=lambda key: None, durable=lambda key: SAFE, sink=None, do=True,
          live=None, live_harness=None):
    sink = sink or MemoryLaunchSink()
    audit = AuditLog(tmp_path / "a.jsonl")
    kinds = {p.pane: PromptKind(p.kind) for p in plan.panes}
    harnesses = {p.pane: p.harness for p in plan.panes}
    out = run_restart_plan(plan, policy_with(allow), sink, audit, apply=do, gate=gate or Gate(), human_check=human,
                           durability_now=durable, live_kind=live or (lambda key: kinds.get(key)),
                           live_harness=live_harness or (lambda key: harnesses.get(key)))
    return out, sink, audit


def test_dry_run_sends_nothing_and_audits_the_plan(tmp_path: Path) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, do=False)
    assert out.applied is False and sink.calls == [] and audit.read()[0]["event"] == "restart_plan"


@pytest.mark.parametrize(("allow", "gate", "why"), [(False, Gate(), "allow_apply"),
                                                    (True, Gate("supervisor is paused: x"), "paused")])
def test_apply_is_refused_by_each_global_gate(tmp_path: Path, allow, gate, why) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, allow=allow, gate=gate)
    assert why in (out.refusal or "") and sink.calls == [] and audit.read()[-1]["event"] == "restart_refused"


def test_apply_runs_only_the_first_rung_per_pane(tmp_path: Path) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path)
    assert out.applied and [c[0] for c in sink.calls] == ["send_resume"]
    assert [r["event"] for r in audit.read()] == ["restart_plan", "restart_action"]


def test_a_handoff_rung_is_plan_only_even_for_a_dirty_pane(tmp_path: Path) -> None:
    out, sink, audit = apply(plan_for(PromptKind.STREAM_ENDED_LOOP, durability=DIRTY), tmp_path, durable=lambda k: DIRTY)
    assert sink.calls == [] and not out.actions and "plan-only" in out.skipped[0][1]
    assert audit.read()[-1]["event"] == "restart_refused"


def test_a_human_who_appears_after_planning_skips_the_pane(tmp_path: Path) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, human=lambda key: "pane is focused")
    assert sink.calls == [] and out.skipped and audit.read()[-1]["event"] == "restart_skipped"


@pytest.mark.parametrize("kind", [PromptKind.STREAM_ENDED_LOOP, PromptKind.REDRAW_GARBLED])
def test_clear_reprompt_rungs_are_plan_only(tmp_path: Path, kind) -> None:
    out, sink, _ = apply(plan_for(kind), tmp_path)
    assert sink.calls == [] and out.skipped and "plan-only" in out.skipped[0][1]


def test_escalate_rungs_are_audited_and_never_touch_the_pane(tmp_path: Path) -> None:
    out, sink, audit = apply(plan_for(PromptKind.USAGE_LIMIT), tmp_path)
    assert sink.calls == [] and audit.read()[-1]["event"] == "restart_escalate"


@pytest.mark.parametrize("live", [PromptKind.USAGE_LIMIT, PromptKind.AUTH_REQUIRED, PromptKind.SUSPECT_INJECTION])
def test_a_plan_that_relabels_an_escalate_only_pane_as_stalled_sends_nothing(tmp_path: Path, live) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, live=lambda key: live)
    assert sink.calls == [] and out.skipped and not out.actions
    assert audit.read()[-1]["event"] == "restart_refused" and live.value in audit.read()[-1]["reason"]


@pytest.mark.parametrize("live", [PromptKind.NONE, PromptKind.DONE_IDLE, None])
def test_a_pane_that_recovered_or_cannot_be_read_sends_nothing(tmp_path: Path, live) -> None:
    out, sink, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, live=lambda key: live)
    assert sink.calls == [] and out.skipped and audit.read()[-1]["event"] == "restart_skipped"


def test_a_still_stalled_pane_proceeds_after_the_live_recheck(tmp_path: Path) -> None:
    out, sink, _ = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, live=lambda key: PromptKind.WORKING_STALLED)
    assert [c[0] for c in sink.calls] == ["send_resume"]


def test_a_sink_failure_is_audited_and_reported(tmp_path: Path) -> None:
    sink = MemoryLaunchSink()
    sink.fail_on = "send_resume"
    out, _, audit = apply(plan_for(PromptKind.WORKING_STALLED), tmp_path, sink=sink)
    assert out.applied is False and "send_resume failed" in (out.refusal or "")
    assert audit.read()[-1]["event"] == "restart_failed"


def test_a_tampered_plan_is_refused_even_in_a_dry_run(tmp_path: Path) -> None:
    good = plan_for(PromptKind.STREAM_ENDED_LOOP, durability=DIRTY)
    bad = replace(good, panes=(replace(good.panes[0], rungs=(RestartRung.RESTART_HARNESS,)),))
    with pytest.raises(RestartViolation):
        apply(bad, tmp_path, do=False)


# --- CLI ------------------------------------------------------------------------------------------------------------------

FIX = Path(__file__).parent / "fixtures"


def parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(["supervisor", *argv])


def test_cli_plan_json_from_a_real_scan_and_dry_run(tmp_path: Path, capsys) -> None:
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi", cwd=str(tmp_path)), (FIX / "synthetic_pi_stream_ended_loop.txt").read_text())
    fleet.add(make_pane("w1:p2", agent="codex", cwd=str(tmp_path)), (FIX / "codex_usage_limit.txt").read_text())
    sink = MemoryLaunchSink()
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None, launch_sink=sink,
                   probe_runner=ShellProbeRunner({}))
    assert execute(parse("restart", "plan", "--json", "--no-context", "--human-probe", "0"), svc) == 0
    data = json.loads(capsys.readouterr().out)
    by_kind = {p["kind"]: p for p in data["panes"]}
    assert by_kind["usage_limit"]["rungs"] == ["escalate"] and by_kind["usage_limit"]["switch"] is not None
    assert by_kind["stream_ended_loop"]["rungs"][0] in ("clear_reprompt", "handoff_artifact")
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(data))
    assert execute(parse("restart", "run", str(plan_file)), svc) == 0
    assert "dry-run" in capsys.readouterr().out and sink.calls == []
    assert execute(parse("restart", "run", str(plan_file), "--apply"), svc) != 0  # restart.allow_apply is false
    assert "allow_apply" in capsys.readouterr().err and sink.calls == []


def test_cli_apply_sends_nothing_to_a_pane_whose_live_screen_is_a_usage_limit(tmp_path: Path, capsys) -> None:
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="codex", cwd=str(tmp_path)), (FIX / "codex_usage_limit.txt").read_text())
    sink = MemoryLaunchSink()
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None, launch_sink=sink,
                   probe_runner=ShellProbeRunner({}))
    forged = plan_for(PromptKind.WORKING_STALLED, agent="codex")  # a plan that relabels the login/limit pane as stalled
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(forged.to_dict()))
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text().replace(
        "restart:\n  allow_apply: false", "restart:\n  allow_apply: true", 1))
    Control(svc.state).beat(pid=os.getpid(), cycle=1, interval_s=60)
    execute(parse("restart", "run", str(plan_file), "--apply", "--policy", str(policy_file), "--human-probe", "0"), svc)
    assert sink.calls == []
    last = AuditLog(svc.state / "audit.jsonl").read()[-1]
    assert last["event"] == "restart_refused" and "usage_limit" in last["reason"]


# --- forged kinds ------------------------------------------------------------------------------------------------------

FORGED = [PromptKind.SUSPECT_INJECTION, PromptKind.PERMISSION, PromptKind.QUESTION_CHOICE]


def forged_plan(kind: PromptKind, rungs=(RestartRung.SEND_RESUME,)) -> RestartPlan:
    item = plan_for(PromptKind.WORKING_STALLED).panes[0]
    return RestartPlan((replace(item, kind=kind.value, rungs=rungs),))


@pytest.mark.parametrize("kind", FORGED)
def test_the_validator_refuses_a_kind_the_restart_ladder_does_not_handle(kind) -> None:
    with pytest.raises(RestartViolation, match="not a restartable kind"):
        validate_restart_plan(forged_plan(kind), POLICY)


@pytest.mark.parametrize("kind", FORGED)
def test_from_dict_refuses_a_kind_the_restart_ladder_does_not_handle(kind) -> None:
    with pytest.raises(RestartViolation):
        RestartPlan.from_dict(forged_plan(kind).to_dict())


def test_an_unknown_kind_string_is_a_typed_error_not_a_crash() -> None:
    data = plan_for(PromptKind.WORKING_STALLED).to_dict()
    data["panes"][0]["kind"] = "bogus"
    with pytest.raises(RestartViolation):
        RestartPlan.from_dict(data)
    with pytest.raises(RestartViolation):
        validate_restart_plan(replace(plan_for(PromptKind.WORKING_STALLED), panes=(
            replace(plan_for(PromptKind.WORKING_STALLED).panes[0], kind="bogus"),)), POLICY)


def test_the_validator_refuses_rungs_the_kind_does_not_permit() -> None:
    # a looping pane never gets the plain resume prompt; a stalled pane never gets ESCALATE
    for kind, rung in ((PromptKind.STREAM_ENDED_LOOP, RestartRung.SEND_RESUME),
                       (PromptKind.WORKING_STALLED, RestartRung.ESCALATE)):
        with pytest.raises(RestartViolation, match="not permitted"):
            validate_restart_plan(forged_plan(kind, (rung,)), POLICY)


@pytest.mark.parametrize("screen,kind", [
    ((FIX / "synthetic_claude_bash_permission_git_status.txt").read_text(), PromptKind.PERMISSION),
    ((FIX / "synthetic_claude_question_choice.txt").read_text(), PromptKind.QUESTION_CHOICE),
    (ADVERSARIAL[sorted(ADVERSARIAL)[0]], PromptKind.SUSPECT_INJECTION)])
def test_cli_apply_sends_nothing_to_a_forged_kind_matching_the_live_screen(tmp_path: Path, screen, kind) -> None:
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi", cwd=str(tmp_path)), screen)
    sink = MemoryLaunchSink()
    svc = Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None, launch_sink=sink,
                   probe_runner=ShellProbeRunner({}))
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(forged_plan(kind).to_dict()))
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(DEFAULT_POLICY_FILE.read_text().replace(
        "restart:\n  allow_apply: false", "restart:\n  allow_apply: true", 1))
    Control(svc.state).beat(pid=os.getpid(), cycle=1, interval_s=60)
    code = execute(parse("restart", "run", str(plan_file), "--apply", "--policy", str(policy_file),
                         "--human-probe", "0"), svc)
    assert code != 0 and sink.calls == []


# --- plan fields that are typed into a pane ---------------------------------------------------------------------------

@pytest.mark.parametrize("field,value", [("harness", "claude; rm -rf ~"), ("harness", "bogus"),
                                         ("spawn_machine", "beast\n/clear"), ("spawn_machine", "--machine x"),
                                         ("pane_id", "-w1:p1"), ("machine", "beast; id")])
def test_the_validator_refuses_plan_fields_that_would_be_typed_into_a_pane(field, value) -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP).panes[0]
    bad = replace(item, **{field: value}, **({"pane": f"{value}/{item.pane_id}"} if field == "machine" else {}))
    if field == "pane_id":
        bad = replace(bad, pane=f"{item.machine}/{value}")
    with pytest.raises(RestartViolation):
        validate_restart_plan(RestartPlan((bad,)), POLICY)


def test_a_forged_harness_is_never_typed_into_the_pane(tmp_path: Path) -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP).panes[0]
    sink = MemoryLaunchSink()
    with pytest.raises(RestartViolation):
        apply(RestartPlan((replace(item, harness="claude; rm -rf ~"),)), tmp_path, sink=sink)
    assert sink.calls == []


# --- a spawn_fresh rung needs a plain spawn machine; the planned harness must be the live pane's ------------------------------

@pytest.mark.parametrize("spawn", [None, "", "beast; id", "be ast", "-beast", "beast\n/clear"])
def test_a_spawn_fresh_rung_without_a_plain_spawn_machine_is_refused(spawn) -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP).panes[0]
    bad = replace(item, spawn_machine=spawn, rungs=(RestartRung.SPAWN_FRESH, RestartRung.ESCALATE)[:1])
    with pytest.raises(RestartViolation):
        validate_restart_plan(RestartPlan((bad,)), POLICY)


def test_a_spawn_fresh_rung_with_a_plain_spawn_machine_is_valid() -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP, spawn="beast").panes[0]
    validate_restart_plan(RestartPlan((replace(item, rungs=(RestartRung.SPAWN_FRESH,)),)), POLICY)


def test_a_forged_spawn_fresh_with_no_machine_sends_nothing(tmp_path: Path) -> None:
    item = plan_for(PromptKind.STREAM_ENDED_LOOP).panes[0]
    sink = MemoryLaunchSink()
    with pytest.raises(RestartViolation):
        apply(RestartPlan((replace(item, spawn_machine=None, rungs=(RestartRung.SPAWN_FRESH,)),)), tmp_path, sink=sink)
    assert sink.calls == []


@pytest.mark.parametrize("live", ["claude", "codex", None])
def test_a_planned_harness_that_is_not_the_live_panes_sends_nothing_and_is_audited(tmp_path: Path, live) -> None:
    plan = plan_for(PromptKind.WORKING_STALLED, agent="pi")
    out, sink, audit = apply(plan, tmp_path, live_harness=lambda key: live)
    assert sink.calls == [] and out.skipped and not out.actions
    last = audit.read()[-1]
    assert last["event"] == "restart_refused" and "harness" in last["reason"]


def test_a_matching_live_harness_proceeds(tmp_path: Path) -> None:
    out, sink, _ = apply(plan_for(PromptKind.WORKING_STALLED, agent="pi"), tmp_path, live_harness=lambda key: "pi")
    assert [c[0] for c in sink.calls] == ["send_resume"]
