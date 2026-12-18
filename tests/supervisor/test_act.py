import dataclasses
from pathlib import Path

import pytest

from herdr_engineering.attention import AttentionCenter
from herdr_engineering.supervisor.act import ActResult, act, refresher
from herdr_engineering.supervisor.audit import AuditLog
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.models import Finding, Verdict
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
PROMPT = (FIX / "synthetic_claude_bash_permission_git_status.txt").read_text()
OTHER = (FIX / "synthetic_claude_bash_permission_force_push.txt").read_text()
IDLE = (FIX / "claude_idle.txt").read_text()


def finding(pane, screen=PROMPT, verdict=Verdict.APPROVE, keys=None):
    c = classify(screen, pane.harness)
    return Finding(pane, c.kind, c.excerpt, c.proposed_keys if keys is None else keys, verdict,
                   "r1", "why", c.action)


def run(tmp_path, f, fleet, apply=True, attention=None):
    audit = AuditLog(tmp_path / "audit.jsonl")
    out = act(f, apply=apply, screens=fleet, sink=fleet, audit=audit, attention=attention, settle_s=0, attempts=2)
    return out, audit.read()


def test_dry_run_sends_nothing(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    out, rows = run(tmp_path, finding(pane), fleet, apply=False)
    assert out.result is ActResult.DRY_RUN and fleet.sent == []
    assert rows[-1]["result"] == "dry_run"


def test_approved_prompt_is_sent_and_verified(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    out, rows = run(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.SENT_VERIFIED
    assert fleet.sent == [("local/w1:p1", ("enter",))]
    assert rows[-1]["keys"] == ["enter"] and rows[-1]["result"] == "sent_verified"


def test_prompt_still_showing_is_unverified(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    out, _ = run(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.SENT_UNVERIFIED


def test_changed_screen_aborts_before_sending(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), OTHER)  # a different prompt is on screen than the one approved
    out, rows = run(tmp_path, finding(pane, screen=PROMPT), fleet)
    assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == []
    assert rows[-1]["result"] == "aborted_screen_changed"


def test_refusals(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    escalated, _ = run(tmp_path, finding(pane, verdict=Verdict.ESCALATE), fleet)
    assert escalated.result is ActResult.ESCALATED
    no_keys, _ = run(tmp_path, finding(pane, keys=()), fleet)
    assert no_keys.result is ActResult.NO_KEYS
    bad, _ = run(tmp_path, finding(pane, keys=("ctrl-c",)), fleet)
    assert bad.result is ActResult.KEYS_NOT_ALLOWED
    assert fleet.sent == []


def test_send_failure_is_reported(tmp_path):
    fleet = MemoryFleet()
    fleet.send_ok = False
    pane = fleet.add(make_pane(), PROMPT)
    out, _ = run(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.SEND_FAILED


def test_escalation_raises_one_deduped_attention_item(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), OTHER)
    attention = AttentionCenter()
    f = finding(pane, screen=OTHER, verdict=Verdict.ESCALATE)
    first, rows = run(tmp_path, f, fleet, apply=False, attention=attention)
    run(tmp_path, f, fleet, apply=False, attention=attention)
    assert first.result is ActResult.ESCALATED and fleet.sent == []
    items = attention.open_items()
    assert len(items) == 1 and items[0].dedupe_key.startswith("supervisor:local/w1:p1:")
    assert rows[-1]["result"] == "escalated"


def run_with_human(tmp_path, f, fleet):
    from herdr_engineering.supervisor.human import HumanGuard
    audit = AuditLog(tmp_path / "audit.jsonl")
    guard = HumanGuard(tmp_path / "human.json", quiet_s=0, probe_s=0, sleep=lambda s: None)
    out = act(f, apply=True, screens=fleet, sink=fleet, audit=audit, human=guard, settle_s=0, attempts=2)
    return out, audit.read()


def test_screen_that_changes_during_the_human_probe_sends_nothing_even_for_a_working_pane(tmp_path):
    fleet = MemoryFleet()
    # reads: fresh check, probe 1, probe 2 (a working pane may change, so the probe lets it through), re-check
    pane = fleet.add(make_pane(status="working"), PROMPT, PROMPT, OTHER, OTHER, after_keys=IDLE)
    out, rows = run_with_human(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == []
    assert rows[-1]["result"] == "aborted_screen_changed" and rows[-1]["keys"] == []


def test_screen_unreadable_after_the_human_probe_sends_nothing(tmp_path):
    class Vanishing(MemoryFleet):
        def read_screen(self, pane):
            if len(self.reads) >= 3:
                raise OSError("pane gone")
            return super().read_screen(pane)

    fleet = Vanishing()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, PROMPT, after_keys=IDLE)
    out, rows = run_with_human(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == []
    assert "unreadable" in out.detail and rows[-1]["result"] == "aborted_screen_changed"


def test_unchanged_screen_after_the_human_probe_is_sent(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, PROMPT, PROMPT, PROMPT, after_keys=IDLE)
    out, _ = run_with_human(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.SENT_VERIFIED and fleet.sent == [("local/w1:p1", ("enter",))]


class FailsOnNthRead(MemoryFleet):
    """An in-memory fleet whose read_screen raises on the Nth call (1-based), as a remote machine can."""

    def __init__(self, fail_on: int) -> None:
        super().__init__()
        self.fail_on = fail_on

    def read_screen(self, pane):
        if len(self.reads) + 1 == self.fail_on:
            self.reads.append(pane.key)
            raise OSError("remote read failed")
        return super().read_screen(pane)


def test_first_reread_raising_sends_nothing_and_is_audited(tmp_path):
    fleet = FailsOnNthRead(1)
    pane = fleet.add(make_pane(), PROMPT, after_keys=IDLE)
    out, rows = run(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == []
    assert "unreadable" in out.detail and rows[-1]["result"] == "aborted_screen_changed" and rows[-1]["keys"] == []


def test_human_probe_reads_raising_send_nothing_and_are_audited(tmp_path):
    for nth in (2, 3):  # the two probe reads inside HumanGuard._sign_of_human
        fleet = FailsOnNthRead(nth)
        pane = fleet.add(make_pane(), PROMPT, PROMPT, PROMPT, PROMPT, PROMPT, after_keys=IDLE)
        out, rows = run_with_human(tmp_path, finding(pane), fleet)
        assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == [], nth
        assert "unreadable" in out.detail and rows[-1]["result"] == "aborted_screen_changed", nth


def test_verify_read_raising_after_the_send_is_audited_not_raised(tmp_path):
    from herdr_engineering.supervisor.limits import LimitGuard
    from herdr_engineering.supervisor.policy import Limits
    fleet = FailsOnNthRead(2)  # read 1 is the fresh check; read 2 is the first verify read, after the keys went out
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    audit = AuditLog(tmp_path / "audit.jsonl")
    limits = LimitGuard(tmp_path / "limits.json", Limits())
    out = act(finding(pane), apply=True, screens=fleet, sink=fleet, audit=audit, limits=limits, settle_s=0, attempts=2)
    assert out.result is ActResult.SENT_UNVERIFIED and out.keys == ("enter",)
    assert fleet.sent == [("local/w1:p1", ("enter",))]
    rows = audit.read()
    assert rows[-1]["result"] == "sent_unverified" and rows[-1]["keys"] == ["enter"] and "unreadable" in rows[-1]["detail"]


# ---- the branch a gated approval was decided on is re-read right before the keys go out -------------------------------

def gated(pane, branch="feat/x"):
    return Finding(*(lambda c: (pane, c.kind, c.excerpt, c.proposed_keys, Verdict.APPROVE, "approve-git-on-feature-branch",
                                "why", c.action, None, None, None, branch))(classify(PROMPT, pane.harness)))


def run_with_branch(tmp_path, f, fleet, reader):
    audit = AuditLog(tmp_path / "audit.jsonl")
    out = act(f, apply=True, screens=fleet, sink=fleet, audit=audit, settle_s=0, attempts=2, branch_reader=reader)
    return out, audit.read()


def test_a_gated_approval_is_sent_when_the_live_branch_is_the_one_it_was_decided_on(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    out, _ = run_with_branch(tmp_path, gated(pane), fleet, lambda p: "feat/x")
    assert out.result is ActResult.SENT_VERIFIED and fleet.sent == [("local/w1:p1", ("enter",))]


def test_a_gated_approval_aborts_when_the_branch_changed_between_decision_and_send(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    out, rows = run_with_branch(tmp_path, gated(pane), fleet, lambda p: "main")
    assert out.result is ActResult.ABORTED_BRANCH_CHANGED and fleet.sent == []
    assert rows[-1]["result"] == "aborted_branch_changed"


def test_a_gated_approval_aborts_when_the_live_branch_is_unreadable_or_no_reader_exists(tmp_path):
    for reader in (lambda p: None, None):
        fleet = MemoryFleet()
        pane = fleet.add(make_pane(), PROMPT)
        out, _ = run_with_branch(tmp_path, gated(pane), fleet, reader)
        assert out.result is ActResult.ABORTED_BRANCH_CHANGED and fleet.sent == []


def test_a_gated_approval_aborts_when_the_branch_reader_raises(tmp_path):
    def boom(pane):
        raise OSError("git gone")

    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    out, _ = run_with_branch(tmp_path, gated(pane), fleet, boom)
    assert out.result is ActResult.ABORTED_BRANCH_CHANGED and fleet.sent == []


def test_an_approval_that_is_not_branch_gated_never_reads_the_branch(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    out, _ = run_with_branch(tmp_path, finding(pane), fleet, None)
    assert out.result is ActResult.SENT_VERIFIED


# ---- the pane itself is re-listed right before the keys go out: cwd, session and focus are not scan-time guesses ----------

def run_refreshed(tmp_path, f, fleet, lister=None):
    audit = AuditLog(tmp_path / "audit.jsonl")
    out = act(f, apply=True, screens=fleet, sink=fleet, audit=audit, settle_s=0, attempts=2,
              pane_refresher=refresher(lister or fleet))
    return out


def replace_listed(fleet, pane, **changes):
    fleet.panes[pane.machine] = [dataclasses.replace(pane, **changes)]


def test_an_unchanged_pane_is_sent(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT, PROMPT, after_keys=IDLE)
    assert run_refreshed(tmp_path, finding(pane), fleet).result is ActResult.SENT_VERIFIED


def test_a_pane_that_gained_focus_since_the_scan_is_not_sent_to(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    replace_listed(fleet, pane, focused=True)
    out = run_refreshed(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.HUMAN_ACTIVE and fleet.sent == []


@pytest.mark.parametrize("change", [{"cwd": "/Users/u/other"}, {"foreground_cwd": "/Users/u/other"},
                                    {"session_id": "s-2"}, {"agent": "pi"}])
def test_a_pane_whose_cwd_or_session_changed_since_the_scan_is_not_sent_to(tmp_path, change):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    replace_listed(fleet, pane, **change)
    out = run_refreshed(tmp_path, finding(pane), fleet)
    assert out.result is ActResult.ABORTED_SCREEN_CHANGED and fleet.sent == []


def test_a_pane_that_vanished_or_cannot_be_listed_is_not_sent_to(tmp_path):
    fleet = MemoryFleet()
    pane = fleet.add(make_pane(), PROMPT)
    fleet.panes[pane.machine] = []
    assert run_refreshed(tmp_path, finding(pane), fleet).result is ActResult.ABORTED_SCREEN_CHANGED
    fleet.broken.add(pane.machine)
    assert run_refreshed(tmp_path, finding(pane), fleet).result is ActResult.ABORTED_SCREEN_CHANGED
    assert fleet.sent == []
