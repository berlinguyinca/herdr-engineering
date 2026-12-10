"""Human-first locking: never type into a pane a person is using."""

import json
from pathlib import Path

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.act import ActResult, act
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.human import HumanGuard
from herdr_engineering.supervisor.models import Finding, Verdict
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
PROMPT = (FIX / "synthetic_claude_bash_permission_git_status.txt").read_text()
IDLE = (FIX / "claude_idle.txt").read_text()
TYPING = PROMPT + "\n❯ half a thought I was typing"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


def approve(pane):
    c = classify(PROMPT, pane.harness)
    return Finding(pane, c.kind, c.excerpt, c.proposed_keys, Verdict.APPROVE, "r1", "why", c.action)


def guard(tmp_path, clock, quiet=120.0, probe=2.0):
    return HumanGuard(tmp_path / "human.json", quiet_s=quiet, probe_s=probe, clock=clock, sleep=clock.sleep)


def fleet_with(pane, *screens):
    f = MemoryFleet()
    f.add(pane, *screens, after_keys=IDLE)
    return f


def test_a_quiet_unfocused_pane_is_free_to_use(tmp_path):
    clock = Clock()
    pane = make_pane()
    fleet = fleet_with(pane, PROMPT, PROMPT)
    assert guard(tmp_path, clock).check(pane, fleet) is None
    assert clock.slept == [2.0]  # the two reads are a probe window apart


def test_a_focused_pane_is_the_humans(tmp_path):
    pane = make_pane(focused=True)
    reason = guard(tmp_path, Clock()).check(pane, fleet_with(pane, PROMPT, PROMPT))
    assert reason and "focused" in reason


def test_a_screen_that_changes_while_the_agent_is_not_working_is_the_humans(tmp_path):
    pane = make_pane(status="blocked")
    reason = guard(tmp_path, Clock()).check(pane, fleet_with(pane, PROMPT, PROMPT + "\nx"))
    assert reason and "changed" in reason


def test_a_changing_screen_is_fine_when_the_agent_is_working(tmp_path):
    pane = make_pane(status="working")
    assert guard(tmp_path, Clock()).check(pane, fleet_with(pane, PROMPT, PROMPT + "\nx")) is None


def test_unsent_text_in_the_composer_is_the_humans(tmp_path):
    pane = make_pane()
    reason = guard(tmp_path, Clock()).check(pane, fleet_with(pane, TYPING, TYPING))
    assert reason and "unsent" in reason


def test_backs_off_for_the_quiet_period_then_rechecks(tmp_path):
    clock = Clock()
    pane = make_pane(focused=True)
    fleet = fleet_with(pane, PROMPT)
    g = guard(tmp_path, clock)
    assert g.check(pane, fleet)
    reads = len(fleet.reads)
    clock.now += 60
    reason = g.check(make_pane(), fleet)  # focus moved away, but the person was here a minute ago
    assert reason and "backing off" in reason and len(fleet.reads) == reads  # no reading while backing off
    clock.now += 61  # 121 s since the last sign of a human
    assert guard(tmp_path, clock).check(make_pane(), fleet) is None  # a new process reads the persisted state


def run_act(tmp_path, pane, fleet, g):
    return act(approve(pane), apply=True, screens=fleet, sink=fleet, audit=AuditLog(tmp_path / "audit.jsonl"),
               settle_s=0, attempts=1, human=g)


def test_act_sends_nothing_to_a_human_pane_and_audits_human_active(tmp_path):
    pane = make_pane(focused=True)
    fleet = fleet_with(pane, PROMPT)
    out = run_act(tmp_path, pane, fleet, guard(tmp_path, Clock(), probe=0))
    assert out.result is ActResult.HUMAN_ACTIVE and fleet.sent == []
    [row] = AuditLog(tmp_path / "audit.jsonl").read()
    assert row["result"] == "human_active" and "focused" in row["detail"]


def test_act_sends_once_the_human_has_gone(tmp_path):
    pane = make_pane()
    fleet = fleet_with(pane, PROMPT)
    out = run_act(tmp_path, pane, fleet, guard(tmp_path, Clock(), probe=0))
    assert out.result is ActResult.SENT_VERIFIED and fleet.sent == [("local/w1:p1", ("enter",))]


def test_cli_run_backs_off_a_focused_pane_and_reports_it(tmp_path, capsys):
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", focused=True), PROMPT, after_keys=IDLE)
    args = _build_parser().parse_args(["supervisor", "run", "--once", "--apply", "--json", "--human-probe", "0",
                                        "--heartbeat-max-age", "99999"])
    code = execute(args, Services(fleet=fleet, state=tmp_path / "s", load_context=lambda p: None))
    [action] = json.loads(capsys.readouterr().out)["actions"]
    assert code == 0 and action["result"] == "human_active" and fleet.sent == []


ANSI_BOXED_TYPING = IDLE + "\n\x1b[2m╭──────────────╮\x1b[0m\n\x1b[1m│\x1b[0m \x1b[36m❯\x1b[0m half a thought\x1b[0m │\n"


def test_composer_text_is_seen_through_ansi_escapes_and_box_borders():
    from herdr_engineering.supervisor.classify import composer_has_text
    assert composer_has_text(ANSI_BOXED_TYPING)
    assert not composer_has_text(IDLE)


def test_the_human_guard_detects_typing_on_an_ansi_and_box_bordered_screen(tmp_path):
    pane = make_pane()
    reason = guard(tmp_path, Clock()).check(pane, fleet_with(pane, ANSI_BOXED_TYPING, ANSI_BOXED_TYPING))
    assert reason and "unsent" in reason
