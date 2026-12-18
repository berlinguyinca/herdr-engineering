"""Blast-radius caps and the circuit breaker, persisted in real state files."""

import json
from pathlib import Path

import pytest

from herdr_engineering.attention import AttentionCenter
from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.act import ActResult, act
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.limits import LimitGuard
from herdr_engineering.supervisor.models import Finding, Verdict
from herdr_engineering.supervisor.policy import (
    DEFAULT_POLICY_FILE,
    Limits,
    PolicyError,
    load_policy,
    parse_policy,
)
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
PROMPT = (FIX / "synthetic_claude_bash_permission_git_status.txt").read_text()
IDLE = (FIX / "claude_idle.txt").read_text()
RULES = "version: 1\nrules: []\n"


class Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


def approve(pane, screen=PROMPT):
    c = classify(screen, pane.harness)
    return Finding(pane, c.kind, c.excerpt, c.proposed_keys, Verdict.APPROVE, "r1", "why", c.action)


def other_prompt(n: int) -> str:
    return PROMPT.replace("git status", f"git log -n {n}")


def test_defaults_are_the_safe_numbers():
    assert load_policy(DEFAULT_POLICY_FILE).limits == Limits()
    assert Limits() == Limits(per_pane_per_hour=20, global_per_hour=100, breaker_threshold=3,
                              breaker_window_s=3600.0)
    assert parse_policy(RULES).limits == Limits()


def test_limits_are_read_from_the_policy_file():
    policy = parse_policy(RULES + "limits:\n  per_pane_per_hour: 5\n  global_per_hour: 9\n"
                          "  breaker_threshold: 2\n  breaker_window_s: 600\n")
    assert policy.limits == Limits(5, 9, 2, 600.0)


@pytest.mark.parametrize("bad", ["limits: {per_pane_per_hour: 0}", "limits: {global_per_hour: -1}",
                                 "limits: {breaker_threshold: x}", "limits: {nope: 1}", "limits: [1]",
                                 "limits: {per_pane_per_hour: 2.5}", "limits: {breaker_threshold: 0.5}",
                                 "limits: {global_per_hour: 2.0}"])
def test_bad_limits_are_a_policy_error(bad):
    with pytest.raises(PolicyError):
        parse_policy(RULES + bad + "\n")


def guard(tmp_path, clock, **kw):
    return LimitGuard(tmp_path / "limits.json", Limits(**kw), clock)


def test_per_pane_cap_counts_the_last_hour_only(tmp_path):
    clock = Clock()
    g = guard(tmp_path, clock, per_pane_per_hour=2, breaker_threshold=99)
    pane = make_pane()
    for n in range(2):
        assert g.check(approve(pane, other_prompt(n))) is None
        g.record(approve(pane, other_prompt(n)))
    refusal = g.check(approve(pane, other_prompt(9)))
    assert refusal and "per-pane cap" in refusal.reason and not refusal.breaker
    assert g.check(approve(make_pane("w2:p1"), other_prompt(9))) is None  # another pane is unaffected
    clock.now += 3601
    assert LimitGuard(tmp_path / "limits.json", Limits(per_pane_per_hour=2, breaker_threshold=99), clock) \
        .check(approve(pane, other_prompt(9))) is None  # a new process, an hour later


def test_global_cap_spans_panes(tmp_path):
    g = guard(tmp_path, Clock(), global_per_hour=3, breaker_threshold=99)
    for i in range(3):
        f = approve(make_pane(f"w{i}:p1"), other_prompt(i))
        assert g.check(f) is None
        g.record(f)
    refusal = g.check(approve(make_pane("w9:p1"), other_prompt(9)))
    assert refusal and "global cap" in refusal.reason


def test_same_prompt_approved_three_times_opens_the_breaker_and_it_persists(tmp_path):
    clock = Clock()
    g = guard(tmp_path, clock)
    pane = make_pane()
    f = approve(pane)
    for _ in range(3):
        assert g.check(f) is None
        g.record(f)
        clock.now += 5
    refusal = g.check(f)
    assert refusal and refusal.breaker and "circuit breaker" in refusal.reason
    again = guard(tmp_path, clock)  # a restart keeps it open
    assert [b.pane for b in again.open_breakers()] == [pane.key]
    assert again.check(approve(pane, other_prompt(1))).breaker  # open for the pane, whatever the prompt
    assert guard(tmp_path, clock).check(approve(make_pane("w2:p1"))) is None  # other panes keep working


