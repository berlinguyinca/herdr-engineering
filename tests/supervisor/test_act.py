from pathlib import Path

from herdr_engineering.attention import AttentionCenter
from herdr_engineering.supervisor.act import ActResult, act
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
