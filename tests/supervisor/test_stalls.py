"""Stall and loop detection with known fixes: findings carry a recommended and a policy-chosen remediation,
and nothing is executed. Fixtures named synthetic_* were written to the shape of real pi/gh output."""

import json
from pathlib import Path

import pytest

from herdr_engineering.cli import _build_parser
from herdr_engineering.supervisor.classify import classify
from herdr_engineering.supervisor.cli import Services, execute
from herdr_engineering.supervisor.models import Harness, PromptKind, Remediation, Verdict
from herdr_engineering.supervisor.policy import PolicyError, load_policy, parse_policy
from herdr_engineering.supervisor.scan import ScannedPane, evaluate
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"
STALL_KINDS = (PromptKind.STREAM_ENDED_LOOP, PromptKind.REDRAW_GARBLED, PromptKind.WORKING_STALLED,
               PromptKind.CI_UNIT_GATES_HANG)


def fx(name):
    return (FIX / name).read_text()


@pytest.mark.parametrize(("fixture", "harness", "kind"), [
    ("synthetic_pi_stream_ended_loop.txt", Harness.PI, PromptKind.STREAM_ENDED_LOOP),
    ("synthetic_pi_stream_ended_single.txt", Harness.PI, PromptKind.ERROR_STALL),
    ("synthetic_pi_redraw_garbled.txt", Harness.PI, PromptKind.REDRAW_GARBLED),
    ("synthetic_claude_ci_unit_gates_hang.txt", Harness.CLAUDE, PromptKind.CI_UNIT_GATES_HANG),
    ("synthetic_claude_ci_unit_gates_running.txt", Harness.CLAUDE, PromptKind.DONE_IDLE),
    ("pi_retryable_error.txt", Harness.PI, PromptKind.ERROR_STALL),
    ("pi_idle.txt", Harness.PI, PromptKind.DONE_IDLE),
    ("claude_idle.txt", Harness.CLAUDE, PromptKind.DONE_IDLE),
])
def test_classification_of_stall_fixtures(fixture, harness, kind):
    assert classify(fx(fixture), harness).kind is kind


def test_an_old_stream_ended_line_that_scrolled_away_is_not_a_loop():
    old = ("Error: Stream ended without finish_reason (retry 4/3)\n" * 2) + "\n" * 60 + fx("pi_idle.txt")
    assert classify(old, Harness.PI).kind is PromptKind.DONE_IDLE


def test_findings_carry_recommended_and_default_policy_remediation_is_escalate():
    policy = load_policy()
    panes = [(make_pane("w1:p1", agent="pi"), "synthetic_pi_stream_ended_loop.txt"),
             (make_pane("w1:p2", agent="pi"), "synthetic_pi_redraw_garbled.txt"),
             (make_pane("w1:p3"), "synthetic_claude_ci_unit_gates_hang.txt")]
    found = {f.pane.pane_id: f for f in evaluate([ScannedPane(p, fx(n)) for p, n in panes], policy)}
    assert found["w1:p1"].recommended is Remediation.RESTART_PI_SESSION
    assert found["w1:p2"].recommended is Remediation.RESTART_PI_SESSION
    assert found["w1:p3"].recommended is Remediation.EMPTY_COMMIT_RETRIGGER_CI
    for f in found.values():
        assert f.remediation is Remediation.ESCALATE and f.verdict is Verdict.ESCALATE


def test_a_working_pane_with_unchanged_state_is_a_stall_finding():
    pane = make_pane("w1:p4", agent="pi", status="working")
    [f] = evaluate([ScannedPane(pane, fx("pi_idle.txt"), stalled_minutes=35)], load_policy())
    assert f.kind is PromptKind.WORKING_STALLED and "35 min" in f.excerpt
    assert f.recommended is Remediation.RETRY_PROMPT and f.remediation is Remediation.ESCALATE
    claude = make_pane("w1:p5", status="working")
    [g] = evaluate([ScannedPane(claude, fx("claude_idle.txt"), stalled_minutes=35)], load_policy())
    assert g.recommended is Remediation.ESCALATE


