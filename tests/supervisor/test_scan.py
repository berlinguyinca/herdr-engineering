from pathlib import Path

from herdr_engineering.supervisor.models import PromptKind, Verdict
from herdr_engineering.supervisor.policy import DEFAULT_POLICY_FILE, load_policy
from herdr_engineering.supervisor.scan import StallTracker, evaluate, scan_panes
from tests.supervisor.memory_fleet import MemoryFleet, make_pane

FIX = Path(__file__).parent / "fixtures"


def fx(name: str) -> str:
    return (FIX / name).read_text()


def test_working_panes_are_not_read_until_stalled(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1", status="working", seq=5), fx("claude_idle.txt"))
    fleet.add(make_pane("p2", status="idle"), fx("claude_idle.txt"))
    now = [0.0]
    tracker = StallTracker(tmp_path / "stall.json", clock=lambda: now[0])
    result = scan_panes(fleet, fleet, ["local"], tracker, stall_minutes=10)
    assert [p.pane.pane_id for p in result.panes] == ["p2"]
    assert fleet.reads == ["local/p2"]
    now[0] = 11 * 60
    result = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "stall.json", clock=lambda: now[0]), 10)
    assert sorted(p.pane.pane_id for p in result.panes) == ["p1", "p2"]
    assert next(p for p in result.panes if p.pane.pane_id == "p1").stalled_minutes >= 10


def test_progress_resets_the_stall_clock(tmp_path):
    now = [0.0]
    tracker = StallTracker(tmp_path / "s.json", clock=lambda: now[0])
    pane = make_pane("p1", status="working", seq=1)
    assert tracker.minutes_unchanged(pane) == 0
    now[0] = 600
    assert tracker.minutes_unchanged(pane) == 10
    assert tracker.minutes_unchanged(make_pane("p1", status="working", seq=2)) == 0


def test_unreachable_machine_is_reported_not_fatal(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("claude_idle.txt"))
    fleet.add(make_pane("p9", machine="bender"), fx("claude_idle.txt"))
    fleet.broken.add("bender")
    result = scan_panes(fleet, fleet, ["local", "bender"], StallTracker(tmp_path / "s.json"), 10)
    assert len(result.panes) == 1 and "bender" in result.errors


def test_evaluate_applies_policy_and_context(tmp_path):
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("synthetic_claude_bash_permission_pytest.txt"))
    fleet.add(make_pane("p2"), fx("synthetic_claude_bash_permission_force_push.txt"))
    fleet.add(make_pane("p3"), fx("claude_idle.txt"))
    fleet.add(make_pane("p4"), fx("codex_usage_limit.txt"))
    scanned = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "s.json"), 10)
    seen: list[str] = []

    def context_for(pane):
        seen.append(pane.pane_id)
        return None

    findings = evaluate(scanned.panes, load_policy(DEFAULT_POLICY_FILE), context_for)
    by_pane = {f.pane.pane_id: f for f in findings}
    assert by_pane["p1"].verdict is Verdict.APPROVE  # tests need no branch
    assert by_pane["p2"].rule_id == "escalate-force-push"
    assert by_pane["p3"].kind is PromptKind.DONE_IDLE and by_pane["p3"].verdict is Verdict.IGNORE
    assert by_pane["p4"].kind is PromptKind.USAGE_LIMIT
    assert "p3" not in seen  # idle panes never trigger a transcript read


def test_a_command_box_with_a_description_line_is_escalated_not_approved(tmp_path):
    # The description line cannot be told from a second shell command in the rendered box, so such a prompt goes to a human.
    fleet = MemoryFleet()
    fleet.add(make_pane("p1"), fx("synthetic_claude_bash_permission_with_description.txt"))
    scanned = scan_panes(fleet, fleet, ["local"], StallTracker(tmp_path / "s.json"), 10)
    (finding,) = evaluate(scanned.panes, load_policy(DEFAULT_POLICY_FILE), lambda pane: None)
    assert (finding.verdict, finding.rule_id) == (Verdict.ESCALATE, "default")