def test_the_breaker_window_forgets_old_approvals(tmp_path):
    clock = Clock()
    g = guard(tmp_path, clock, breaker_window_s=60)
    f = approve(make_pane())
    for _ in range(2):
        g.record(f)
    clock.now += 61
    g.record(f)
    assert g.check(f) is None


def test_reset_clears_one_breaker_and_its_history(tmp_path):
    g = guard(tmp_path, Clock())
    a, b = approve(make_pane("w1:p1")), approve(make_pane("w2:p1"))
    for f in (a, b):
        for _ in range(3):
            g.record(f)
        assert g.check(f).breaker
    assert g.reset("local/w1:p1") is True and g.reset("local/w1:p1") is False
    assert g.check(a) is None  # history cleared, not re-tripped at once
    assert g.check(b).breaker
    assert [x.pane for x in g.open_breakers()] == ["local/w2:p1"]


def run_act(tmp_path, g, attention=None):
    pane = make_pane()
    fleet = MemoryFleet()
    fleet.add(pane, PROMPT, after_keys=IDLE)
    out = act(approve(pane), apply=True, screens=fleet, sink=fleet, audit=AuditLog(tmp_path / "audit.jsonl"),
              attention=attention, settle_s=0, attempts=1, limits=g)
    return out, fleet


def test_act_records_sends_then_escalates_when_the_breaker_opens(tmp_path):
    g = guard(tmp_path, Clock())
    for _ in range(3):
        out, fleet = run_act(tmp_path, g)
        assert out.result is ActResult.SENT_VERIFIED and len(fleet.sent) == 1
    attention = AttentionCenter()
    out, fleet = run_act(tmp_path, g, attention)
    assert out.result is ActResult.BREAKER_OPEN and fleet.sent == []
    [item] = attention.open_items()
    assert "needs a human" in item.title
    assert AuditLog(tmp_path / "audit.jsonl").read()[-1]["result"] == "breaker_open"


def test_act_refuses_past_the_cap_and_audits_it(tmp_path):
    g = guard(tmp_path, Clock(), per_pane_per_hour=1, breaker_threshold=99)
    run_act(tmp_path, g)
    out, fleet = run_act(tmp_path, g)
    assert out.result is ActResult.RATE_LIMITED and "per-pane cap" in out.detail and fleet.sent == []
    assert AuditLog(tmp_path / "audit.jsonl").read()[-1]["result"] == "rate_limited"


def cli(argv, fleet, tmp_path, capsys):
    args = _build_parser().parse_args(["supervisor", *argv])
    code = execute(args, Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None))
    return code, capsys.readouterr().out


def test_status_lists_open_breakers_and_reset_closes_them(tmp_path, capsys):
    state = tmp_path / "state"
    g = LimitGuard(state / "limits.json", Limits(), Clock())
    f = approve(make_pane())
    for _ in range(3):
        g.record(f)
    assert g.check(f).breaker
    fleet = MemoryFleet()
    _, out = cli(["status", "--json"], fleet, tmp_path, capsys)
    assert [b["pane"] for b in json.loads(out)["breakers"]] == ["local/w1:p1"]
    _, out = cli(["status"], fleet, tmp_path, capsys)
    assert "breaker open: local/w1:p1" in out
    code, out = cli(["breaker", "reset", "w1:p1"], fleet, tmp_path, capsys)  # bare pane id means local
    assert code == 0 and "reset" in out
    _, out = cli(["status", "--json"], fleet, tmp_path, capsys)
    assert json.loads(out)["breakers"] == []
    code, out = cli(["breaker", "reset", "w1:p1"], fleet, tmp_path, capsys)
    assert code == 1 and "no open breaker" in out


def test_cli_run_stops_a_looping_prompt(tmp_path, capsys):
    """The same approvable prompt keeps coming back; after three approvals the loop escalates."""
    fleet = MemoryFleet()
    pane = make_pane("w1:p1")
    fleet.add(pane, PROMPT)  # no after_keys: the prompt never goes away
    results = []
    for _ in range(5):
        _, out = cli(["run", "--once", "--apply", "--json", "--human-probe", "0", "--human-quiet", "0"],
                     fleet, tmp_path, capsys)
        results += [a["result"] for a in json.loads(out)["actions"]]
    assert results[:3] == ["sent_unverified"] * 3 and results[3:] == ["breaker_open"] * 2
    assert len(fleet.sent) == 3