def test_ordinary_findings_have_no_remediation():
    [f] = evaluate([ScannedPane(make_pane(), fx("claude_idle.txt"))], load_policy())
    assert f.remediation is None and f.recommended is None


def test_policy_remediations_section_chooses_per_kind():
    policy = parse_policy("version: 1\nrules: []\nremediations:\n  stream_ended_loop: fallback_sonnet\n"
                          "  ci_unit_gates_hang: empty_commit_retrigger_ci\n")
    pi = make_pane(agent="pi")
    [f] = evaluate([ScannedPane(pi, fx("synthetic_pi_stream_ended_loop.txt"))], policy)
    assert f.remediation is Remediation.FALLBACK_SONNET and f.verdict is Verdict.ESCALATE
    [g] = evaluate([ScannedPane(make_pane(), fx("synthetic_claude_ci_unit_gates_hang.txt"))], policy)
    assert g.remediation is Remediation.EMPTY_COMMIT_RETRIGGER_CI
    [h] = evaluate([ScannedPane(pi, fx("synthetic_pi_redraw_garbled.txt"))], policy)
    assert h.remediation is Remediation.ESCALATE  # unlisted kinds stay conservative


@pytest.mark.parametrize("body", [
    "remediations: [escalate]", "remediations:\n  bogus_kind: escalate", "remediations:\n  stream_ended_loop: reboot",
    "remediations:\n  done_idle: escalate", "remediations:\n  stream_ended_loop: [escalate]",
    "remediations:\n  suspect_injection: retry_prompt",
])
def test_remediations_section_is_strict(body):
    with pytest.raises(PolicyError, match="remediation"):
        parse_policy(f"version: 1\nrules: []\n{body}\n")


def test_the_packaged_default_has_a_conservative_remediations_section():
    text = (Path(__file__).parents[2] / "herdr_engineering/supervisor/data/supervisor-policy.default.yaml").read_text()
    assert "remediations:" in text
    policy = load_policy()
    assert {policy.remediation_for(k) for k in STALL_KINDS} == {Remediation.ESCALATE}


def test_no_policy_rule_may_approve_a_stall_kind_into_sending_keys():
    policy = parse_policy("version: 1\nrules:\n  - {id: all, verdict: approve}\n")
    pane = make_pane(agent="pi")
    [f] = evaluate([ScannedPane(pane, fx("synthetic_pi_stream_ended_loop.txt"))], policy)
    assert f.verdict is Verdict.ESCALATE and f.proposed_keys == ()


def test_scan_json_and_digest_show_remediations_and_run_sends_nothing(tmp_path, capsys):
    fleet = MemoryFleet()
    fleet.add(make_pane("w1:p1", agent="pi"), fx("synthetic_pi_stream_ended_loop.txt"))
    fleet.add(make_pane("w1:p2"), fx("synthetic_claude_ci_unit_gates_hang.txt"))

    def run(argv):
        args = _build_parser().parse_args(["supervisor", *argv])
        code = execute(args, Services(fleet=fleet, state=tmp_path / "state", load_context=lambda p: None))
        return code, capsys.readouterr().out

    _, out = run(["scan", "--json"])
    found = {f["pane"]: f for f in json.loads(out)["findings"]}
    assert found["local/w1:p1"]["kind"] == "stream_ended_loop"
    assert found["local/w1:p1"]["recommended"] == "restart_pi_session"
    assert found["local/w1:p1"]["remediation"] == "escalate"
    assert found["local/w1:p2"]["recommended"] == "empty_commit_retrigger_ci"
    _, out = run(["digest", "--json"])
    waiting = {w["pane"]: w for w in json.loads(out)["waiting"]}
    assert waiting["local/w1:p1"]["recommended"] == "restart_pi_session" and waiting["local/w1:p1"]["remediation"] == "escalate"
    run(["run", "--once", "--apply"])
    assert fleet.sent == []
