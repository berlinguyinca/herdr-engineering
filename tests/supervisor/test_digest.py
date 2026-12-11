"""The periodic digest: built from the audit log, the context cache and a fresh scan; markdown and JSON."""

import json

import pytest

from herdr_engineering.attention import NotificationPolicy
from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.context import ContextStore
from herdr_engineering.supervisor.digest import parse_duration, render_markdown
from herdr_engineering.supervisor.limits import LimitGuard
from herdr_engineering.supervisor.models import (
    ContextRecord,
    Finding,
    PromptKind,
    Remediation,
    Verdict,
)
from herdr_engineering.supervisor.notify import EscalationNotifier, FileSink
from herdr_engineering.supervisor.policy import Limits
from tests.supervisor.memory_fleet import MemoryFleet, make_pane
from tests.supervisor.test_cli import fx
from tests.supervisor.test_notify import MemoryNotifier

NOW = 1_800_000_000.0
PR = "https://github.com/acme/widgets/pull/42"


def fnd(pane, kind=PromptKind.PERMISSION, verdict=Verdict.ESCALATE, rule="r", reason="why", action="cmd", **kw):
    return Finding(pane, kind, "excerpt " + pane.key, (), verdict, rule, reason, action, **kw)


@pytest.fixture
def state(tmp_path):
    s = tmp_path / "state"
    audit = AuditLog(s / "audit.jsonl", lambda: NOW - 600)
    p1, p2, p3 = make_pane("w1:p1"), make_pane("w1:p2", machine="bender"), make_pane("w1:p3")
    audit.record_finding(fnd(p2, reason="force push"))
    audit.record_action(fnd(p2), keys=(), result="escalated")
    for result in ("sent_verified", "sent_verified", "dry_run", "human_active", "rate_limited"):
        audit.record_action(fnd(p1, verdict=Verdict.APPROVE), keys=("enter",), result=result)
    old = AuditLog(s / "audit.jsonl", lambda: NOW - 5 * 86400)  # outside a 24h window
    old.record_action(fnd(p3, verdict=Verdict.APPROVE), keys=("enter",), result="sent_verified")
    ContextStore(s / "context", clock=lambda: NOW - 100,
                 loader=lambda p: ContextRecord("ship the digest", "widgets", "feat/digest", (PR,), None, None, None)
                 ).get(p1)
    return s


def run(argv, fleet, state, capsys, **services):
    args = _build_parser().parse_args(["supervisor", *argv])
    code = execute(args, Services(fleet=fleet, state=state, load_context=lambda p: None, clock=lambda: NOW,
                                  **services))
    return code, capsys.readouterr().out


def stall_fleet():
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi"), fx("synthetic_pi_stream_ended_loop.txt"))
    fleet.add(make_pane("w1:p2", machine="bender"), fx("synthetic_claude_bash_permission_force_push.txt"))
    fleet.add(make_pane("w1:p3"), fx("claude_idle.txt"))
    return fleet


def test_parse_duration():
    assert parse_duration("90m") == 5400 and parse_duration("24h") == 86400 and parse_duration("2d") == 172800
    assert parse_duration("300") == 300
    with pytest.raises(ValueError):
        parse_duration("soon")


def test_json_digest_sections(state, capsys):
    code, out = run(["digest", "--json", "--since", "24h"], stall_fleet(), state, capsys)
    d = json.loads(out)
    assert code == 0 and d["window"]["since_s"] == 86400
    assert d["shipped"]["prs"] == [PR] and d["shipped"]["branches"] == ["feat/digest"]
    assert d["counts"]["approvals_sent"] == 2 and d["counts"]["approvals_dry_run"] == 1
    assert d["counts"]["refusals"] == {"human_active": 1, "rate_limited": 1}
    assert d["counts"]["escalated"] == 1  # the 5-day-old row is outside the window
    assert [e["pane"] for e in d["escalations_open"]] == ["bender/w1:p2"]
    [stall] = d["stalls"]
    assert stall["kind"] == "stream_ended_loop" and stall["recommended"] == Remediation.RESTART_PI_SESSION.value
    assert [b["pane"] for b in d["blocked"]] == ["bender/w1:p2"]
    assert d["machines"]["local"]["panes"] == 2 and d["breakers"] == []
    assert d["load"] == {"local": {"panes_by_harness": {"pi": 1, "claude": 1}},
                         "bender": {"panes_by_harness": {"claude": 1}}}


def test_markdown_digest_is_the_default(state, capsys):
    code, out = run(["digest"], stall_fleet(), state, capsys)
    assert code == 0 and out.startswith("# Supervisor digest")
    for heading in ("## Shipped", "## Blocked", "## Open escalations", "## Approvals and refusals",
                    "## Breakers", "## Stalls", "## Machines"):
        assert heading in out
    assert PR in out and "restart_pi_session" in out and "bender/w1:p2" in out and "waiting" in out.lower()


def test_render_markdown_of_an_empty_window():
    text = render_markdown({"window": {"since_s": 3600.0, "to": NOW}, "machines": {}, "waiting": [], "unreachable": {},
                            "shipped": {"prs": [], "branches": []}, "blocked": [], "escalations_open": [],
                            "counts": {"approvals_sent": 0, "approvals_dry_run": 0, "refusals": {}, "escalated": 0},
                            "breakers": [], "stalls": [], "load": {}})
    assert "nothing" in text.lower() and text.count("## ") >= 7


def test_open_breaker_is_listed(state, capsys):
    guard = LimitGuard(state / "limits.json", Limits(breaker_threshold=1), lambda: NOW)
    f = fnd(make_pane("w1:p1"), verdict=Verdict.APPROVE)
    guard.record(f)
    guard.check(f)
    _, out = run(["digest", "--json"], stall_fleet(), state, capsys)
    assert json.loads(out)["breakers"][0]["pane"] == "local/w1:p1"


def test_digest_does_not_notify_but_run_announces_escalations_once(state, capsys, tmp_path):
    sink = MemoryNotifier()
    notifier = EscalationNotifier(state, FileSink(state / "notifications.jsonl"), [sink],
                                  NotificationPolicy(),
                                  clock=lambda: NOW)
    fleet = stall_fleet()
    run(["digest"], fleet, state, capsys, notifier=notifier)
    assert sink.got == []  # digest items never push
    run(["run", "--once"], fleet, state, capsys, notifier=notifier)
    run(["run", "--once"], fleet, state, capsys, notifier=notifier)
    keys = [n.key for n in sink.got]
    assert len(keys) == len(set(keys)) == 2  # the force push and the stalled pi pane, each once
    assert (state / "notifications.jsonl").read_text().count("\n") == 2
